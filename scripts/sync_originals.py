#!/usr/bin/env python3.12
"""Add original music to the private Linux library over SSH."""

import argparse
import codecs
import fcntl
import grp
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

MUSIC_ROOT = Path("/srv/melo-vault/music")
REFRESH_HOOK = "/opt/melo-vault/refresh-library"
REMOTE_RECEIVER = "sudo -n /opt/melo-vault/python/bin/python3.12 -I -X utf8 /opt/melo-vault/sync_originals.py --receive"
MIN_FREE_BYTES = 4 * 1024**3
PENDING_REFRESH = ".melo-refresh-needed"
DIRECTORY_MODE = 0o2750
FILE_MODE = 0o640
CHUNK_SIZE = 1024**2
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
AUDIO = {".mp3", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".aac", ".alac"}
LYRICS = {".ttml", ".elrc", ".lrc"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif"}
COVER_NAMES = {"cover", "folder", "front", "back", "album", "albumart", "artwork"}
SSH_TARGET = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_:\[][A-Za-z0-9_.:\[\]-]*")
SHA256 = re.compile(r"[0-9a-f]{64}")


class SyncError(Exception):
    pass


def is_asset(name):
    stem, suffix = os.path.splitext(name)
    if name.startswith("._"):
        return False
    return suffix.lower() in AUDIO | LYRICS or (
        suffix.lower() in IMAGES and stem.lower() in COVER_NAMES
    )


def relative_parts(path):
    if not isinstance(path, str):
        raise SyncError("expected a UTF-8 relative path")
    path.encode("utf-8", errors="strict")
    parts = path.split("/")
    if any(part in {"", ".", ".."} or "\x00" in part for part in parts):
        raise SyncError(f"unsafe relative path {path!r}")
    if not is_asset(parts[-1]):
        raise SyncError(f"unsupported asset {path!r}")
    return parts


@contextmanager
def directory(parts, *, start=None, owner=None, create=False):
    fd = os.open("/" if start is None else ".", DIR_FLAGS, dir_fd=start)
    try:
        for name in parts:
            if name in {"", ".", ".."} or "/" in name:
                raise SyncError(f"unsafe directory component {name!r}")
            try:
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(name, mode=DIRECTORY_MODE, dir_fd=fd)
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
                try:
                    os.fchown(child, *owner)
                    os.fchmod(child, DIRECTORY_MODE)
                    os.fsync(fd)
                except BaseException:
                    os.close(child)
                    raise
            os.close(fd)
            fd = child
            if owner is not None:
                require_library_dir(fd, owner)
        yield fd
    finally:
        os.close(fd)


def require_library_dir(fd, owner):
    info = os.fstat(fd)
    if (info.st_uid, info.st_gid) != owner or stat.S_IMODE(info.st_mode) != DIRECTORY_MODE:
        raise SyncError("library directories must have the required owner, group, and mode 2750")


@contextmanager
def regular_file(parent, name):
    with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=parent), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise SyncError(f"expected a regular file at {name!r}")
        yield source


def local_assets(fd, prefix=""):
    audio_stems = set()
    sidecars = []
    for name in sorted(os.listdir(fd)):
        path = prefix + name
        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            raise SyncError(f"symbolic link in source tree at {path!r}")
        if stat.S_ISDIR(mode):
            with directory([name], start=fd) as child:
                yield from local_assets(child, path + "/")
        elif is_asset(name):
            stem, suffix = os.path.splitext(name)
            if suffix.lower() in LYRICS:
                sidecars.append((stem, name))
                continue
            relative_parts(path)
            with regular_file(fd, name) as source:
                yield path, source
            if suffix.lower() in AUDIO:
                audio_stems.add(stem)
    for stem, name in sidecars:
        if stem in audio_stems:
            path = prefix + name
            relative_parts(path)
            with regular_file(fd, name) as source:
                yield path, source


def send_message(stream, message):
    stream.write(json.dumps(message, ensure_ascii=True).encode("ascii") + b"\n")
    stream.flush()


def read_message(stream):
    line = stream.readline(65537)
    if not line:
        return None
    if len(line) > 65536 or not line.endswith(b"\n"):
        raise SyncError("invalid protocol frame")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise SyncError("expected a protocol object")
    return message


