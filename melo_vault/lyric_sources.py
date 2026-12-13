from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from . import audio_index, catalog, db, nav_transport
from .lyric_providers import LOG as PROVIDER_LOG
from .lyric_providers import MAX_LYRIC, ProviderError, PublicSources, Recording

LOG = logging.getLogger(__name__)
_SOURCES = ("amll", "lrclib")
_SUFFIXES = (".ttml", ".elrc", ".lrc")
_DEFAULT_ROOT = Path("~/Music/Melo Vault")
_MISS_RETRY = 86400
_ERROR_RETRY = 900
_STATE_VERSION = 1
_DEMUXERS = "aac,aiff,ape,asf,caf,dsf,flac,matroska,mov,mp3,ogg,tta,wav,wv"
_PROBE_TAG_NAMES = "lyrics,lyrics-eng,lyrics-und,unsyncedlyrics,syncedlyrics,unsynced lyrics,USLT,SYLT"

_CHECKPOINTS = """
CREATE TABLE IF NOT EXISTS lyrics_acquisition (
    library TEXT NOT NULL,
    nav_key TEXT NOT NULL,
    policy TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL,
    source TEXT,
    reference TEXT,
    evidence TEXT,
    kind TEXT,
    suffix TEXT,
    sha256 TEXT,
    diagnostics TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    retry_at INTEGER NOT NULL,
    PRIMARY KEY (library, nav_key, policy)
)
"""
_PAUSES = """
CREATE TABLE IF NOT EXISTS lyrics_source_pause (
    source TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    retry_at INTEGER NOT NULL
)
"""


@dataclass(frozen=True)
class LocalTrack:
    key: str
    recording: Recording
    parts: tuple[str, ...]
    identity: tuple[int, ...]
    fingerprint: str
    stem: str


@dataclass(frozen=True)
class Probe:
    duration: float
    embedded: bool


class LocalError(ValueError):
    pass


def _catalog_rows(conn):
    database = conn.execute("PRAGMA database_list").fetchone()[2]
    account = nav_transport.configured_account(Path(database).parent) if database else None
    if account:
        server_key = account.server_key
    else:
        servers = conn.execute("SELECT DISTINCT server_key FROM nav_track WHERE missing = 0 LIMIT 2").fetchall()
        if len(servers) > 1:
            raise ValueError("请先选择要使用的 Navidrome 账号。")
        if not servers:
            return ()
        server_key = servers[0][0]
    return conn.execute("""
        SELECT t.nav_key, t.title, t.artists, t.album, t.duration, t.path,
               q.mid, q.title AS qq_title, q.artists AS qq_artists, q.album AS qq_album
        FROM nav_track AS t
        LEFT JOIN match_pair AS m ON m.nav_key = t.nav_key AND m.action IN ('auto', 'confirm')
        LEFT JOIN qq_current AS q ON q.mid = m.mid
        WHERE t.missing = 0 AND t.server_key = ?
        ORDER BY t.nav_key
    """, (server_key,))


def _known_mid(row):
    mid = row["mid"]
    if (
        mid and re.fullmatch(r"[a-zA-Z0-9]{1,64}", mid)
        and row["qq_title"] and catalog._signature(row) == catalog._signature({
            "title": row["qq_title"], "artists": row["qq_artists"],
        })
        and catalog._normalized(row["album"] or "")
        and catalog._normalized(row["album"] or "") == catalog._normalized(row["qq_album"] or "")
    ):
        return mid
    return None


def _seconds(value):
    if type(value) not in (float, int):
        return 0.0
    return float(value) if 0 < value <= 86400 else 0.0


