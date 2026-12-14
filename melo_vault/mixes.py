"""Select and explain mixes from the live catalog and local preferences."""

import hashlib
import json
import os
import re
import stat
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import audio_features, catalog, collections, listening, organize, telemetry
from .db import transaction
from .mix_rules import INSTRUMENTAL, Cue, feature_cue, scene_hint
from .mix_spec import (
    ENERGY_LABELS,
    NO_RECORDING_YEARS,
    MixSpec,
    PlaylistIndex,
    canonical_scene,
    normalize,
    parse,
    require_text,
)

_ACTION_SLOT = {
    "like": "preference", "dislike": "preference",
    "fit": "fit", "avoid": "fit", "snooze": "snooze", "skip": "skip",
}
_TEMPORARY_DAYS = {"snooze": 14, "skip": 2}


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _timestamp(value):
    if value is None:
        return None
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _keys(track):
    return tuple(dict.fromkeys(key for key in (track["key"], track["nav_key"]) if key))


def _resolve_track(conn, key, *, server_key=None):
    key = require_text(key, "曲目标识")
    tracks = catalog.tracks(conn, server_key=server_key)
    for track in tracks:
        if key in _keys(track):
            return track
    for track in tracks:
        if key == track["qq_mid"]:
            return track
    raise ValueError("找不到曲目")


_PLAYLIST_FIELDS = ("include_history", "include_current", "exclude_history", "exclude_current", "prefer_history")


def _resolve_playlists(conn, spec):
    index = PlaylistIndex(catalog.lists(conn, history=True)) if any(
        getattr(spec, field) for field in _PLAYLIST_FIELDS
    ) else None
    return {
        field: {index.resolve(reference, field.rsplit("_", 1)[1])[1] for reference in getattr(spec, field)}
        for field in _PLAYLIST_FIELDS
    }


def _create_saved(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mix_saved (
            name TEXT PRIMARY KEY, spec_json TEXT NOT NULL
        )
    """)


def save(conn, name, spec) -> dict:
    """Store validated rules. Resolve playlist names to stable IDs before saving."""
    name = require_text(name, "选歌方案名称")
    validated = MixSpec.validate(spec)
    stored = validated.json()
    with transaction(conn):
        for field, resolved in _resolve_playlists(conn, validated).items():
            stored[field] = ["id:" + playlist_id for playlist_id in sorted(resolved)]
        _create_saved(conn)
        conn.execute("""
            INSERT INTO mix_saved (name, spec_json) VALUES (?, ?)
            ON CONFLICT (name) DO UPDATE SET spec_json = excluded.spec_json
        """, (name, json.dumps(stored, ensure_ascii=False, allow_nan=False)))
    return {"name": name, "spec": stored}


def load(conn, name) -> dict:
    """Fetch a saved rule without computing a result or writing to the catalog."""
    name = require_text(name, "选歌方案名称")
    if _table_exists(conn, "mix_saved"):
        row = conn.execute("SELECT spec_json FROM mix_saved WHERE name = ?", (name,)).fetchone()
        if row:
            return MixSpec.validate(json.loads(row["spec_json"])).json()
    raise ValueError("没有找到已保存的选歌方案")


def names(conn) -> list[str]:
    """List saved rules by name."""
    if not _table_exists(conn, "mix_saved"):
        return []
    return [row["name"] for row in conn.execute("SELECT name FROM mix_saved ORDER BY name")]


def _feedback_scope(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(mix_feedback)")}
    if columns:
        return "server_key" if "server_key" in columns else "''"
    return None


def _ensure_feedback_table(conn):
    scope = _feedback_scope(conn)
    if scope == "server_key":
        return
    if scope is not None:
        conn.execute("ALTER TABLE mix_feedback RENAME TO mix_feedback_legacy")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS mix_feedback (
            server_key TEXT NOT NULL DEFAULT '',
            track_key TEXT NOT NULL, scene TEXT NOT NULL, slot TEXT NOT NULL,
            action TEXT NOT NULL, note TEXT NOT NULL, recorded_at TEXT NOT NULL,
            expires_at TEXT,
            PRIMARY KEY (server_key, track_key, scene, slot)
        )
    """)
    if scope is not None:
        conn.execute("""
            INSERT INTO mix_feedback (server_key, track_key, scene, slot, action, note, recorded_at, expires_at)
            SELECT COALESCE((SELECT server_key FROM nav_track WHERE nav_key = mix_feedback_legacy.track_key), ''),
                   track_key, scene, slot, action, note, recorded_at, expires_at
            FROM mix_feedback_legacy
        """)
        conn.execute("DROP TABLE mix_feedback_legacy")


