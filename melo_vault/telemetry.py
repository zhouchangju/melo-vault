"""Store account-scoped player sessions and summarize listening behavior."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from . import catalog, db
from .mix_spec import canonical_scene, require_text

END_REASONS = frozenset({
    "completed", "skip_next", "skip_prev", "select_other", "pause_exit", "error",
})
SOURCES = frozenset({
    "catalog", "mix", "search", "saved", "favorites", "recent", "queue", "offline", "collection",
})
TIME_BUCKETS = ("morning", "afternoon", "evening", "late_night")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS telemetry_session (
    event_id TEXT NOT NULL,
    server_key TEXT NOT NULL,
    track_key TEXT NOT NULL,
    nav_id TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    listened_ms INTEGER NOT NULL CHECK (listened_ms >= 0),
    duration_ms INTEGER CHECK (duration_ms IS NULL OR duration_ms >= 0),
    end_reason TEXT NOT NULL CHECK (end_reason IN (
        'completed', 'skip_next', 'skip_prev', 'select_other', 'pause_exit', 'error'
    )),
    source TEXT NOT NULL CHECK (source IN (
        'catalog', 'mix', 'search', 'saved', 'favorites', 'recent', 'queue', 'offline', 'collection'
    )),
    scene TEXT NOT NULL DEFAULT '',
    device TEXT NOT NULL DEFAULT '',
    offline INTEGER NOT NULL DEFAULT 0 CHECK (offline IN (0, 1)),
    repeat_count INTEGER NOT NULL DEFAULT 0 CHECK (repeat_count >= 0),
    seek_back_count INTEGER NOT NULL DEFAULT 0 CHECK (seek_back_count >= 0),
    lyrics_opened INTEGER NOT NULL DEFAULT 0 CHECK (lyrics_opened IN (0, 1)),
    local_hour INTEGER CHECK (local_hour IS NULL OR local_hour BETWEEN 0 AND 23),
    local_weekday INTEGER CHECK (local_weekday IS NULL OR local_weekday BETWEEN 0 AND 6),
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (server_key, event_id)
)
"""
_FIELDS = (
    "event_id", "track_key", "started_at", "ended_at", "listened_ms", "duration_ms", "end_reason",
    "source", "scene", "device", "offline", "repeat_count", "seek_back_count", "lyrics_opened",
    "local_hour", "local_weekday",
)
_COLUMNS = ", ".join(_FIELDS)
_EVENT_FIELDS = frozenset(_FIELDS) | {"nav_id"}


def time_bucket(hour: int | None) -> str | None:
    if type(hour) is not int or not 0 <= hour <= 23:
        return None
    if 6 <= hour < 12:
        return "morning"
    if 12 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 23:
        return "evening"
    return "late_night"


def _timestamp(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            pass
    raise ValueError("播放时间需要带时区的 ISO 8601 时间")


def _integer(value, label, *, maximum=2**63 - 1, optional=False):
    if optional and value is None:
        return None
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"{label}需要有效整数")
    return value


def _boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f"{label}需要布尔值")
    return value


def _event(payload):
    if not isinstance(payload, dict) or payload.keys() - _EVENT_FIELDS:
        raise ValueError("播放会话含无效字段")
    event_id = require_text(payload.get("event_id"), "会话标识", maximum=128)
    track_key = require_text(payload.get("track_key"), "曲目标识")
    prefix, _, suffix = track_key.partition(":")
    if prefix not in ("qq", "nav") or not suffix:
        raise ValueError("曲目标识需要 qq: 或 nav: 前缀")
    nav_id = payload.get("nav_id")
    if nav_id is not None:
        nav_id = require_text(nav_id, "Navidrome 曲目标识", maximum=512)
    started_at = _timestamp(payload.get("started_at"))
    ended_at = _timestamp(payload.get("ended_at"))
    if ended_at < started_at:
        raise ValueError("会话结束时间不能早于开始时间")
    end_reason = payload.get("end_reason")
    if not isinstance(end_reason, str) or end_reason not in END_REASONS:
        raise ValueError("会话结束原因无效")
    source = payload.get("source")
    if not isinstance(source, str) or source not in SOURCES:
        raise ValueError("播放来源无效")
    return {
        "event_id": event_id,
        "track_key": track_key,
        "nav_id": nav_id,
        "started_at": started_at,
        "ended_at": ended_at,
        "listened_ms": _integer(payload.get("listened_ms"), "收听时长"),
        "duration_ms": _integer(payload.get("duration_ms"), "曲目时长", optional=True),
        "end_reason": end_reason,
        "source": source,
        "scene": canonical_scene(payload.get("scene", "")),
        "device": require_text(payload.get("device", ""), "设备名称", maximum=80, empty=True),
        "offline": _boolean(payload.get("offline", False), "离线状态"),
        "repeat_count": _integer(payload.get("repeat_count", 0), "重播次数"),
        "seek_back_count": _integer(payload.get("seek_back_count", 0), "回退次数"),
        "lyrics_opened": _boolean(payload.get("lyrics_opened", False), "歌词打开状态"),
        "local_hour": _integer(payload.get("local_hour"), "本地小时", maximum=23, optional=True),
        "local_weekday": _integer(payload.get("local_weekday"), "本地星期", maximum=6, optional=True),
    }