def _local_track(root, root_fd, row):
    parts = audio_index._relative_path(root, row["path"])
    if not parts or any("\\" in part or any(ord(char) < 32 for char in part) for part in parts):
        raise LocalError("invalid_path")
    try:
        fd = audio_index._open_at(root_fd, parts, audio_index._FILE, {})
        try:
            info = os.fstat(fd)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        raise LocalError("unverified_audio") from None
    if not info.st_size:
        raise LocalError("empty_audio")
    recording = Recording(
        row["title"], tuple(json.loads(row["artists"])), row["album"] or "",
        _seconds(row["duration"]), _known_mid(row),
    )
    identity = tuple(audio_index._file_stat(info))
    fingerprint = hashlib.sha256(
        json.dumps([_STATE_VERSION, parts, identity, recording.__dict__]).encode()
    ).hexdigest()
    return LocalTrack(row["nav_key"], recording, parts, identity, fingerprint, Path(parts[-1]).stem)


@contextmanager
def _parent_directory(root_fd, parts):
    fd = (
        audio_index._open_at(root_fd, parts[:-1], audio_index._DIRECTORY, {})
        if len(parts) > 1 else os.dup(root_fd)
    )
    try:
        yield fd
    finally:
        os.close(fd)


def _present(directory, stem):
    for suffix in _SUFFIXES:
        try:
            entry = os.stat(stem + suffix, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(entry.st_mode):
            return suffix
        raise LocalError("unsafe_sidecar")
    return None


def _same_audio(directory, track):
    info = os.stat(track.parts[-1], dir_fd=directory, follow_symlinks=False)
    return stat.S_ISREG(info.st_mode) and tuple(audio_index._file_stat(info)) == track.identity


def _inspect_audio(fd):
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise LocalError("ffprobe_missing")
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "fd", "-format_whitelist", _DEMUXERS,
             "-probesize", "5000000", "-analyzeduration", "5000000", "-show_entries",
             f"format=duration:format_tags={_PROBE_TAG_NAMES}:stream_tags={_PROBE_TAG_NAMES}",
             "-of", "json", "-i", "fd:"],
            stdin=fd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        raise LocalError("ffprobe_failed") from None
    try:
        data = json.loads(result.stdout)
        metadata = [data["format"], *data.get("streams", ())]
        embedded = any(
            isinstance(value, str) and value.strip()
            for item in metadata for value in item.get("tags", {}).values()
        )
        duration = _seconds(float(data["format"].get("duration", 0)))
    except (UnicodeDecodeError, ValueError, TypeError, KeyError, AttributeError):
        raise LocalError("ffprobe_failed") from None
    return Probe(duration, embedded)


def _scan(conn, root, root_fd):
    states = {}
    tracks = {}
    stems = {}
    for row in _catalog_rows(conn):
        key = row["nav_key"]
        try:
            track = _local_track(root, root_fd, row)
            with _parent_directory(root_fd, track.parts) as directory:
                suffix = _present(directory, track.stem)
                info = os.fstat(directory)
            if suffix:
                states[key] = ("existing", suffix)
            else:
                stem = (info.st_dev, info.st_ino, catalog._normalized(track.stem))
                stems.setdefault(stem, []).append(key)
            tracks[key] = track
        except (LocalError, OSError) as exc:
            states[key] = ("unsafe_or_missing", str(exc) if isinstance(exc, LocalError) else "directory_changed")
    for keys in stems.values():
        if len(keys) > 1:
            for key in keys:
                states[key] = ("unsafe_or_missing", "shared_stem")
    return tracks, states


def _contains_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)).fetchone()


def _checkpoints(conn, library):
    if not _contains_table(conn, "lyrics_acquisition"):
        return {}
    rows = conn.execute(
        "SELECT * FROM lyrics_acquisition WHERE library = ? ORDER BY updated_at DESC, policy", (library,)
    )
    grouped = {}
    for row in rows:
        grouped.setdefault(row["nav_key"], []).append(row)
    return grouped


def _safe_result(row):
    result = {"key": row["nav_key"], "state": row["state"],
              "diagnostics": json.loads(row["diagnostics"]), "updated_at": row["updated_at"]}
    for name in ("source", "reference", "evidence", "kind", "suffix", "sha256", "retry_at"):
        if row[name]:
            result[name] = row[name]
    return result