def _annotation_scope(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(mix_annotation)")}
    if columns:
        return "server_key" if "server_key" in columns else "''"
    return None


def _ensure_annotation_table(conn):
    scope = _annotation_scope(conn)
    if scope is None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mix_annotation (
                annotation_id INTEGER PRIMARY KEY,
                server_key TEXT NOT NULL DEFAULT '',
                track_key TEXT NOT NULL, scene TEXT NOT NULL, tag TEXT NOT NULL,
                note TEXT NOT NULL, recorded_at TEXT NOT NULL
            )
        """)
    elif scope != "server_key":
        conn.execute("ALTER TABLE mix_annotation ADD COLUMN server_key TEXT NOT NULL DEFAULT ''")
        conn.execute("""
            UPDATE mix_annotation
            SET server_key = COALESCE((SELECT server_key FROM nav_track WHERE nav_key = mix_annotation.track_key), '')
            WHERE server_key = ''
        """)


def feedback(
    conn, key, action, *, scene="", note="", days=None, enabled=None, track=None, server_key="",
) -> dict:
    """Record feedback for one recording and scene, or explicitly set or remove an action."""
    if not isinstance(action, str) or action not in (*_ACTION_SLOT, "reset"):
        raise ValueError("反馈动作需要 like、dislike、snooze、skip、fit、avoid 或 reset")
    if enabled is not None and type(enabled) is not bool:
        raise ValueError("enabled 需要布尔值")
    scene = canonical_scene(scene)
    note = require_text(note, "备注", maximum=1000, empty=True)
    if days is not None and (type(days) is not int or not 1 <= days <= 36500):
        raise ValueError("反馈天数需要 1 至 36500 的整数")
    if action == "reset" and (days is not None or note or enabled is not None):
        raise ValueError("重置反馈只接受曲目标识和场景")
    if days is None:
        days = _TEMPORARY_DAYS.get(action)
    with transaction(conn):
        scoped_track = track is not None
        if track is None:
            track = _resolve_track(conn, key, server_key=server_key or None)
        scope = server_key or ""
        now = datetime.now(UTC)
        expires = (now + timedelta(days=days)).isoformat() if days is not None else None
        aliases = _keys(track)
        placeholders = ", ".join("?" for _ in aliases)
        _ensure_feedback_table(conn)
        scoped, scope_params = _scope_clause("server_key", scope)
        condition = f"{scoped} AND track_key IN ({placeholders}) AND scene = ?"
        target = track["nav_key"] if scoped_track and track["nav_key"] else track["key"]
        if action == "reset":
            changed = conn.execute(f"DELETE FROM mix_feedback WHERE {condition}", (*scope_params, *aliases, scene)).rowcount
        else:
            slot = _ACTION_SLOT[action]
            condition += " AND slot = ?"
            params = (*scope_params, *aliases, scene, slot)
            if enabled is not None:
                rows = conn.execute(f"SELECT * FROM mix_feedback WHERE {condition}", params)
                current = _active_feedback(rows, {scene}, now).get((scene, slot))
                selected = current is not None and current["action"] == action
                if selected == enabled:
                    return {"ok": True, "removed": False}
            changed = conn.execute(f"DELETE FROM mix_feedback WHERE {condition}", params).rowcount
            if enabled is not False:
                conn.execute("""
                    INSERT INTO mix_feedback (server_key, track_key, scene, slot, action, note, recorded_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (scope, target, scene, slot, action, note, now.isoformat(), expires))
                changed = True
        if changed:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mix_feedback_history (
                    event_id INTEGER PRIMARY KEY,
                    server_key TEXT NOT NULL DEFAULT '',
                    track_key TEXT NOT NULL,
                    scene TEXT NOT NULL,
                    action TEXT NOT NULL,
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                    note TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    expires_at TEXT
                )
            """)
            if _history_scope(conn) != "server_key":
                conn.execute("ALTER TABLE mix_feedback_history ADD COLUMN server_key TEXT NOT NULL DEFAULT ''")
            active = enabled is not False and action != "reset"
            conn.execute("""
                INSERT INTO mix_feedback_history (
                    server_key, track_key, scene, action, enabled, note, recorded_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (scope, target, scene, action, active, note, now.isoformat(), expires if active else None))
    if enabled is False:
        return {"ok": True, "removed": True}
    if enabled is True:
        return {"ok": True, "removed": False}
    return {
        "ok": True, "key": track["key"], "action": action,
        "scene": scene, "expires_at": expires,
    }


def _history_scope(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(mix_feedback_history)")}
    if columns:
        return "server_key" if "server_key" in columns else "''"
    return None


def feedback_history(conn, key=None, *, server_key=None, limit=100) -> list[dict]:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("反馈历史条数必须在 1 到 1000 之间")
    with transaction(conn, write=False):
        scope = _history_scope(conn)
        if scope is None:
            return []
        query = f"""
            SELECT event_id, track_key, scene, action, enabled, note, recorded_at, expires_at
            FROM mix_feedback_history WHERE {scope} = ?
        """
        params = (server_key or "",)
        if key is not None:
            key = require_text(key, "曲目标识")
            aliases = catalog.recording_aliases(conn, catalog.tracks(conn, server_key=server_key or None))
            track = aliases.get(key)
            if track is None:
                track = next((row for row in aliases.values() if row["qq_mid"] == key), None)
            matching = tuple(alias for alias, row in aliases.items() if row is track) if track else (key,)
            query += f" AND track_key IN ({', '.join('?' for _ in matching)})"
            params += matching
        rows = conn.execute(query + " ORDER BY event_id DESC LIMIT ?", (*params, limit))
        return [dict(row) | {"enabled": bool(row["enabled"])} for row in rows]


def feedback_history_counts(conn, *, server_key=None) -> dict[str, int]:
    with transaction(conn, write=False):
        scope = _history_scope(conn)
        if scope is None:
            return {}
        return dict(conn.execute(
            f"SELECT track_key, COUNT(*) FROM mix_feedback_history WHERE {scope} = ? GROUP BY track_key",
            (server_key or "",),
        ))


def annotate(conn, key, *, tags=None, scene="", note="", server_key="") -> dict:
    """Remember user-supplied tags and notes with their recording and scene provenance."""
    scene = canonical_scene(scene)
    note = require_text(note, "备注", maximum=1000, empty=True)
    tags = MixSpec.validate({"tags": [] if tags is None else tags}).tags
    if not tags and not note:
        raise ValueError("标注需要至少一个标签或一条备注")
    recorded_at = datetime.now(UTC).isoformat()
    with transaction(conn):
        scope = server_key or ""
        track = _resolve_track(conn, key, server_key=scope or None)
        _ensure_annotation_table(conn)
        annotation_ids = []
        for tag in tags or ("",):
            entry = conn.execute("""
                INSERT INTO mix_annotation (server_key, track_key, scene, tag, note, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (scope, track["key"], scene, tag, note, recorded_at))
            annotation_ids.append(entry.lastrowid)
    return {
        "ok": True, "key": track["key"], "scene": scene, "tags": list(tags), "note": note,
        "annotation_ids": annotation_ids,
    }


def _scope_clause(column, server_key, *, include_local=False):
    if server_key is None:
        return None, ()
    if server_key == "":
        return f"{column} = ?", ("",)
    if include_local:
        return f"({column} = ? OR {column} = '')", (server_key,)
    return f"({column} = ? OR ({column} = '' AND track_key LIKE 'nav:%'))", (server_key,)


def _feedback_rows(conn, *, aliases=None, server_key=None, include_local=False):
    rows = defaultdict(list)
    scope = _feedback_scope(conn)
    if scope is not None:
        query = "SELECT * FROM mix_feedback"
        clauses = []
        params = []
        scoped, scope_params = _scope_clause(scope, server_key, include_local=include_local)
        if scoped is not None:
            clauses.append(scoped)
            params.extend(scope_params)
        if aliases is not None:
            placeholders = ", ".join("?" for _ in aliases)
            clauses.append(f"track_key IN ({placeholders})")
            params.extend(aliases)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        for row in conn.execute(query, tuple(params)):
            rows[row["track_key"]].append(dict(row))
    return rows


def _active_feedback(rows, scopes, now):
    latest = {}
    for row in rows:
        if row["scene"] not in scopes:
            continue
        recorded = _timestamp(row["recorded_at"])
        if recorded is None or recorded > now:
            continue
        slot = (row["scene"], row["slot"])
        if slot not in latest or recorded > latest[slot][0]:
            latest[slot] = (recorded, row)
    return {
        slot: row for slot, (_, row) in latest.items()
        if not row["expires_at"] or (expiry := _timestamp(row["expires_at"])) is not None and expiry > now
    }


def preferences(conn, tracks, *, scene="", server_key=None):
    """Return explicit action names for the supplied, account-scoped track mapping."""
    scene = canonical_scene(scene)
    aliases = {alias for track in tracks.values() for alias in _keys(track)}
    if not aliases:
        return {}
    rows = _feedback_rows(conn, aliases=aliases, server_key=server_key)
    now = datetime.now(UTC)
    states = {}
    for key, track in tracks.items():
        active = _active_feedback((row for alias in _keys(track) for row in rows[alias]), {"", scene}, now)
        states[key] = {
            "global": sorted(row["action"] for row in active.values() if not row["scene"]),
            "scene": sorted(row["action"] for row in active.values() if scene and row["scene"] == scene),
        }
    return states


def _annotation_rows(conn, now, *, server_key=None, include_local=False):
    rows = defaultdict(list)
    scope = _annotation_scope(conn)
    if scope is None:
        return rows
    enabled = {}
    if _table_exists(conn, "mix_annotation_status"):
        for row in conn.execute("""
            SELECT annotation_id, enabled FROM mix_annotation_status
            WHERE recorded_at <= ? ORDER BY recorded_at, event_id
        """, (now.isoformat(),)):
            enabled[row["annotation_id"]] = bool(row["enabled"])
    query = "SELECT * FROM mix_annotation WHERE recorded_at <= ?"
    params = [now.isoformat()]
    scoped, scope_params = _scope_clause(scope, server_key, include_local=include_local)
    if scoped is not None:
        query += f" AND {scoped}"
        params.extend(scope_params)
    for row in conn.execute(query + " ORDER BY annotation_id", tuple(params)):
        entry = dict(row) | {"enabled": enabled.get(row["annotation_id"], True), "source": "manual"}
        rows[entry["track_key"]].append(entry)
    return rows


def annotations(conn, key, *, scene=None, server_key="") -> list[dict]:
    """List active and disabled annotations for this track and its aliases."""
    scene = canonical_scene(scene) if scene is not None else None
    scope = server_key or ""
    with transaction(conn, write=False):
        track = _resolve_track(conn, key, server_key=scope or None)
        rows = _annotation_rows(conn, datetime.now(UTC), server_key=scope)
    entries = [
        entry for alias in _keys(track) for entry in rows[alias]
        if scene is None or scene == entry["scene"]
    ]
    return sorted(entries, key=lambda entry: entry["annotation_id"])


def set_annotation_enabled(conn, key, annotation_id, *, enabled, server_key="") -> dict:
    """Enable or disable one annotation without discarding its provenance."""
    if type(annotation_id) is not int or not 1 <= annotation_id <= 2**63 - 1 or type(enabled) is not bool:
        raise ValueError("需要有效的标注编号和启用状态")
    scope = server_key or ""
    with transaction(conn):
        track = _resolve_track(conn, key, server_key=scope or None)
        now = datetime.now(UTC)
        rows = _annotation_rows(conn, now, server_key=scope)
        entry = next((
            entry for alias in _keys(track) for entry in rows[alias]
            if entry["annotation_id"] == annotation_id
        ), None)
        if entry is None:
            raise ValueError("找不到此曲目的标注")
        if entry["enabled"] != enabled:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mix_annotation_status (
                    event_id INTEGER PRIMARY KEY,
                    annotation_id INTEGER NOT NULL REFERENCES mix_annotation(annotation_id),
                    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                    recorded_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                INSERT INTO mix_annotation_status (annotation_id, enabled, recorded_at)
                VALUES (?, ?, ?)
            """, (annotation_id, enabled, now.isoformat()))
    return {"ok": True, "key": track["key"], "annotation_id": annotation_id, "enabled": enabled}


def _signals(conn, tracks):
    return {
        server: listening.signals(conn, server)
        for server in sorted({track["server_key"] for track in tracks if track["server_key"]})
    }


def _evidence_server(conn, track_servers, server_key):
    if server_key is not None:
        return server_key
    if len(track_servers) == 1:
        return next(iter(track_servers))
    if _table_exists(conn, "telemetry_session"):
        rows = conn.execute("SELECT DISTINCT server_key FROM telemetry_session LIMIT 2").fetchall()
        if len(rows) == 1:
            return rows[0]["server_key"]
    return ""


@dataclass
class Evidence:
    track: dict
    memberships: dict[str, set[str]]
    historical_names: set[str]
    artists: set[str]
    genres: set[str]
    tags: set[str]
    features: set[tuple[str, str]]
    annotations: list[dict]
    feedback: list[dict]
    feature_feedback: list[dict]
    last_played: datetime | None
    plays: int
    early_stops: int
    early_stop_times: tuple[datetime, ...]
    old_since: datetime | None
    playable: bool
    liked: bool
    classification: list[dict]
    audio: dict | None
    telemetry: dict = field(default_factory=dict)
    collections: tuple[str, ...] = ()
    feedback_history_count: int = 0
    quick_skip_times: tuple[datetime, ...] = ()

    @property
    def label_tags(self):
        return {normalize(row["tag"]) for row in self.classification}

    @classmethod
    def collect(cls, track, signals, feedback_rows, annotation_rows, spec, now, suggested, audio,
                *, tel, collection_names, history_counts):
        aliases = _keys(track)
        scopes = {"", spec.scene}
        feature_scopes = set(spec.energy_sequence)
        if spec.prefer_less_vocals:
            feature_scopes.add("less_vocals")
        if spec.prefer_steady:
            feature_scopes.add("steady")
        feedback = _active_feedback(
            (row for key in aliases for row in feedback_rows[key]), scopes | feature_scopes, now,
        )
        active = feedback.values()
        annotations = [
            row for key in aliases for row in annotation_rows[key]
            if row["scene"] in scopes and row["enabled"]
        ]
        artists = {normalize(value) for value in track["artists"]}
        genres = {
            normalize(value) for value in re.split(r"[,;，；/]", track["genre"] or "") if value.strip()
        }
        tags = {normalize(row["tag"]) for row in annotations if row["tag"]}
        memberships = {
            scope: {row["playlist_id"] for row in rows}
            for scope, rows in track["memberships"].items()
        }
        history = track["memberships"]["history"]
        signal = signals.get(track["server_key"], {}).get(track["nav_id"], {})
        listening_seen = _timestamp(signal.get("last_seen"))
        last_played = max(filter(None, (
            _timestamp(track["last_played"]), listening_seen, _timestamp(tel.get("last_played")),
        )), default=None)
        online_plays = max(track["play_count"] or 0, signal.get("plays") or 0, tel.get("online_plays") or 0)
        active_preference = feedback.get(("", "preference"))
        liked = (
            active_preference["action"] == "like" if active_preference
            else bool(track["liked"] or track["starred"])
        )
        metrics = audio_features.cached_metrics(track, audio)
        return cls(
            track, memberships, {row["name"] for row in history if organize.playlist_name(row)},
            artists, genres, tags,
            {("歌手", value) for value in artists}
            | {("流派", value) for value in genres}
            | {("标签", value) for value in tags},
            annotations, [row for row in active if row["scene"] in scopes],
            [row for row in active if row["scene"] in feature_scopes], last_played,
            online_plays + (tel.get("offline_plays") or 0),
            signal.get("early_stops") or 0,
            tuple(_timestamp(t) for t in signal.get("early_stop_times", ())),
            min((_timestamp(row["snapshot_at"]) for row in history), default=None),
            bool(track["nav_id"] and not track["missing"]), liked,
            organize.labels(track, annotations, suggested, metrics, user_collections=collection_names), metrics,
            telemetry=tel, collections=collection_names,
            feedback_history_count=sum(history_counts.get(key, 0) for key in aliases),
            quick_skip_times=tuple(
                stamp for value in tel.get("quick_skip_times", ()) if (stamp := _timestamp(value)) is not None
            ),
        )


def _preference_weight(item):
    return (
        float(item.liked) + max(0, (item.track["rating"] or 0) - 3) * 0.5
        + max(({"fit": 2.0, "like": 1.0}.get(row["action"], 0.0) for row in item.feedback), default=0.0)
    )


def _profile(evidence, scene):
    totals = defaultdict(float)
    counts = Counter()
    for item in evidence:
        if _blocked(item, scene):
            continue
        weight = _preference_weight(item)
        for feature in item.features:
            totals[feature] += weight
            counts[feature] += 1
    return {feature: (total, counts[feature]) for feature, total in totals.items()}


def _blocked(item, scene):
    return any(
        row["action"] in {"dislike", "avoid", "snooze"} and row["scene"] in {"", scene}
        for row in item.feedback
    )


def _matches(item, spec, playlists, now):
    if (spec.playable_only and not item.playable) or (spec.liked_only and not item.liked):
        return False
    if spec.keys and not set(spec.keys).intersection((*_keys(item.track), item.track["qq_mid"])):
        return False
    for scope, observed in item.memberships.items():
        if playlists[f"include_{scope}"] - observed:
            return False
        if playlists[f"exclude_{scope}"] & observed:
            return False
    for field, observed in (
        ("titles", {normalize(item.track["title"])}),
        ("albums", {normalize(item.track["album"] or "")}), ("artists", item.artists),
        ("genres", item.genres), ("tags", item.tags), ("labels", item.label_tags),
    ):
        include = set(map(normalize, getattr(spec, field)))
        exclude = set(map(normalize, getattr(spec, f"exclude_{field}")))
        if (include and not include & observed) or exclude & observed:
            return False
    if spec.instrumental_only and not (item.tags | item.genres) & INSTRUMENTAL:
        return False
    if (spec.exclude_recent_days and item.last_played
            and item.last_played >= now - timedelta(days=spec.exclude_recent_days)):
        return False
    return not _blocked(item, spec.scene)


def _age_days(stamp, now):
    return max(0.0, (now - stamp).total_seconds() / 86400)


def _score(item, spec, playlists, profile, now, current_bucket):
    track = item.track
    score = 0.0
    reasons = []
    scene_evidence = False

    def add(amount, reason):
        nonlocal score
        score += amount
        reasons.append(reason)

    for scope, description in (("current", "当前歌单"), ("history", "历史歌单")):
        matches = playlists[f"include_{scope}"] & item.memberships[scope]
        names = sorted({row["name"] for row in track["memberships"][scope] if row["playlist_id"] in matches})
        if names:
            reasons.append(f"{description}归属 · {'、'.join(names)}")
    preferred = playlists["prefer_history"] & item.memberships["history"]
    if preferred:
        names = sorted({row["name"] for row in track["memberships"]["history"] if row["playlist_id"] in preferred})
        add(4.0, f"参考历史收藏 · {'、'.join(names)}")

    for field, observed, label in (
        ("titles", {normalize(track["title"])}, "歌名（保留版本标记）"),
        ("albums", {normalize(track["album"] or "")}, "专辑"),
        ("artists", item.artists, "歌手"), ("genres", item.genres, "流派"),
        ("tags", item.tags, "手工标签"), ("labels", item.label_tags, "分类"),
    ):
        matches = [value for value in getattr(spec, field) if normalize(value) in observed]
        if matches:
            reasons.append(f"匹配{label} · {'、'.join(matches)}")
    if spec.keys:
        reasons.append("匹配指定曲目版本")
    if spec.year_from is not None or spec.year_to is not None:
        reasons.append(f"匹配发行年份 · Navidrome 曲目标签 {track['year']}")
    if spec.prefer_familiar:
        if item.plays:
            add(min(item.plays, 10) / 5, f"熟悉度线索 · 已记录播放 {item.plays} 次")
        if item.liked:
            add(1.0, "熟悉度线索 · 喜欢")
    if spec.instrumental_only:
        if item.tags & INSTRUMENTAL:
            reasons.append("纯音乐依据 · 手工标签")
        else:
            reasons.append("纯音乐依据 · 曲库流派标签")

    if item.liked:
        source = []
        if any(row["action"] == "like" and not row["scene"] for row in item.feedback):
            source.append("手工喜欢")
        if track["liked"]:
            source.append("最新 QQ 喜欢")
        if track["starred"]:
            source.append("Navidrome 星标")
        weight = {"favorites": 7.0, "discover": 0.8, "old": 1.5}.get(spec.mode, 3.0)
        add(weight, "、".join(source))
    if track["rating"]:
        add((track["rating"] - 3) * 0.65, f"Navidrome 评分 {track['rating']}/5")
    if item.plays:
        plays_weight = min(item.plays, 10) / 10
        if spec.mode in {"discover", "old"}:
            plays_weight *= -1.5
        elif spec.mode == "favorites":
            plays_weight *= 2.0
        add(plays_weight, f"已记录播放 {item.plays} 次")
    if item.last_played:
        age = _age_days(item.last_played, now)
        if age < 7:
            add(-(7 - age) * 0.20, "近期有播放或监听记录")
    penalty = sum((14 - _age_days(stamp, now)) / 28 for stamp in item.early_stop_times
                  if stamp is not None and now - timedelta(days=14) < stamp <= now)
    if penalty:
        add(-penalty, "近期监听有早停信号，降低重复推荐")
    tel = item.telemetry
    if tel:
        engagement = min(1.2, tel["replays"] * 0.45 + tel["seek_backs"] * 0.3)
        if tel["completion_rate"] is not None and tel["completion_rate"] >= 0.85 and tel["sessions"] >= 2:
            engagement += 0.45
        if tel["lyrics_views"] >= 2:
            engagement += 0.2
        if engagement:
            weight = 0.25 if spec.mode in {"discover", "old"} else 1.0
            add(min(1.5, engagement) * weight, "收听投入度高（完播、重播、回听或查看歌词）")
        skip_penalty = sum((14 - _age_days(stamp, now)) / 18 for stamp in item.quick_skip_times
                           if now - timedelta(days=14) < stamp <= now)
        if skip_penalty:
            add(-skip_penalty, "近期主动快速切歌，暂时降低推荐")
        time_buckets = tel["time_buckets"]
        total_plays = sum(time_buckets.values())
        bucket_plays = time_buckets.get(current_bucket, 0)
        if total_plays >= 3 and bucket_plays >= 2 and bucket_plays * 2 >= total_plays:
            bucket_name = {
                "morning": "上午", "afternoon": "午后", "evening": "傍晚", "late_night": "深夜",
            }[current_bucket]
            add(0.6, f"常在当前时段收听（{bucket_name}）")
    if item.last_played is None and spec.mode == "discover":
        if item.plays == 0:
            add(1.65, "探索候选 · 曲库中没有播放记录")
        else:
            reasons.append("有播放计数，最近播放时间未知")

    for row in item.feedback:
        if row["action"] == "fit":
            add(6.0 if row["scene"] else 1.0, "手工场景适配" if row["scene"] else "手工适合推荐")
            scene_evidence |= bool(row["scene"])
        elif row["action"] == "like" and row["scene"]:
            add(4.0, "手工标为此场景喜欢")
            scene_evidence = True
        elif row["action"] == "skip":
            add(-2.0, "按手工跳过反馈暂时降序")

    if spec.scene:
        weight, reason = scene_hint(spec.scene, item.tags, item.genres, item.historical_names)
        if weight:
            add(weight, reason)
            scene_evidence = True
        elif suggestion := _soft_scene(item, spec.scene):
            add(*suggestion)
            scene_evidence = True
        scene_plays = tel.get("scene_plays", {}).get(spec.scene, 0)
        if scene_plays >= 2 and not _blocked(item, spec.scene):
            add(min(2.4, 0.8 * scene_plays), f"曾在该场景有效收听 {scene_plays} 次")
            scene_evidence = True
        if not scene_evidence:
            reasons.append("场景适配未知")

    own_weight = _preference_weight(item)
    affinities = []
    for feature in item.features:
        total, count = profile[feature]
        affinities.append(((total - own_weight) / (count + 1), feature))
    affinity, (label, value) = max(affinities, default=(0.0, ("", "")))
    if affinity > 0:
        add(min(affinity, 2.5), f"与已有偏好共享{label}「{value}」")
    if item.old_since:
        if spec.mode == "old":
            add(min(4.0, _age_days(item.old_since, now) / 30), "重温历史 QQ 收藏")
        elif spec.mode == "balanced" and not preferred:
            add(0.25, "QQ 歌单历史有记录")

    if item.annotations:
        reasons.append("有手工标注记忆")
    if not item.last_played and spec.exclude_recent_days:
        reasons.append("最近播放时间未知")
    if not reasons:
        reasons.append("曲库候选，暂无个人偏好证据")
    if not item.playable:
        reasons.append("仅有目录记忆，当前没有可用音源")
    return score, reasons, scene_evidence


def _soft_scene(item, scene):
    weights = {"playlist_current": 1.6, "playlist_history": 1.0, "collection": 1.6, "ai": 1.0}
    sources = {
        "playlist_current": "当前 QQ 歌单分类", "playlist_history": "历史 QQ 歌单分类",
        "collection": "个人收藏集分类", "ai": "AI 建议",
    }
    return max(
        ((weights[row["source"]] * row["confidence"], f"{sources[row['source']]} · {row['tag']}，可能适合")
         for row in item.classification if row["source"] in weights
         and row["group"] in {"activity", "suggestion"} and canonical_scene(row["tag"]) == scene),
        default=None,
    )


def _feature_cue(item, feature):
    cue = feature_cue(feature, item.tags, item.genres, item.historical_names, item.feature_feedback)
    if cue.reason or feature != "steady":
        return cue
    if any(row["source"] == "audio" and row["tag"] == "音量平稳" for row in item.classification):
        return Cue(0.5, "本地音频片段音量平稳")
    return cue


def _rotation(seed, key):
    return int.from_bytes(hashlib.sha256(f"{seed}\0{key}".encode()).digest()[:4]) / 2**32


_PHASES = ("前半段", "后半段")


def _cue_reason(prefix, cue):
    return f"{prefix}{cue.label}" + (f" · {cue.reason}" if cue.reason else "")


def _select(candidates, evidence, cues, spec):
    artist_counts = Counter()
    target = spec.target_minutes * 60 if spec.target_minutes else None
    selected = []
    total = 0.0
    phase_evidence = [[], []]
    while candidates and len(selected) < spec.limit:
        available = candidates
        phase = None
        if spec.energy_sequence:
            phase = int(total >= target / 2)
        if target is not None:
            remaining = target - total
            available = [
                row for row in candidates if row["duration"] and row["duration"] <= remaining
            ]
            if not available:
                closest = min(
                    (row for row in candidates if row["duration"]),
                    key=lambda row: abs(remaining - row["duration"]),
                    default=None,
                )
                if closest is None or abs(remaining - closest["duration"]) >= remaining:
                    break
                available = [closest]
            if phase == 0:
                fitting = [row for row in available if row["duration"] <= target / 2 - total]
                available = fitting or available
        feature = spec.energy_sequence[phase] if phase is not None else None

        def rank(row, feature=feature):
            repeated = max((artist_counts[artist] for artist in evidence[row["key"]].artists), default=0)
            energy = cues[row["key"]][feature].weight * 2 if feature else 0.0
            return row["score"] + energy - 1.25 * repeated, row["tie_break"], row["key"]

        best = max(available, key=rank)
        ranked_score, _, _ = rank(best)
        best["score"] = round(ranked_score, 3)
        if any(artist_counts[artist] for artist in evidence[best["key"]].artists):
            best["reasons"].append("同一歌手已选入，本首排序下调")
        if feature:
            cue = cues[best["key"]][feature]
            phase_evidence[phase].append(cue)
            best["reasons"].append(_cue_reason(f"{_PHASES[phase]}{ENERGY_LABELS[feature]}偏好 · ", cue))
        del best["tie_break"]
        candidates.remove(best)
        selected.append(best)
        artist_counts.update(evidence[best["key"]].artists)
        total += best["duration"] or 0
    return selected, total, phase_evidence


def collect_evidence(conn, tracks, spec, now, *, server_key=None, include_local=None):
    if include_local is None:
        include_local = server_key is None
    track_servers = {track["server_key"] for track in tracks if track["server_key"] is not None}
    server_key = _evidence_server(conn, track_servers, server_key)
    signals = _signals(conn, tracks)
    telemetry_signals = {
        server: telemetry.signals(conn, server) for server in (track_servers | {server_key}) if server
    }
    user_collections = collections.track_memberships(conn, tracks, server_key=server_key)
    history_counts = feedback_history_counts(conn, server_key=server_key)
    feedback_rows = _feedback_rows(conn, server_key=server_key, include_local=include_local)
    annotation_rows = _annotation_rows(conn, now, server_key=server_key, include_local=include_local)
    suggested = organize.suggestions(conn)
    audio = audio_features.cached(conn)
    return {
        track["key"]: Evidence.collect(
            track, signals, feedback_rows, annotation_rows, spec, now, suggested, audio,
            tel=telemetry_signals.get(track["server_key"] or server_key, {}).get(track["key"], {}),
            collection_names=tuple(row["name"] for row in user_collections.get(track["key"], ())),
            history_counts=history_counts,
        )
        for track in tracks
    }


def generate(conn, spec, *, now=None, tracks=None, server_key=None, include_local=None) -> dict:
    """Apply rules, rank recordings with local evidence, and explain the results."""
    spec = MixSpec.validate(spec)
    local_now = datetime.now().astimezone() if now is None else now
    now = _timestamp(local_now)
    if now is None:
        raise ValueError("now 需要有效的 ISO 8601 时间")
    local_hour = (datetime.fromisoformat(local_now) if isinstance(local_now, str) else local_now).hour
    current_bucket = telemetry.time_bucket(local_hour) if spec.mode != "random" else None
    with transaction(conn, write=False):
        if tracks is None:
            tracks = catalog.tracks(conn, server_key=server_key)
        filter_year = spec.year_from is not None or spec.year_to is not None
        if filter_year and not any(track["year"] is not None for track in tracks):
            raise ValueError(NO_RECORDING_YEARS)
        playlists = _resolve_playlists(conn, spec)
        evidence = collect_evidence(
            conn, tracks, spec, now, server_key=server_key, include_local=include_local,
        )
    profile = _profile(evidence.values(), spec.scene)
    rotating = spec.mode in {"discover", "old", "random"}
    seed = spec.seed or (now.date().isoformat() if rotating else "")
    candidates = []
    scene_evidence_by_key = {}
    features = set(spec.energy_sequence)
    if spec.prefer_less_vocals:
        features.add("less_vocals")
    if spec.prefer_steady:
        features.add("steady")
    cues = {}
    unknown_year = 0
    for item in evidence.values():
        if not _matches(item, spec, playlists, now):
            continue
        track = item.track
        if filter_year:
            year = track["year"]
            if year is None:
                unknown_year += 1
                continue
            if (spec.year_from is not None and year < spec.year_from
                    or spec.year_to is not None and year > spec.year_to):
                continue
        score, reasons, scene_evidence = _score(item, spec, playlists, profile, now, current_bucket)
        tie_break = _rotation(seed, track["key"]) if seed else 0.0
        if spec.mode == "random":
            score += 8 * tie_break
            reasons.append("加入随机轮换分")
        elif rotating:
            score += tie_break * 0.9
        cues[track["key"]] = {
            feature: _feature_cue(item, feature)
            for feature in features
        }
        if spec.prefer_less_vocals:
            voice = cues[track["key"]]["less_vocals"]
            score += voice.weight
            prefix = "人声" if not voice.weight else "少人声偏好 · "
            reasons.append(_cue_reason(prefix, voice))
        if spec.prefer_steady:
            steady = cues[track["key"]]["steady"]
            score += steady.weight
            reasons.append(_cue_reason("平稳偏好 · ", steady))
        scene_evidence_by_key[track["key"]] = scene_evidence
        candidates.append({
            **{name: track[name] for name in ("key", "title", "artists", "album", "nav_id", "duration", "year")},
            "playable": item.playable, "reasons": reasons,
            "score": score, "tie_break": tie_break,
            "annotations": item.annotations,
        })

    unknown_duration = sum(not row["duration"] for row in candidates)
    unknown_play_time = sum(evidence[row["key"]].last_played is None for row in candidates)
    had_candidates = bool(candidates)
    items, total, phase_evidence = _select(candidates, evidence, cues, spec)
    warnings = []
    if not tracks:
        warnings.append("曲库还没有曲目")
    elif not had_candidates:
        warnings.append("没有符合规则的曲目")
    elif not items:
        warnings.append("没有可用于本次时长目标的曲目")
    if unknown_year:
        warnings.append(f"{unknown_year} 首符合其他筛选条件的曲目缺少可靠的发行年份，未入选")
    if spec.prefer_familiar:
        warnings.append("熟悉度排序参考播放记录和喜欢状态，曲库无法直接判断旋律熟悉度")
    if spec.scene and items and not any(scene_evidence_by_key[row["key"]] for row in items):
        warnings.append("本次候选没有该场景的适配证据，排序参考已有个人偏好")
    if spec.mode == "old" and items and not any(evidence[row["key"]].old_since for row in items):
        warnings.append("入选曲目缺少 QQ 收藏历史，按现有偏好和轮换顺序选曲")
    missing = sum(not row["playable"] for row in items)
    if missing:
        warnings.append(f"{missing} 首当前没有可用音源")
    if spec.exclude_recent_days and unknown_play_time:
        warnings.append(f"{unknown_play_time} 首候选缺少播放时间，无法核实最近是否听过")
    if spec.target_minutes:
        if unknown_duration:
            warnings.append(f"{unknown_duration} 首候选缺时长，未参与时长目标")
        if abs(total - spec.target_minutes * 60) >= 1:
            warnings.append(f"目标 {spec.target_minutes:g} 分钟，选出约 {total / 60:.1f} 分钟已知时长")
    if spec.prefer_less_vocals:
        voice_cues = [cues[row["key"]]["less_vocals"] for row in items]
        unknown = sum(not cue.weight for cue in voice_cues)
        if unknown:
            warnings.append(f"{unknown} 首入选曲目人声信息未知")
        if not any(cue.weight > 0 for cue in voice_cues):
            warnings.append("入选曲目中没有支持少人声偏好的线索")
    if spec.prefer_steady and items and not any(cues[row["key"]]["steady"].weight > 0 for row in items):
        warnings.append("入选曲目中没有支持平稳偏好的线索")
    for phase, feature, observed in zip(_PHASES, spec.energy_sequence, phase_evidence):
        if not any(cue.weight > 0 for cue in observed):
            warnings.append(f"{phase}缺少支持{ENERGY_LABELS[feature]}偏好的线索")
        unknown = sum(not cue.weight for cue in observed)
        if unknown:
            warnings.append(f"{phase}有 {unknown} 首曲目的能量信息未知")
    return {"spec": spec.json(), "items": items, "warnings": warnings}


def _read_spec(path):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("规则 JSON 含重复字段")
        return result

    try:
        fd = os.open(path.expanduser(), os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError
            source = handle.read(65_537)
        if len(source) > 65_536:
            raise ValueError
        return json.loads(source, object_pairs_hook=unique_fields)
    except (OSError, ValueError, RecursionError):
        raise ValueError("无法读取规则 JSON，请检查文件大小、格式和重复字段") from None


def _mix_command(args, conn):
    if sum(value is not None for value in (args.text, args.spec, args.name)) != 1:
        raise ValueError("请指定一份选歌请求、--spec 或 --name")
    tracks = catalog.tracks(conn, server_key=args.server_key)
    if args.text is not None:
        spec = parse(conn, args.text, tracks=tracks)
    elif args.spec is not None:
        spec = _read_spec(args.spec)
    else:
        spec = load(conn, args.name)
    spec = MixSpec.validate(spec).json()
    if args.playable:
        spec["playable_only"] = True
    if args.limit is not None:
        spec["limit"] = args.limit
    result = generate(conn, spec, tracks=tracks, server_key=args.server_key)
    if args.save is not None:
        result["saved"] = save(conn, args.save, result["spec"])["name"]
    return result


def _render_mix(result):
    lines = []
    for index, row in enumerate(result["items"], start=1):
        artists = "、".join(row["artists"]) or "歌手未知"
        availability = "" if row["playable"] else "（缺音源）"
        lines.append(f"{index}. {row['title']} / {artists} [{row['key']}] {availability}".rstrip())
        lines.append(f"   {'；'.join(row['reasons'])}")
        for entry in row["annotations"]:
            details = " · ".join(filter(None, (entry["scene"], entry["tag"], entry["note"])))
            lines.append(f"   手工标注 · {details}")
    lines.extend(f"提示 · {warning}" for warning in result["warnings"])
    if "saved" in result:
        lines.append(f"已保存规则 · {result['saved']}")
    return "\n".join(lines)


def _annotation_command(args, conn):
    server_key = args.server_key
    if args.enable is not None or args.disable is not None:
        if args.tag or args.note or args.scene:
            raise ValueError("启用或停用标注只需曲目标识和标注编号")
        enabled = args.enable is not None
        return set_annotation_enabled(
            conn, args.key, args.enable if enabled else args.disable, enabled=enabled, server_key=server_key,
        )
    return annotate(conn, args.key, tags=args.tag, scene=args.scene, note=args.note, server_key=server_key)


def _render_annotation(result):
    if "enabled" in result:
        state = "启用" if result["enabled"] else "停用"
        return f"已{state}标注 · {result['key']} · #{result['annotation_id']}"
    identifiers = "、".join(f"#{entry}" for entry in result["annotation_ids"])
    return f"已保存标注 · {result['key']} · {identifiers}"


def _render_annotations(entries):
    lines = []
    for entry in entries:
        state = "启用" if entry["enabled"] else "停用"
        details = " · ".join(filter(None, (entry["scene"], entry["tag"], entry["note"])))
        lines.append(f"#{entry['annotation_id']} [{state}] {details}")
    return "\n".join(lines) or "暂无标注"


def register(subparsers) -> None:
    """Register mix selection, saved rules, and local annotations with the CLI."""
    def command(parsers, name, label, handler, renderer):
        parser = parsers.add_parser(name, help=label, description=label)
        parser.set_defaults(handler=handler, renderer=renderer, server_key=None)
        return parser

    mix = command(subparsers, "mix", "按请求生成选歌结果", _mix_command, _render_mix)
    source = mix.add_mutually_exclusive_group(required=True)
    source.add_argument("text", nargs="?", metavar="TEXT")
    source.add_argument("--spec", type=Path, metavar="PATH", help="读取 JSON 规则文件")
    source.add_argument("--name", metavar="NAME", help="运行已保存规则")
    mix.add_argument("--save", metavar="NAME", help="保存本次规则")
    mix.add_argument("--playable", action="store_true", help="只选当前可播放曲目")
    mix.add_argument("--limit", type=int, metavar="N", help="选歌数量上限")

    group = subparsers.add_parser("mixes", help="查看和运行已保存的规则")
    commands = group.add_subparsers(required=True)
    command(commands, "list", "列出规则名称", lambda args, conn: names(conn),
            lambda result: "\n".join(result) or "暂无已保存的选歌方案")
    command(commands, "show", "查看规则", lambda args, conn: load(conn, args.name),
            lambda result: json.dumps(result, ensure_ascii=False, indent=2)).add_argument("name")
    command(commands, "run", "重新选歌", lambda args, conn: generate(
        conn, load(conn, args.name), server_key=args.server_key,
    ), _render_mix).add_argument("name")

    entry = command(
        subparsers, "feedback", "记录曲目偏好",
        lambda args, conn: feedback(
            conn, args.key, args.action, scene=args.scene, note=args.note, days=args.days,
            server_key=args.server_key,
        ),
        lambda result: f"已记录反馈 · {result['key']} · {result['action']}",
    )
    entry.add_argument("key")
    entry.add_argument("action", choices=(*_ACTION_SLOT, "reset"))
    entry.add_argument("--scene", default="")
    entry.add_argument("--days", type=int)
    entry.add_argument("--note", default="")

    annotation = command(
        subparsers, "annotate", "新增、停用或启用曲目标注",
        _annotation_command, _render_annotation,
    )
    annotation.add_argument("key")
    annotation.add_argument("--tag", action="append", default=[])
    annotation.add_argument("--scene", default="")
    annotation.add_argument("--note", default="")
    status = annotation.add_mutually_exclusive_group()
    status.add_argument("--disable", type=int, metavar="ID", help="停用已有标注")
    status.add_argument("--enable", type=int, metavar="ID", help="重新启用已有标注")

    annotation_list = command(
        subparsers, "annotations", "列出曲目标注和编号",
        lambda args, conn: annotations(conn, args.key, scene=args.scene, server_key=args.server_key),
        _render_annotations,
    )
    annotation_list.add_argument("key")
    annotation_list.add_argument("--scene")