def expect_response(stream, *statuses):
    message = read_message(stream)
    if message is None or message.get("status") not in statuses:
        raise SyncError(f"unexpected receiver response {message!r}")
    return message


def compare(parent, name, digest):
    try:
        with regular_file(parent, name) as current:
            current_digest = hashlib.file_digest(current, "sha256").hexdigest()
    except FileNotFoundError:
        return "missing"
    return "identical" if current_digest == digest else "conflict"


def check_space(parent, required, reserve):
    space = os.fstatvfs(parent)
    if space.f_bavail * space.f_frsize < required + reserve:
        raise SyncError(f"upload would leave less than {reserve} bytes free")


def file_version(source):
    info = os.fstat(source.fileno())
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def copy_bytes(source, target, size, digest=None, *, version=None, decoder=None):
    while size:
        block = source.read(min(size, CHUNK_SIZE))
        if not block:
            raise SyncError("file stream ended before the declared size")
        if len(block) == size and version is not None and file_version(source) != version:
            raise SyncError("source changed during transfer")
        if decoder is not None:
            try:
                decoder.decode(block, final=len(block) == size)
            except UnicodeDecodeError:
                raise SyncError("lyric sidecar is not UTF-8") from None
        target.write(block)
        if digest is not None:
            digest.update(block)
        size -= len(block)
    target.flush()


def mark_pending(root):
    try:
        fd = os.open(PENDING_REFRESH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=root)
    except FileExistsError:
        return False
    os.close(fd)
    os.fsync(root)
    return True


def finish_refresh(root, refresh):
    refresh()
    os.unlink(PENDING_REFRESH, dir_fd=root)
    os.fsync(root)


def install(root, parent, name, size, expected_digest, source, owner, reserve):
    temp = ".melo-sync-" + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temp, flags, 0o600, dir_fd=parent)
    try:
        digest = hashlib.sha256()
        with os.fdopen(fd, "wb") as upload:
            decoder = (
                codecs.getincrementaldecoder("utf-8")()
                if Path(name).suffix.lower() in LYRICS else None
            )
            copy_bytes(source, upload, size, digest, decoder=decoder)
            if digest.hexdigest() != expected_digest:
                raise SyncError(f"SHA-256 mismatch for {name!r}")
            os.fchown(upload.fileno(), *owner)
            os.fchmod(upload.fileno(), FILE_MODE)
            os.fsync(upload.fileno())
        check_space(parent, 0, reserve)
        first = mark_pending(root)
        try:
            os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        except FileExistsError:
            if first:
                os.unlink(PENDING_REFRESH, dir_fd=root)
            status = compare(parent, name, expected_digest)
            if status == "missing":
                raise SyncError(f"destination disappeared during install at {name!r}") from None
            return status
        return "added"
    finally:
        os.unlink(temp, dir_fd=parent)
        os.fsync(parent)


def inspect_and_transfer(root, request, source, target, *, owner, apply, reserve):
    dirs = relative_parts(request.get("path"))
    name = dirs.pop()
    size, digest = request.get("size"), request.get("sha256")
    if type(size) is not int or size <= 0 or not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise SyncError("invalid asset size or SHA-256")

    try:
        with directory(dirs, start=root, owner=owner) as parent:
            status = compare(parent, name, digest)
    except FileNotFoundError:
        status = "missing"
    if status != "missing" or not apply:
        return status

    with directory(dirs, start=root, owner=owner, create=True) as parent:
        check_space(parent, size, reserve)
        send_message(target, {"status": "upload"})
        return install(root, parent, name, size, digest, source, owner, reserve)


def receive(source, target, *, root_path, owner, apply, retry, refresh, reserve=MIN_FREE_BYTES):
    with directory(root_path.parts[1:]) as root:
        require_library_dir(root, owner)
        if apply:
            fcntl.flock(root, fcntl.LOCK_EX)
        send_message(target, {"status": "ready", "version": 1})
        if retry:
            if read_message(source) is not None:
                raise SyncError("refresh retry accepts no assets")
            mark_pending(root)
            finish_refresh(root, refresh)
            send_message(target, {"status": "finished", "refreshed": True})
            return

        pending = apply and (root_path / PENDING_REFRESH).exists()
        try:
            while (request := read_message(source)) is not None:
                status = inspect_and_transfer(
                    root, request, source, target, owner=owner, apply=apply, reserve=reserve
                )
                pending |= status == "added"
                send_message(target, {"status": status})
        finally:
            if pending:
                finish_refresh(root, refresh)
        send_message(target, {"status": "finished", "refreshed": pending})