def _result(track, state, *, lyric=None, diagnostics=(), retry_at=0):
    result = {"key": track.key, "state": state, "diagnostics": list(diagnostics)}
    if lyric:
        result.update(
            source=lyric.source, reference=lyric.reference, evidence=lyric.match,
            kind=lyric.kind, suffix=lyric.suffix, sha256=hashlib.sha256(lyric.content).hexdigest(),
        )
    if retry_at:
        result["retry_at"] = retry_at
    return result


def _save(conn, library, policy, track, result):
    values = (
        library, track.key, policy, track.fingerprint, result["state"], result.get("source"),
        result.get("reference"), result.get("evidence"), result.get("kind"), result.get("suffix"),
        result.get("sha256"), json.dumps(result["diagnostics"]), int(time.time()), result.get("retry_at", 0),
    )
    with db.transaction(conn):
        conn.execute("""
            INSERT INTO lyrics_acquisition VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(library, nav_key, policy) DO UPDATE SET
                fingerprint = excluded.fingerprint, state = excluded.state, source = excluded.source,
                reference = excluded.reference, evidence = excluded.evidence, kind = excluded.kind,
                suffix = excluded.suffix, sha256 = excluded.sha256, diagnostics = excluded.diagnostics,
                updated_at = excluded.updated_at, retry_at = excluded.retry_at
        """, values)


def _sidecar_digest(root_fd, track, suffix):
    try:
        with _parent_directory(root_fd, track.parts) as directory:
            fd = os.open(track.stem + suffix, audio_index._FILE, dir_fd=directory)
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    return None
                data = handle.read(MAX_LYRIC + 1)
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest() if len(data) <= MAX_LYRIC else None


def _published_receipt(root_fd, track, suffix, checkpoints):
    matching = [
        row for row in checkpoints if row["suffix"] == suffix and row["sha256"]
        and row["state"] in ("staged", "installed")
    ]
    if matching:
        checksum = _sidecar_digest(root_fd, track, suffix)
        for row in matching:
            if row["sha256"] == checksum:
                return _safe_result(row) | {"state": "installed"}
    return None


def _install(root, root_fd, track, lyric, stage):
    name = track.stem + lyric.suffix
    temp_name = ".melo-lyric-" + uuid4().hex
    with _parent_directory(root_fd, track.parts) as directory:
        if not _same_audio(directory, track):
            raise LocalError("audio_changed")
        if _present(directory, track.stem):
            raise LocalError("existing_sidecar")
        with os.fdopen(
            os.open(temp_name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory), "wb"
        ) as handle:
            try:
                handle.write(lyric.content)
                handle.flush()
                os.fsync(handle.fileno())
                stage()
                with (
                    audio_index._open_root(root) as current_root,
                    _parent_directory(current_root, track.parts) as current,
                ):
                    if not os.path.samestat(os.fstat(directory), os.fstat(current)):
                        raise LocalError("directory_changed")
                    if not _same_audio(current, track):
                        raise LocalError("audio_changed")
                    if _present(current, track.stem):
                        raise LocalError("existing_sidecar")
                    os.link(temp_name, name, src_dir_fd=directory, dst_dir_fd=current, follow_symlinks=False)
                    try:
                        os.fsync(current)
                    except OSError:
                        return "directory_sync_failed"
            finally:
                os.unlink(temp_name, dir_fd=directory)
    return None


def _library_id(root):
    return hashlib.sha256(os.fsencode(root)).hexdigest()


def _root_path(music_dir):
    try:
        return Path(music_dir).expanduser().resolve(strict=True)
    except (RuntimeError, OSError):
        raise ValueError("找不到音乐目录，请检查 --music-dir。") from None


