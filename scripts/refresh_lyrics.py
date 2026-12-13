#!/usr/bin/env python3
"""Check new local music for lyrics and optionally sync to private storage."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

AUDIO = {".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac", ".alac"}
INVENTORY = "lyrics-refresh.json"
SSH_TARGET = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_:\[][A-Za-z0-9_.:\[\]-]*")
FINISHED = {"existing", "embedded", "installed", "unmatched", "duration_unverified"}


class RefreshError(Exception):
    pass


def scan(root, source):
    files = {}
    opened_root = False
    for directory, _, names, fd in os.fwalk(root, onerror=raise_scan_error):
        if directory == str(root):
            info = os.fstat(fd)
            if [info.st_dev, info.st_ino] != source[1:]:
                raise RefreshError("music directory was replaced")
            opened_root = True
        for name in names:
            if name.startswith("._") or Path(name).suffix.lower() not in AUDIO:
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                relative = str((Path(directory) / name).relative_to(root))
                files[relative] = [
                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                ]
    if not opened_root:
        raise RefreshError("could not open the original music directory")
    return files


def raise_scan_error(error):
    raise error


def settled(version, cutoff):
    return version[2] > 0 and max(version[3:]) <= cutoff


@contextmanager
def lock(home):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = home.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RefreshError("Melo home must be an owner-only directory")
    fd = os.open(home / ".lyrics-refresh.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(fd, "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefreshError("another lyrics refresh is running") from None
        yield


def save(path, inventory):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".lyrics-refresh-", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(inventory, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(command, label, timeout, *, as_json=False):
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        raise RefreshError(f"{label} timed out") from None
    if result.returncode:
        raise RefreshError(f"{label} failed (exit {result.returncode})")
    if as_json:
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise RefreshError(f"{label} returned invalid JSON") from None


def catalog_keys(melo, root, paths):
    candidates = {hashlib.sha256(os.fsencode(name)).hexdigest(): name for name in paths}
    rows = melo("lyrics", "status", "--music-dir", str(root))["results"]
    return {
        candidates[row["path_id"]]: row["key"]
        for row in rows if row.get("path_id") in candidates
    }


def load(path, source):
    try:
        inventory = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if inventory.get("version") != 1 or inventory.get("source") != source:
        raise RefreshError("inventory belongs to a different music directory or version")
    return inventory


def refresh(args, home, root):
    path = home / INVENTORY
    info = root.stat()
    source = [str(root), info.st_dev, info.st_ino]
    inventory = load(path, source)
    if args.baseline and inventory is not None:
        raise RefreshError("inventory already exists")
    if args.apply and args.target and inventory is None:
        raise RefreshError("initialize with --baseline and the same --target before remote sync")
    if args.apply and args.target and inventory is not None and inventory["target"] != args.target:
        raise RefreshError("--target differs from the inventory")
    inventory = inventory or {
        "version": 1, "source": source, "target": args.target,
        "completed": {}, "observed": {}, "transfer_pending": False,
    }
    cutoff = time.time_ns() - args.settle_seconds * 1_000_000_000
    current = scan(root, source)
    completed = {
        name: version for name, version in current.items()
        if inventory["completed"].get(name) == version
    }
    changed = current.keys() - completed.keys()
    ready = {
        name for name in changed if settled(current[name], cutoff)
        and current[name] == inventory["observed"].get(name)
    }
    if args.baseline:
        completed = {name: version for name, version in current.items() if settled(version, cutoff)}
        inventory["completed"] = completed
        save(path, inventory)
        print(f"baseline={len(completed)} deferred={len(current) - len(completed)}")
        return
    if not args.apply:
        print(f"changed={len(changed)} ready={len(ready)} deferred={len(changed - ready)}")
        return

    def checkpoint(files):
        inventory["observed"] = {
            name: version for name, version in files.items()
            if inventory["completed"].get(name) != version
        }
        if inventory != previous:
            save(path, inventory)

    def melo(*arguments):
        return run(
            [args.melo, "--home", str(home), "--json", *arguments],
            "melo " + " ".join(arguments[:2]), args.timeout, as_json=True,
        )

    previous = inventory.copy()
    inventory["completed"] = completed
    checkpoint(current)
    finished = set()
    if ready:
        melo("nav", "sync")
        found = catalog_keys(melo, root, ready)
        if found:
            if scan(root, source) != current:
                raise RefreshError("music changed before lyrics fetch")
            selection = [f"--recording={key}" for key in found.values()]
            fetch = melo("lyrics", "fetch", "--music-dir", str(root), "--apply", *selection)
            if fetch.get("applied") is not True:
                raise RefreshError("lyrics fetch did not confirm apply mode")
            status = melo("lyrics", "status", "--music-dir", str(root))
            states = {row["key"]: row["state"] for row in status["results"]}
            latest = scan(root, source)
            finished = {
                name for name, key in found.items()
                if states.get(key) in FINISHED and latest.get(name) == current[name]
            }
            completed = {
                name: version for name, version in (completed | {n: current[n] for n in finished}).items()
                if latest.get(name) == version
            }
            current = latest
            inventory["completed"] = completed
            if inventory["target"] and finished:
                inventory["transfer_pending"] = True
            checkpoint(current)

    if args.target and inventory["transfer_pending"] and current == completed:
        if scan(root, source) != current:
            raise RefreshError("music changed before remote sync")
        run(
            [sys.executable, str(Path(__file__).with_name("sync_originals.py")),
             "--target", args.target, "--music-dir", str(root), "--apply"],
            "sync originals", args.timeout,
        )
        inventory["transfer_pending"] = False
        save(path, inventory)
        print("remote_sync=complete")

    print(f"processed={len(finished)} deferred={len(current.keys() - completed.keys())}")
    if ready - finished:
        raise RefreshError("catalog or lyric status is pending for some changed files")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=os.environ.get("MELO_HOME") or "~/.melo-vault")
    parser.add_argument("--music-dir", type=Path, required=True)
    parser.add_argument("--melo", default="melo", help="Melo CLI executable")
    parser.add_argument("--target", help="SSH alias or user@host for optional original sync")
    parser.add_argument("--settle-seconds", type=int, default=60)
    parser.add_argument("--timeout", type=int, default=1800, help="seconds per command")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="run the refresh and checkpoint the results")
    mode.add_argument("--baseline", action="store_true", help="record existing settled files locally")
    args = parser.parse_args()
    if args.settle_seconds < 0 or args.timeout < 1:
        parser.error("expected nonnegative settle seconds and a positive timeout")
    if args.target and not SSH_TARGET.fullmatch(args.target):
        parser.error("invalid SSH target")
    try:
        home = args.home.expanduser().absolute()
        source = args.music_dir.expanduser()
        if not stat.S_ISDIR(source.lstat().st_mode):
            raise RefreshError("expected a music directory with no symlink at its root")
        root = source.resolve(strict=True)
        if args.apply or args.baseline:
            with lock(home):
                refresh(args, home, root)
        else:
            refresh(args, home, root)
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RefreshError) as error:
        print(f"refresh lyrics: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