def ssh_command(target, *, apply, retry):
    if not SSH_TARGET.fullmatch(target):
        raise SyncError("use an SSH hostname, config alias, or user@host for --target")
    remote = REMOTE_RECEIVER
    if apply:
        remote += " --apply"
    if retry:
        remote += " --retry-refresh"
    return [
        "ssh", "-T",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ClearAllForwardings=yes",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "Tunnel=no",
        "-o", "ControlPath=none",
        "-o", "PermitLocalCommand=no",
        "--", target, remote,
    ]


def sync(command, music_dir, *, apply, retry):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        ready = expect_response(process.stdout, "ready")
        if ready.get("version") != 1:
            raise SyncError("receiver protocol version differs from the client")
        counts = dict.fromkeys(("missing", "identical", "conflict", "added"), 0)
        if not retry:
            with directory(music_dir.absolute().parts[1:]) as root:
                audio_status = {}
                for path, source in local_assets(root):
                    stem, suffix = os.path.splitext(path)
                    if suffix.lower() in LYRICS and not audio_status.get(stem):
                        counts["conflict"] += 1
                        print(f"conflict: {json.dumps(path, ensure_ascii=False)}", flush=True)
                        continue
                    version = file_version(source)
                    size = version[0]
                    if size == 0:
                        raise SyncError(f"empty source file at {path!r}")
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                    if file_version(source) != version:
                        raise SyncError(f"source changed while hashing {path!r}")
                    send_message(process.stdin, {"path": path, "sha256": digest, "size": size})
                    status = expect_response(
                        process.stdout, "upload", "missing", "identical", "conflict"
                    )["status"]
                    if status == "upload":
                        if not apply:
                            raise SyncError("receiver requested a file in dry-run mode")
                        source.seek(0)
                        copy_bytes(source, process.stdin, size, version=version)
                        status = expect_response(process.stdout, "added", "identical", "conflict")["status"]
                    if suffix.lower() in AUDIO:
                        audio_status[stem] = stem not in audio_status and (
                            status in ("identical", "added") or (not apply and status == "missing")
                        )
                    counts[status] += 1
                    if status != "identical":
                        print(f"{status}: {json.dumps(path, ensure_ascii=False)}", flush=True)
        process.stdin.close()
        result = expect_response(process.stdout, "finished")
        if process.wait() != 0:
            raise SyncError("SSH receiver exited with an error")
    print(" ".join(f"{status}={count}" for status, count in counts.items()), flush=True)
    if result.get("refreshed"):
        print("library refreshed", flush=True)
    return 1 if counts["conflict"] else 0


def run_hook():
    try:
        subprocess.run([REFRESH_HOOK], stdin=subprocess.DEVNULL, stdout=sys.stderr, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SyncError(f"library refresh failed ({exc}). Retry with --apply --retry-refresh") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="SSH config alias or user@host")
    parser.add_argument("--music-dir", type=Path, help="source directory (default: ~/Music/Melo Vault)")
    parser.add_argument("--apply", action="store_true", help="install missing assets and refresh the library")
    parser.add_argument("--retry-refresh", action="store_true", help="only rerun the server refresh hook")
    parser.add_argument("--receive", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.retry_refresh and not args.apply:
        parser.error("--retry-refresh requires --apply")
    try:
        if args.receive:
            if args.target is not None or args.music_dir is not None:
                parser.error("--receive uses the fixed server library path")
            if os.geteuid() != 0:
                raise SyncError("the receiver must run as root")
            receive(
                sys.stdin.buffer, sys.stdout.buffer, root_path=MUSIC_ROOT,
                owner=(0, grp.getgrnam("melovault").gr_gid), apply=args.apply,
                retry=args.retry_refresh, refresh=run_hook,
            )
            return 0
        if args.target is None:
            parser.error("--target is required")
        music_dir = args.music_dir or Path("~/Music/Melo Vault")
        return sync(
            ssh_command(args.target, apply=args.apply, retry=args.retry_refresh),
            music_dir.expanduser(), apply=args.apply, retry=args.retry_refresh,
        )
    except (SyncError, OSError, KeyError, ValueError) as exc:
        print(f"sync originals: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
