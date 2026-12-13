import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from . import catalog, db, nav_transport

_INDEX = "audio-index.json"
_VERSION = 1
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_DIGEST = re.compile(r"[0-9a-f]{64}")


def scope_for(account):
    identity = [account.server_key, nav_transport.username_key(account.username)] if account else []
    encoded = json.dumps(["melo-vault/audio-index/v1", identity]).encode()
    return hashlib.sha256(encoded).hexdigest()


def _relative_path(root, value):
    if not isinstance(value, str) or not value or "\0" in value:
        return None
    if value.startswith("/"):
        prefix = str(root).rstrip("/") + "/"
        if not value.startswith(prefix):
            return None
        value = value[len(prefix):]
    parts = tuple(value.split("/"))
    return None if any(part in ("", ".", "..") for part in parts) else parts


def _file_stat(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _open_at(parent, parts, flags, directory_names):
    fd = os.dup(parent)
    try:
        for index, name in enumerate(parts):
            identity = tuple(_file_stat(os.fstat(fd)))
            if identity not in directory_names:
                directory_names[identity] = set(os.listdir(fd))
            if name not in directory_names[identity]:
                raise FileNotFoundError(name)
            mode = flags if index == len(parts) - 1 else _DIRECTORY
            if mode == _FILE and not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError("音频路径需要指向普通文件")
            next_fd = os.open(name, mode, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            if mode == _FILE and not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("音频路径需要指向普通文件")
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _open_root(root):
    parent = os.open("/", _DIRECTORY)
    try:
        fd = _open_at(parent, root.parts[1:], _DIRECTORY, {})
        try:
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _read(home, scope):
    runtime = home / "runtime"
    try:
        db._check_private(runtime, directory=True)
        fd = os.open(runtime / _INDEX, _FILE)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                return None
            with os.fdopen(fd, "rb", closefd=False) as handle:
                index = json.load(handle)
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        return None
    if (isinstance(index, dict) and index.get("version") == _VERSION
            and index.get("scope") == scope and isinstance(index.get("entries"), dict)
            and isinstance(index.get("root"), str)):
        root = Path(index["root"])
        if root.is_absolute() and str(root) == index["root"] and ".." not in root.parts:
            return root, index["entries"]
    return None


def _matches(tracks, server_key, root):
    candidates = []
    for track in tracks:
        if track["server_key"] == server_key and track["nav_id"] and not track["missing"]:
            parts = _relative_path(root, track["path"])
            if parts:
                candidates.append((track, parts))
    counts = Counter(parts for _, parts in candidates)
    return ((track, parts) for track, parts in candidates if counts[parts] == 1)


def _entry_matches(entry, track, parts, version):
    return (
        isinstance(entry, dict) and entry.get("nav_id") == track["nav_id"]
        and entry.get("path") == "/".join(parts) and entry.get("stat") == version
        and isinstance(entry.get("sha256"), str) and _DIGEST.fullmatch(entry["sha256"])
    )


def _scan(home, account, root, root_fd, cached):
    with closing(db.connect(home)) as conn:
        tracks = catalog.tracks(conn, server_key=account.server_key)
    entries = {}
    names = {}
    for track, parts in _matches(tracks, account.server_key, root):
        key = track["nav_key"]
        try:
            fd = _open_at(root_fd, parts, _FILE, names)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                    continue
                version = _file_stat(info)
                entry = cached.get(key)
                if not _entry_matches(entry, track, parts, version):
                    entry = {
                        "nav_id": track["nav_id"], "path": "/".join(parts), "stat": version,
                        "sha256": hashlib.file_digest(handle, "sha256").hexdigest(),
                    }
                    if _file_stat(os.fstat(handle.fileno())) != version:
                        continue
            if _current_stat(root_fd, parts, names) == version:
                entries[key] = entry
        except (OSError, ValueError):
            continue
    return entries


def _current_stat(root_fd, parts, names):
    fd = _open_at(root_fd, parts, _FILE, names)
    try:
        info = os.fstat(fd)
        return _file_stat(info) if stat.S_ISREG(info.st_mode) and info.st_size > 0 else None
    finally:
        os.close(fd)


def build(home, music_dir):
    home = Path(home).expanduser()
    root = Path(music_dir).expanduser().absolute()
    if ".." in root.parts:
        raise ValueError("音乐目录需要使用绝对或规范的相对路径")
    account = nav_transport.configured_account(home)
    if account is None:
        raise ValueError("请先配置 Navidrome 账号")
    scope = scope_for(account)
    runtime = home / "runtime"
    runtime.mkdir(mode=0o700, exist_ok=True)
    db._check_private(runtime, directory=True)
    previous = _read(home, scope)
    cached = previous[1] if previous and previous[0] == root else {}
    with _open_root(root) as root_fd:
        entries = _scan(home, account, root, root_fd, cached)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=runtime, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), 0o600)
            json.dump({"version": _VERSION, "scope": scope, "root": str(root), "entries": entries}, handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, runtime / _INDEX)
        finally:
            temporary.unlink(missing_ok=True)
    return len(entries)


def current_entries(home, account, tracks):
    stored = _read(home, scope_for(account)) if account else None
    if not stored:
        return {}
    root, entries = stored
    valid = {}
    names = {}
    try:
        with _open_root(root) as root_fd:
            for track, parts in _matches(tracks, account.server_key, root):
                key = track["nav_key"]
                entry = entries.get(key)
                if not entry:
                    continue
                try:
                    version = _current_stat(root_fd, parts, names)
                except (OSError, ValueError):
                    continue
                if version and _entry_matches(entry, track, parts, version):
                    valid[key] = {"sha256": entry["sha256"], "size": version[2]}
    except (OSError, ValueError):
        return {}
    return valid


def main():
    parser = argparse.ArgumentParser(description="建立 Melo Vault 原始音频索引")
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--music-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        count = build(args.home, args.music_dir)
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, "无法建立索引。请检查私有数据目录、Navidrome 配置和音乐目录权限。\n")
    print(f"已索引 {count} 首曲目")


if __name__ == "__main__":
    main()
