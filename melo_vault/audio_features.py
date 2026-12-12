"""Measure a bounded sample from explicitly supplied local music files."""

import json
import math
import os
import shutil
import stat
import subprocess
import sys
from array import array
from pathlib import Path, PurePosixPath

from . import catalog, db

_SAMPLE_RATE = 24_000
_CHANNELS = 2
_SECONDS = 180
_SECTION_SECONDS = 10
_MAX_FILE_BYTES = 512 * 1024 * 1024
_MAX_INDEX_ENTRIES = 100_000
_TIMEOUT = 30
_VERSION = 2
_DEMUXERS = "aac,aiff,ape,asf,flac,matroska,mov,mp3,ogg,wav,wv"
_TABLE = """
CREATE TABLE IF NOT EXISTS organize_audio (
    nav_key TEXT PRIMARY KEY REFERENCES nav_track(nav_key),
    fingerprint TEXT NOT NULL,
    catalog_path TEXT NOT NULL,
    metrics TEXT NOT NULL
)
"""


class AudioError(ValueError):
    """A per-track failure with a safe message for command output."""


def cached(conn):
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'organize_audio'").fetchone():
        return {row["nav_key"]: row for row in conn.execute("SELECT * FROM organize_audio")}
    return {}


def cached_metrics(track, rows):
    row = rows.get(track["nav_key"])
    if (row is not None and not track["missing"] and row["catalog_path"] == track["path"]
            and json.loads(row["fingerprint"])[0] == _VERSION):
        return json.loads(row["metrics"])
    return None


class MusicFiles:
    def __init__(self, root):
        self.root = root
        self.by_name = None

    def _index(self):
        by_name = {}
        entries = 0

        pending = [()]
        while pending:
            parent = pending.pop()
            directory = self._open_directory(parent)
            try:
                with os.scandir(directory) as iterator:
                    for entry in iterator:
                        entries += 1
                        if entries > _MAX_INDEX_ENTRIES:
                            raise AudioError("音乐目录超过回退搜索上限")
                        parts = (*parent, entry.name)
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(parts)
                        elif entry.is_file(follow_symlinks=False):
                            by_name.setdefault(entry.name, []).append(parts)
            finally:
                os.close(directory)
        self.by_name = by_name

    def open(self, nav_path):
        path = PurePosixPath(nav_path)
        if (not path.name or ".." in path.parts or "\\" in nav_path or "://" in nav_path
                or any(ord(character) < 32 or ord(character) == 127 for character in nav_path)):
            raise AudioError("曲库路径不安全")
        if path.is_absolute():
            direct = path.relative_to(self.root).parts if path.is_relative_to(self.root) else ()
            suffix = path.parts[1:]
        else:
            direct = suffix = path.parts
        if direct:
            try:
                return self._open_under_root(direct)
            except FileNotFoundError:
                pass
        if self.by_name is None:
            self._index()
        candidates = self.by_name.get(path.name, ())
        for length in range(len(suffix), 0, -1):
            matches = [parts for parts in candidates if parts[-length:] == suffix[-length:]]
            if len(matches) > 1:
                raise AudioError("本地文件匹配不唯一")
            if matches:
                if length == 1 and len(suffix) > 1:
                    raise AudioError("仅文件名相同，无法核实所属目录")
                return self._open_under_root(matches[0])
        raise AudioError("未找到本地文件")

    def _open_directory(self, parts):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
        directory = os.open(self.root, flags)
        try:
            for part in parts:
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
        except BaseException:
            os.close(directory)
            raise
        return directory

    def _open_under_root(self, parts):
        directory = self._open_directory(parts[:-1])
        try:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise AudioError("音源需要普通文件")
            if not 0 < info.st_size <= _MAX_FILE_BYTES:
                raise AudioError("音源大小超出分析范围")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise


def _fingerprint(handle):
    info = os.fstat(handle.fileno())
    return json.dumps([_VERSION, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])


def _dbfs(amplitude):
    return round(20 * math.log10(amplitude / 32768), 2) if amplitude else None