def _has_table(conn, name="telemetry_session"):
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _matches_nav_id(conn, server_key, track, nav_id):
    if nav_id is None:
        return True
    if not track.get("nav_key"):
        return False
    if _has_table(conn, "nav_id_history"):
        historical = conn.execute(
            "SELECT nav_key, recycled FROM nav_id_history WHERE server_key = ? AND nav_id = ?",
            (server_key, nav_id),
        ).fetchone()
        if historical is not None:
            return not historical["recycled"] and historical["nav_key"] == track["nav_key"]
    return nav_id == track.get("nav_id")


def _create_table(conn):
    legacy = any(
        row["name"] == "event_id" and row["pk"] == 1
        for row in conn.execute("PRAGMA table_info(telemetry_session)")
    )
    if legacy:
        conn.execute("ALTER TABLE telemetry_session RENAME TO telemetry_session_legacy")
    conn.execute(_SCHEMA)
    if legacy:
        columns = f"{_COLUMNS}, server_key, nav_id, recorded_at"
        conn.execute(f"INSERT INTO telemetry_session ({columns}) SELECT {columns} FROM telemetry_session_legacy")
        conn.execute("DROP TABLE telemetry_session_legacy")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS telemetry_session_server_track
        ON telemetry_session (server_key, track_key, ended_at)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS telemetry_session_server_time ON telemetry_session (server_key, ended_at)
    """)


def record_batch(conn, server_key: str, events: Sequence[dict], *, resolve_track=None) -> dict:
    """Ingest at most 50 sessions. A supplied resolver returns an account-scoped catalog row or None."""
    server_key = require_text(server_key, "账号标识", maximum=128)
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes, bytearray)) or len(events) > 50:
        raise ValueError("每批需要 0 至 50 条播放会话")
    counts = {"recorded": 0, "duplicate": 0, "skipped": 0}
    if not events:
        return counts
    with db.transaction(conn):
        batch = [_event(payload) for payload in events]
        if resolve_track is None:
            resolve_track = catalog.recording_aliases(conn, catalog.account_recordings(conn, server_key)).get
        _create_table(conn)
        recorded_at = datetime.now(UTC).isoformat()
        for event in batch:
            track = resolve_track(event["track_key"])
            if (
                track is None
                or track.get("server_key") != (server_key if track.get("nav_key") else None)
                or not _matches_nav_id(conn, server_key, track, event["nav_id"])
            ):
                counts["skipped"] += 1
                continue
            event["track_key"] = track.get("nav_key") or track["key"]
            row = conn.execute(f"""
                INSERT INTO telemetry_session ({_COLUMNS}, server_key, nav_id, recorded_at)
                VALUES ({", ".join("?" for _ in _FIELDS)}, ?, ?, ?)
                ON CONFLICT(server_key, event_id) DO NOTHING
            """, (
                *(event[name] for name in _FIELDS), server_key,
                event["nav_id"] or track.get("nav_id"), recorded_at,
            ))
            counts["recorded" if row.rowcount else "duplicate"] += 1
    return counts


def _sessions(conn, server_key, *, limit=None):
    if not _has_table(conn):
        return
    query = f"SELECT {_COLUMNS} FROM telemetry_session WHERE server_key = ? ORDER BY ended_at DESC, event_id"
    params = (server_key,)
    if limit is not None:
        query += " LIMIT ?"
        params += (limit,)
    yield from conn.execute(query, params)


def _track_keys(conn, server_key):
    return {
        alias: track["key"]
        for alias, track in catalog.recording_aliases(conn, catalog.account_recordings(conn, server_key)).items()
    }


def recent_sessions(conn, server_key: str, *, limit: int = 50) -> list[dict]:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("会话条数必须在 1 到 1000 之间")
    with db.transaction(conn, write=False):
        rows = [dict(row) for row in _sessions(conn, server_key, limit=limit)]
        if rows:
            aliases = _track_keys(conn, server_key)
            for row in rows:
                row["track_key"] = aliases.get(row["track_key"], row["track_key"])
                row["offline"] = bool(row["offline"])
                row["lyrics_opened"] = bool(row["lyrics_opened"])
    return rows


@dataclass
class _Summary:
    sessions: int = 0
    online_plays: int = 0
    offline_plays: int = 0
    total_listened_ms: int = 0
    completion_total: float = 0.0
    completion_samples: int = 0
    quick_skips: int = 0
    quick_skip_times: list[str] = field(default_factory=list)
    replays: int = 0
    seek_backs: int = 0
    lyrics_views: int = 0
    time_buckets: Counter = field(default_factory=Counter)
    scene_plays: Counter = field(default_factory=Counter)
    last_played: str | None = None

    @property
    def plays(self):
        return self.online_plays + self.offline_plays

    @property
    def completion_rate(self):
        return round(self.completion_total / self.completion_samples, 3) if self.completion_samples else None

    def count(self, row):
        listened = row["listened_ms"]
        duration = row["duration_ms"]
        reason = row["end_reason"]
        self.sessions += 1
        self.total_listened_ms += listened
        self.replays += row["repeat_count"]
        self.seek_backs += row["seek_back_count"]
        self.lyrics_views += row["lyrics_opened"]
        if listened and self.last_played is None:
            self.last_played = row["ended_at"]
        if duration:
            self.completion_total += min(1.0, listened / duration)
            self.completion_samples += 1
        if reason == "completed" or listened >= (min(duration * 0.5, 240_000) if duration else 30_000):
            self.offline_plays += row["offline"]
            self.online_plays += 1 - row["offline"]
            if bucket := time_bucket(row["local_hour"]):
                self.time_buckets[bucket] += 1
            if row["scene"]:
                self.scene_plays[row["scene"]] += 1
        quick_skip_threshold = min(duration * 0.25, 30_000) if duration else 30_000
        if reason in ("skip_next", "select_other") and listened < quick_skip_threshold:
            self.quick_skips += 1
            if len(self.quick_skip_times) < 3:
                self.quick_skip_times.append(row["ended_at"])

    def signals(self):
        return {
            "online_plays": self.online_plays, "offline_plays": self.offline_plays,
            "session_plays": self.plays, "sessions": self.sessions,
            "total_listened_ms": self.total_listened_ms, "completion_rate": self.completion_rate,
            "quick_skips": self.quick_skips, "quick_skip_times": self.quick_skip_times,
            "replays": self.replays, "seek_backs": self.seek_backs, "lyrics_views": self.lyrics_views,
            "time_buckets": dict(self.time_buckets), "scene_plays": dict(self.scene_plays),
            "last_played": self.last_played,
        }


def signals(conn, server_key: str) -> dict[str, dict]:
    with db.transaction(conn, write=False):
        if not _has_table(conn):
            return {}
        aliases = _track_keys(conn, server_key)
        summaries = {}
        for row in _sessions(conn, server_key):
            key = aliases.get(row["track_key"], row["track_key"])
            if key not in summaries:
                summaries[key] = _Summary()
            summaries[key].count(row)
    return {key: summary.signals() for key, summary in summaries.items()}


def profile(conn, server_key: str) -> dict:
    summary = _Summary()
    keys = set()
    with db.transaction(conn, write=False):
        rows = _sessions(conn, server_key)
        aliases = None
        for row in rows:
            if aliases is None:
                aliases = _track_keys(conn, server_key)
            keys.add(aliases.get(row["track_key"], row["track_key"]))
            summary.count(row)
    return {
        "sessions": summary.sessions, "plays": summary.plays, "offline_plays": summary.offline_plays,
        "total_listened_ms": summary.total_listened_ms, "avg_completion_rate": summary.completion_rate,
        "quick_skips": summary.quick_skips, "replays": summary.replays, "seek_backs": summary.seek_backs,
        "lyrics_views": summary.lyrics_views, "time_buckets": dict(summary.time_buckets),
        "top_scenes": [
            {"scene": scene, "plays": count}
            for scene, count in sorted(summary.scene_plays.items(), key=lambda item: (-item[1], item[0]))
        ],
        "tracks": len(keys),
    }