@contextmanager
def _exclusive_scan(root_fd):
    try:
        fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise ValueError("这个音乐目录已有歌词抓取任务在运行。") from None
    try:
        yield
    finally:
        fcntl.flock(root_fd, fcntl.LOCK_UN)


class _ProviderRun:
    def __init__(self, conn, clients, sources, apply):
        self.conn = conn
        self.clients = clients
        self.sources = sources
        self.apply = apply
        self.errors = Counter()
        self.pause = {}
        if _contains_table(conn, "lyrics_source_pause"):
            self.pause = {
                row["source"]: row["retry_at"] for row in
                conn.execute("SELECT * FROM lyrics_source_pause WHERE retry_at > ?", (int(time.time()),))
            }

    def lookup(self, recording):
        diagnostics = []
        failed = False
        for source in self.sources:
            if self.pause.get(source, 0) > time.time():
                diagnostics.append(source + ":cooldown")
                failed = True
                continue
            try:
                lyric = getattr(self.clients, source)(recording)
            except ProviderError as exc:
                reason = exc.reason
                diagnostics.append(f"{source}:{reason}")
                if reason in ("ambiguous", "invalid_ttml", "invalid_lrc"):
                    continue
                failed = True
                if reason == "lyric_unavailable":
                    continue
                bad_index = reason in ("invalid_index", "index_unreadable")
                self.errors[source] += 1
                if exc.retry_after or self.errors[source] >= 2 or bad_index:
                    retry_at = int(time.time()) + (exc.retry_after or _ERROR_RETRY)
                    self.pause[source] = retry_at
                    LOG.warning("lyrics source=%s paused reason=%s", source, reason)
                    if self.apply and not bad_index:
                        self.conn.execute("""
                            INSERT INTO lyrics_source_pause VALUES (?, ?, ?)
                            ON CONFLICT(source) DO UPDATE
                                SET reason = excluded.reason, retry_at = excluded.retry_at
                                WHERE excluded.retry_at > lyrics_source_pause.retry_at
                        """, (source, reason, retry_at))
                continue

            self.errors[source] = 0
            if lyric:
                return lyric, "matched", diagnostics, 0
        state = "provider_error" if failed else "unmatched"
        retry_at = int(time.time()) + (_ERROR_RETRY if failed else _MISS_RETRY)
        return None, state, diagnostics, retry_at


def _fetch_one(root, root_fd, track, probe_audio, run, apply, save):
    try:
        fd = audio_index._open_at(root_fd, track.parts, audio_index._FILE, {})
        try:
            if tuple(audio_index._file_stat(os.fstat(fd))) != track.identity:
                raise LocalError("audio_changed")
            inspection = probe_audio(fd)
        finally:
            os.close(fd)
    except (LocalError, OSError) as exc:
        reason = str(exc) if isinstance(exc, LocalError) else "audio_changed"
        return _result(track, "local_error", diagnostics=[reason], retry_at=int(time.time()) + _ERROR_RETRY)
    if inspection.embedded:
        return _result(track, "embedded")
    duration = inspection.duration or track.recording.duration
    if not duration or (
        inspection.duration and track.recording.duration
        and abs(inspection.duration - track.recording.duration) > 2
    ):
        return _result(track, "duration_unverified", retry_at=int(time.time()) + _MISS_RETRY)
    recording = Recording(
        track.recording.title, track.recording.artists, track.recording.album, duration, track.recording.qq_mid
    )
    lyric, state, diagnostics, retry_at = run.lookup(recording)
    if lyric is None or not apply:
        return _result(track, state, lyric=lyric, diagnostics=diagnostics, retry_at=retry_at)
    staged = _result(track, "staged", lyric=lyric, diagnostics=diagnostics)
    try:
        warning = _install(root, root_fd, track, lyric, lambda: save(staged))
    except (LocalError, OSError) as exc:
        reason = str(exc) if isinstance(exc, LocalError) else "publish_failed"
        if _sidecar_digest(root_fd, track, lyric.suffix) == staged["sha256"]:
            return staged | {"state": "installed", "diagnostics": [*diagnostics, reason]}
        return _result(track, "local_error", diagnostics=[*diagnostics, reason],
                       retry_at=int(time.time()) + _ERROR_RETRY)
    if warning:
        staged["diagnostics"].append(warning)
    return staged | {"state": "installed"}


