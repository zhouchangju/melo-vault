"""Import local Navidrome playback events and summarize their signals."""

import hashlib
import json
import os
import stat
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import db, navidrome, telemetry
from .nav_transport import clean_text, configured_account, username_key

_STORAGE = Path("runtime/data/plugins/melo-listening/storage")
_KINDS = {"now_playing", "scrobble", "playback_report"}
_STATES = {"starting", "playing", "paused", "stopped", "expired"}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS listening_account (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        server_key TEXT NOT NULL,
        username_digest TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS listening_event (
        digest TEXT PRIMARY KEY,
        nav_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        timestamp_ms INTEGER NOT NULL,
        duration_ms INTEGER,
        position_ms INTEGER,
        state TEXT,
        player_id TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS listening_event_track_time
    ON listening_event (nav_id, timestamp_ms)
    """,
    """
    CREATE TABLE IF NOT EXISTS listening_log (
        name TEXT PRIMARY KEY,
        version TEXT NOT NULL,
        valid INTEGER NOT NULL,
        skipped INTEGER NOT NULL
    )
    """,
)


def _text(value):
    return clean_text(value) and len(value) <= 512


def _integer(value, maximum=(1 << 53) - 1):
    return type(value) is int and 0 <= value <= maximum


def _event(line, username):
    record = json.loads(line)
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
        return None
    owner = record.get("username")
    nav_id, kind, timestamp = (record.get(key) for key in ("nav_id", "kind", "timestamp_ms"))
    if (not _text(owner) or username_key(owner) != username or not _text(nav_id)
            or not isinstance(kind, str) or kind not in _KINDS or not _integer(timestamp, 253402300799999)):
        return None
    duration = record.get("duration_ms")
    position = record.get("position_ms")
    state, player = None, None
    if kind == "playback_report":
        state, player = record.get("state"), record.get("player_id")
        if not isinstance(state, str) or state not in _STATES or (player is not None and not _text(player)):
            return None
    if kind == "scrobble":
        position = None
    if any(value is not None and not _integer(value) for value in (duration, position)):
        return None
    return nav_id, kind, timestamp, duration, position, state, player


def _event_paths(home):
    directory = Path(home)
    for parent in _STORAGE.parts:
        directory /= parent
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return []
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("播放记录目录无效")
    if info.st_mode & 0o077:
        raise ValueError("播放记录目录必须采用私有权限（目录 700）")
    return sorted(directory.glob("events-*.jsonl"))


def _open_log(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def catch_up(conn, home, client):
    """Consume new local reports only for a backend already bound to this catalog."""
    if not _event_paths(home):
        return
    servers = {r[0] for r in conn.execute("SELECT DISTINCT server_key FROM nav_track")}
    if servers == {client.server_key} or _has_account(conn, client.server_key):
        ingest(conn, home, client.server_key, client.username)


def _log_version(info):
    return json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])


def ingest(conn, home, server_key, username):
    """Import complete rows for one account in the same transaction as its binding."""
    if not _text(server_key) or not _text(username):
        raise ValueError("播放记录的 Navidrome 账号或服务标识无效")
    username = username_key(username)
    account_digest = hashlib.sha256(username.encode()).hexdigest()
    result = {"imported": 0, "unchanged": 0, "skipped": 0}
    try:
        with db.transaction(conn):
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO listening_account VALUES (1, ?, ?) ON CONFLICT(singleton) DO NOTHING",
                (server_key, account_digest),
            )
            binding = conn.execute("SELECT server_key, username_digest FROM listening_account").fetchone()
            if tuple(binding) != (server_key, account_digest):
                raise ValueError("播放记录已绑定到另一个 Navidrome 服务或账号")
            for path in _event_paths(home):
                with suppress(FileNotFoundError), open(path, "rb", opener=_open_log) as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                        raise ValueError("播放记录文件必须为当前用户拥有的普通文件")
                    version = _log_version(info)
                    cached = conn.execute(
                        "SELECT valid, skipped FROM listening_log WHERE name=? AND version=?",
                        (path.name, version),
                    ).fetchone()
                    if cached is not None:
                        result["unchanged"] += cached["valid"]
                        result["skipped"] += cached["skipped"]
                        continue
                    valid = skipped = 0
                    for line in stream:
                        if not line.endswith(b"\n"):
                            break
                        if not line.strip():
                            continue
                        try:
                            event = _event(line, username)
                        except (ValueError, RecursionError):
                            event = None
                        if event is None:
                            skipped += 1
                            result["skipped"] += 1
                            continue
                        valid += 1
                        # Navidrome scrobble retries share a track and source timestamp.
                        identity = event[:3] if event[1] == "scrobble" else event
                        digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                        cursor = conn.execute(
                            "INSERT INTO listening_event VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                            "ON CONFLICT(digest) DO NOTHING",
                            (digest, *event),
                        )
                        result["imported" if cursor.rowcount else "unchanged"] += 1
                    if version == _log_version(os.fstat(stream.fileno())):
                        conn.execute("INSERT OR REPLACE INTO listening_log VALUES (?, ?, ?, ?)",
                                     (path.name, version, valid, skipped))
    except OSError:
        raise ValueError("无法读取本地播放记录") from None
    return result


def _has_account(conn, server_key):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'listening_account'"
    ).fetchone():
        return False
    return conn.execute(
        "SELECT 1 FROM listening_account WHERE server_key = ?", (server_key,)
    ).fetchone() is not None


def _iso(milliseconds):
    return (_EPOCH + timedelta(milliseconds=milliseconds)).isoformat()


def signals(conn, server_key):
    """Return per-track signals for the bound account; missing records carry no verdict."""
    if not _has_account(conn, server_key):
        return {}
    aliases = {}
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='nav_id_history' AND type='table'").fetchone():
        aliases = dict(conn.execute("""
            SELECT old.nav_id, current.nav_id
            FROM nav_id_history AS old JOIN nav_track AS current USING(nav_key, server_key)
            WHERE old.server_key=? AND old.recycled=0
        """, (server_key,)))
    result = {}
    position_times = {}
    for source, seen, plays, stops, position, position_time in conn.execute("""
            SELECT e.nav_id,
                   MAX(timestamp_ms) FILTER (WHERE kind != 'playback_report' OR state IN ('playing','stopped')),
                   SUM(kind = 'scrobble'),
                   SUM(kind = 'playback_report' AND state = 'stopped' AND position_ms > 0
                       AND position_ms < MIN(duration_ms / 2, 240000)),
                   (SELECT p.position_ms FROM listening_event AS p
                    WHERE p.nav_id = e.nav_id AND p.position_ms IS NOT NULL
                    ORDER BY p.timestamp_ms / 1000 DESC, (p.kind = 'playback_report') DESC,
                             p.timestamp_ms DESC, p.rowid DESC LIMIT 1),
                   MAX(timestamp_ms) FILTER (WHERE position_ms IS NOT NULL)
            FROM listening_event AS e GROUP BY e.nav_id
    """):
        nav_id = aliases.get(source, source)
        entry = result.setdefault(nav_id, {
            "last_seen": None, "plays": 0, "early_stops": 0,
            "last_position_ms": None, "early_stop_times": [],
        })
        if seen is not None and (entry["last_seen"] is None or _iso(seen) > entry["last_seen"]):
            entry["last_seen"] = _iso(seen)
        entry["plays"] += plays
        entry["early_stops"] += stops or 0
        if position is not None and position_time > position_times.get(nav_id, -1):
            entry["last_position_ms"] = position
            position_times[nav_id] = position_time

    for source, stopped in conn.execute("""
        SELECT nav_id, timestamp_ms FROM listening_event
        WHERE kind = 'playback_report' AND state = 'stopped' AND position_ms > 0
          AND position_ms < MIN(duration_ms / 2, 240000)
        ORDER BY timestamp_ms DESC
    """):
        times = result[aliases.get(source, source)]["early_stop_times"]
        if len(times) < 3:
            times.append(_iso(stopped))
    return result


def history(conn, server_key, *, limit=50):
    if not _has_account(conn, server_key):
        return []
    return [
        {
            "nav_id": nav_id, "kind": kind, "timestamp": _iso(timestamp),
            "duration_ms": duration, "position_ms": position, "state": state, "player_id": player,
        }
        for nav_id, kind, timestamp, duration, position, state, player in conn.execute(
            "SELECT nav_id, kind, timestamp_ms, duration_ms, position_ms, state, player_id "
            "FROM listening_event ORDER BY timestamp_ms DESC, rowid DESC LIMIT ?",
            (limit,),
        )
    ]


def stats(conn, server_key):
    with db.transaction(conn, write=False):
        by_track = signals(conn, server_key)
        event_count = conn.execute("SELECT COUNT(*) FROM listening_event").fetchone()[0] if by_track else 0
        return {
            "events": event_count,
            "tracks": len(by_track),
            "plays": sum(track["plays"] for track in by_track.values()),
            "early_stops": sum(track["early_stops"] for track in by_track.values()),
        }


def _history_command(args, conn):
    if not 1 <= args.limit <= 1000:
        raise ValueError("历史条数必须在 1 到 1000 之间")
    return history(conn, navidrome.Client.from_home(args.home).server_key, limit=args.limit)


def _render_history(rows):
    if not rows:
        return "暂无播放记录"
    labels = {"now_playing": "正在播放", "scrobble": "已计次", "playback_report": "进度上报"}
    states = {"starting": "开始", "playing": "播放", "paused": "暂停", "stopped": "停止", "expired": "超时"}
    lines = []
    for row in rows:
        status = states.get(row["state"], labels[row["kind"]])
        position = "" if row["position_ms"] is None else f"  {row['position_ms']} 毫秒"
        lines.append(f"{row['timestamp']}  {row['nav_id']}  {status}{position}")
    return "\n".join(lines)


def _import_command(args, conn):
    client = navidrome.Client.from_home(args.home)
    return ingest(conn, args.home, client.server_key, client.username)


def _telemetry_account(args):
    account = configured_account(args.home)
    if account is None:
        raise ValueError("请先配置 Navidrome 账号")
    return account.server_key


def _render_sessions(rows):
    return "\n".join(
        f"{row['ended_at']}  {row['track_key']}  收听 {row['listened_ms']} 毫秒"
        for row in rows
    ) or "暂无播放会话"


def register(subparsers) -> None:
    group = subparsers.add_parser("listening", help="导入和查看 Navidrome 播放记录")
    commands = group.add_subparsers(required=True)
    commands.add_parser("import", help="导入本地插件日志").set_defaults(
        handler=_import_command,
        renderer=lambda result: (
            f"导入 {result['imported']} 条，已有 {result['unchanged']} 条，跳过 {result['skipped']} 条"
        ),
    )
    recent = commands.add_parser("history", help="查看最近导入的播放记录")
    recent.add_argument("--limit", type=int, default=50, help="显示最近多少条记录")
    recent.set_defaults(handler=_history_command, renderer=_render_history)
    commands.add_parser("stats", help="汇总播放记录").set_defaults(
        handler=lambda args, conn: stats(conn, navidrome.Client.from_home(args.home).server_key),
        renderer=lambda result: (
            f"{result['events']} 条记录，{result['tracks']} 首曲目，"
            f"{result['plays']} 次播放，{result['early_stops']} 次早停"
        ),
    )
    sessions = commands.add_parser("sessions", help="查看最近的播放器会话")
    sessions.add_argument("--limit", type=int, default=50, help="显示最近多少条会话")
    sessions.set_defaults(
        handler=lambda args, conn: telemetry.recent_sessions(conn, _telemetry_account(args), limit=args.limit),
        renderer=_render_sessions,
    )
    commands.add_parser("profile", help="汇总播放器会话与收听习惯").set_defaults(
        handler=lambda args, conn: telemetry.profile(conn, _telemetry_account(args)),
        renderer=lambda row: (
            f"{row['sessions']} 条会话，{row['tracks']} 首曲目，{row['plays']} 次播放"
            f"（离线 {row['offline_plays']} 次），{row['quick_skips']} 次快速切歌"
        ),
    )