def _measure(ffmpeg, handle):
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
             "-protocol_whitelist", "fd", "-format_whitelist", _DEMUXERS,
             "-probesize", "5000000", "-analyzeduration", "5000000",
             "-i", "fd:", "-map", "0:a:0", "-t", str(_SECONDS),
             "-ac", str(_CHANNELS), "-ar", str(_SAMPLE_RATE), "-f", "s16le", "pipe:1"],
            stdin=handle, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise AudioError("ffmpeg 分析超时") from None
    except subprocess.CalledProcessError:
        raise AudioError("ffmpeg 无法解码本地音源") from None
    if not result.stdout or len(result.stdout) % (_CHANNELS * 2):
        raise AudioError("音源没有有效的 PCM 样本")

    samples = array("h", result.stdout)
    if sys.byteorder == "big":
        samples.byteswap()
    section_width = _SECTION_SECONDS * _SAMPLE_RATE * _CHANNELS
    sections = []
    total_squares = 0
    peak = 0
    view = memoryview(samples)
    for start in range(0, len(samples), section_width):
        chunk = view[start:start + section_width]
        squares = sum(sample * sample for sample in chunk)
        total_squares += squares
        peak = max(peak, abs(min(chunk)), abs(max(chunk)))
        if len(chunk) == section_width:
            sections.append(_dbfs(math.sqrt(squares / len(chunk))))
    spread = None
    if len(sections) >= 2:
        # Clamp complete sections to the measurement floor only when computing spread.
        levels = [max(-90, value) if value is not None else -90 for value in sections]
        spread = round(max(levels) - min(levels), 2)
    return {
        "seconds": round(len(samples) / (_SAMPLE_RATE * _CHANNELS), 3),
        "rms_dbfs": _dbfs(math.sqrt(total_squares / len(samples))),
        "peak_dbfs": _dbfs(peak),
        "section_rms_dbfs": sections,
        "section_spread_db": spread,
    }


def analyze(conn, root, *, key=None, limit=20, offset=0):
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("分析分页需要非负偏移和 1 至 100 首曲目")
    try:
        root = root.expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("音乐根目录不可用") from None
    if not root.is_dir():
        raise ValueError("音乐根目录需要是目录")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ValueError("本地分析需要支持 fd 协议的 ffmpeg")
    with db.transaction(conn, write=False):
        tracks = catalog.tracks(conn)
        previous = cached(conn)
    if key is not None:
        tracks = [track for track in tracks if key in (track["key"], track["nav_key"])]
        if not tracks:
            raise ValueError("找不到稳定曲目键")
    else:
        tracks = [track for track in tracks if track["nav_key"]]
    tracks.sort(key=lambda row: row["key"])

    files = MusicFiles(root)
    items = []
    for track in tracks[offset:offset + limit]:
        item = {"key": track["key"], "status": "unavailable"}
        items.append(item)
        if track["missing"] or not track["path"]:
            item["reason"] = "曲库没有可用音源路径"
            continue
        nav_key = track["nav_key"]
        try:
            with files.open(track["path"]) as handle:
                fingerprint = _fingerprint(handle)
                existing = previous.get(nav_key)
                if existing is not None and existing["fingerprint"] == fingerprint:
                    metrics = cached_metrics(track, previous)
                    if metrics is not None:
                        item.update(status="unchanged", metrics=metrics)
                        continue
                item["status"] = "failed"
                metrics = _measure(ffmpeg, handle)
                if fingerprint != _fingerprint(handle):
                    raise AudioError("分析期间音源发生变化")
            with db.transaction(conn):
                current = conn.execute("SELECT path, missing FROM nav_track WHERE nav_key = ?", (nav_key,)).fetchone()
                if current is None or current["missing"] or current["path"] != track["path"]:
                    raise AudioError("分析期间曲库路径发生变化")
                conn.execute(_TABLE)
                conn.execute("""
                    INSERT INTO organize_audio VALUES (?, ?, ?, ?)
                    ON CONFLICT(nav_key) DO UPDATE SET
                        fingerprint = excluded.fingerprint, catalog_path = excluded.catalog_path,
                        metrics = excluded.metrics
                """, (nav_key, fingerprint, track["path"], json.dumps(metrics)))
            item.update(status="analyzed", metrics=metrics)
        except AudioError as exc:
            item["reason"] = str(exc)
        except OSError:
            item["reason"] = "无法安全打开或读取本地音源"
        if "reason" in item and nav_key in previous:
            with db.transaction(conn):
                conn.execute(
                    "DELETE FROM organize_audio WHERE nav_key = ? AND fingerprint = ? AND catalog_path = ?",
                    (nav_key, previous[nav_key]["fingerprint"], track["path"]),
                )
    end = offset + limit
    return {
        "total": len(tracks), "offset": offset, "next_offset": end if end < len(tracks) else None,
        "items": items,
    }


def register(commands):
    parser = commands.add_parser("analyze", help="分析指定本地目录中的音量及分段动态")
    parser.add_argument("--music-dir", type=Path, required=True)
    parser.add_argument("--key")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--offset", type=int, default=0)
    parser.set_defaults(handler=lambda args, conn: analyze(
        conn, args.music_dir, key=args.key, limit=args.limit, offset=args.offset,
    ))