def scan(conn, music_dir=_DEFAULT_ROOT, *, apply=False, limit=None, source="auto",
         amll_index=None, retry=False, clients=None, probe_audio=None, recordings=None):
    """Acquire lyrics for pending catalog files after a library refresh."""
    if source not in ("auto", *_SOURCES) or (limit is not None and limit <= 0):
        raise ValueError("歌词来源或批量上限无效。")
    root = _root_path(music_dir)
    library = _library_id(root)
    sources = _SOURCES if source == "auto" else (source,)
    if amll_index is not None:
        amll_index = Path(amll_index).expanduser()
    policy = source
    if amll_index is not None and "amll" in sources:
        try:
            index_identity = audio_index._file_stat(amll_index.stat())
        except OSError:
            index_identity = None
        override = json.dumps([str(amll_index.absolute()), index_identity])
        policy += ":" + hashlib.sha256(override.encode()).hexdigest()
    if apply:
        with db.transaction(conn):
            conn.execute(_CHECKPOINTS)
            conn.execute(_PAUSES)
    clients = clients if clients is not None else PublicSources(amll_index=amll_index)
    probe_audio = probe_audio if probe_audio is not None else _inspect_audio
    with audio_index._open_root(root) as root_fd, _exclusive_scan(root_fd) if apply else nullcontext():
        tracks, states = _scan(conn, root, root_fd)
        checkpoints = _checkpoints(conn, library)
        now = int(time.time())
        pending = []
        counts = Counter(state for state, _ in states.values())
        results = [
            {"key": key, "state": state, "diagnostics": [detail]}
            for key, (state, detail) in states.items() if state != "existing"
        ]
        selected = set(recordings or [])
        for key, track in tracks.items():
            if key in states or (selected and key not in selected):
                continue
            previous = next(
                (row for row in checkpoints.get(key, ()) if row["fingerprint"] == track.fingerprint
                 and (row["policy"] == policy or row["state"] == "embedded")), None,
            )
            if previous and previous["state"] == "embedded":
                counts["embedded"] += 1
            elif previous and previous["retry_at"] > now and not retry:
                counts["checkpointed"] += 1
            else:
                pending.append((previous is not None, track))
        pending.sort(key=lambda item: item[0])
        run = _ProviderRun(conn, clients, sources, apply)
        counts["pending"] = max(0, len(pending) - limit) if limit is not None else 0
        for _, track in pending[:limit]:
            def save(result, track=track):
                _save(conn, library, policy, track, result)

            result = _fetch_one(root, root_fd, track, probe_audio, run, apply, save)
            if apply:
                save(result)
            counts[result["state"]] += 1
            results.append(result)
            LOG.info("lyrics key=%s state=%s source=%s diagnostics=%s",
                     track.key, result["state"], result.get("source", "-"),
                     ",".join(result["diagnostics"]) or "-")
        return {"applied": apply, "source": source, "total": len(states.keys() | tracks.keys()),
                "counts": dict(counts), "results": results}


def status(conn, music_dir=_DEFAULT_ROOT):
    """Read filesystem coverage and current acquisition checkpoints without network calls."""
    root = _root_path(music_dir)
    checkpoints = _checkpoints(conn, _library_id(root))
    counts = Counter()
    results = []
    with audio_index._open_root(root) as root_fd:
        tracks, states = _scan(conn, root, root_fd)
        for key in sorted(tracks.keys() | states.keys()):
            state, detail = states.get(key, ("pending", None))
            track = tracks.get(key)
            rows = [
                row for row in checkpoints.get(key, ())
                if track and row["fingerprint"] == track.fingerprint
            ]
            if state == "existing":
                result = _published_receipt(root_fd, track, detail, rows) or {
                    "key": key, "state": state, "suffix": detail,
                }
            elif state == "unsafe_or_missing":
                result = {"key": key, "state": state, "diagnostics": [detail]}
            elif rows:
                result = _safe_result(rows[0])
                if result["state"] in ("staged", "installed"):
                    result = {"key": key, "state": state}
            else:
                result = {"key": key, "state": state}
            if track:
                result["path_id"] = hashlib.sha256(os.fsencode("/".join(track.parts))).hexdigest()
            counts[result["state"]] += 1
            results.append(result)
    return {"total": len(results), "counts": dict(counts), "results": results}


_LABELS = {
    "existing": "已有旁挂歌词", "embedded": "已有内嵌歌词", "installed": "已写入",
    "matched": "预览匹配", "unmatched": "未匹配", "provider_error": "歌词来源暂不可用",
    "local_error": "本地检查或写入失败", "pending": "待处理", "checkpointed": "已检查，暂不重试",
    "staged": "写入待核对", "duration_unverified": "时长未核实", "unsafe_or_missing": "音频路径未核实",
}


def _render(result):
    lines = [f"曲目  {result['total']}"]
    lines.extend(f"{label}  {result['counts'][state]}" for state, label in _LABELS.items()
                 if result["counts"].get(state))
    if result.get("applied") is False:
        lines.append("预览模式，使用 --apply 写入歌词。")
    for reason, count in sorted(Counter(
        reason for row in result["results"] for reason in row.get("diagnostics", ())
    ).items()):
        lines.append(f"  {reason}  {count}")
    return "\n".join(lines)


def _fetch_command(args, conn):
    handler = logging.StreamHandler(sys.stderr)
    level = logging.INFO if args.verbose else logging.WARNING
    handler.setLevel(level)
    LOG.addHandler(handler)
    PROVIDER_LOG.addHandler(handler)
    previous = LOG.level, PROVIDER_LOG.level
    LOG.setLevel(level)
    PROVIDER_LOG.setLevel(level)
    try:
        return scan(conn, args.music_dir, apply=args.apply, limit=args.limit, source=args.source,
                    amll_index=args.amll_index, retry=args.retry, recordings=args.recording)
    finally:
        for logger, old_level in zip((LOG, PROVIDER_LOG), previous):
            logger.removeHandler(handler)
            logger.setLevel(old_level)


def register(subparsers):
    fetch = subparsers.add_parser("fetch", help="为本地曲库匹配歌词")
    fetch.set_defaults(handler=_fetch_command, renderer=_render)
    fetch.add_argument("--recording", action="append", help="仅处理指定录音键，可重复")
    fetch.add_argument("--apply", action="store_true", help="写入同名歌词文件")
    fetch.add_argument("--limit", type=int, metavar="N", help="最多检查 N 首待处理歌曲")
    fetch.add_argument("--source", choices=("auto", "amll", "lrclib"), default="auto", help="指定公开歌词源")
    fetch.add_argument("--amll-index", type=Path, metavar="PATH", help="使用本地 AMLL 元数据索引")
    fetch.add_argument("--retry", action="store_true", help="立即重新检查未匹配的歌曲")
    fetch.add_argument("--verbose", action="store_true", help="在标准错误输出中显示每首歌的处理状态")

    check = subparsers.add_parser("status", help="查看歌词覆盖和抓取记录")
    check.set_defaults(handler=lambda args, conn: status(conn, args.music_dir), renderer=_render)
    for command in (fetch, check):
        command.add_argument("--music-dir", type=Path, default=_DEFAULT_ROOT, metavar="PATH",
                             help="音乐目录，默认为 ~/Music/Melo Vault")
