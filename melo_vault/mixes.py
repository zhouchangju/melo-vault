"""Select and explain mixes from the live catalog and local preferences."""

import hashlib
import json
import os
import re
import stat
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path

from . import catalog
from .db import transaction
from .mix_spec import SCENES, MixSpec, canonical_scene, normalize, require_text
from .mix_spec import parse as parse

_ACTION_SLOT = {
    "like": "preference", "dislike": "preference",
    "fit": "fit", "avoid": "fit", "snooze": "snooze", "skip": "skip",
}
_TEMPORARY_DAYS = {"snooze": 14, "skip": 2}
_INSTRUMENTAL = {"instrumental", "纯音乐", "器乐", "器乐曲", "无人声"}
_SCENE_TAGS = {
    "coding": {"instrumental", "ambient", "lo-fi", "纯音乐", "氛围", "器乐"},
    "focus": {"instrumental", "ambient", "lo-fi", "纯音乐", "氛围", "器乐"},
    "study": {"instrumental", "ambient", "lo-fi", "纯音乐", "氛围", "器乐"},
    "relax": {"ambient", "氛围", "舒缓", "轻音乐"},
    "sleep": {"ambient", "氛围", "轻音乐", "助眠"},
    "workout": {"edm", "dance", "电子舞曲", "运动", "健身"},
    "calm": {"ambient", "氛围", "舒缓", "轻音乐"},
    "sad": {"伤感", "忧伤", "sad"},
    "happy": {"轻快", "快乐", "happy"},
}
_EVIDENCE_TABLES = {"mix_feedback", "mix_annotation"}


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


def _resolve_track(conn, key):
    key = require_text(key, "曲目标识")
    tracks = catalog.tracks(conn)
    for track in tracks:
        if key in _keys(track):
            return track
    for track in tracks:
        if key == track["qq_mid"]:
            return track
    raise ValueError("找不到曲目")


_PLAYLIST_FIELDS = ("include_history", "include_current", "exclude_history", "exclude_current", "prefer_history")


def _resolve_playlists(conn, spec):
    result = {field: {} for field in _PLAYLIST_FIELDS}
    if not any(getattr(spec, field) for field in result):
        return result
    rows = catalog.lists(conn, history=True)
    known_ids = {row["playlist_id"] for row in rows}
    lookup = defaultdict(set)
    for row in rows:
        lookup[normalize(row["name"])].add(row["playlist_id"])

    for field, resolved in result.items():
        for reference in getattr(spec, field):
            if reference.startswith("id:"):
                playlist_id = reference[3:]
                if playlist_id not in known_ids:
                    raise ValueError("找不到规则指定的 QQ 歌单 ID")
            else:
                matches = lookup[normalize(reference)]
                if len(matches) != 1:
                    raise ValueError("QQ 歌单名称未知或有重名，请用 melo lists --history 核对并指定 id:ID")
                playlist_id = next(iter(matches))
            resolved.setdefault(playlist_id, reference)
    return result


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
            stored[field] = ["id:" + playlist_id for playlist_id in resolved]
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


def feedback(conn, key, action, *, scene="", note="", days=None) -> dict:
    """Record feedback for one recording and scene. Reset clears that scope."""
    if not isinstance(action, str) or action not in (*_ACTION_SLOT, "reset"):
        raise ValueError("反馈动作需要 like、dislike、snooze、skip、fit、avoid 或 reset")
    scene = canonical_scene(scene)
    note = require_text(note, "备注", maximum=1000, empty=True)
    if days is not None and (type(days) is not int or not 1 <= days <= 36500):
        raise ValueError("反馈天数需要 1 至 36500 的整数")
    if action == "reset" and (days is not None or note):
        raise ValueError("重置反馈只接受曲目标识和场景")
    if days is None:
        days = _TEMPORARY_DAYS.get(action)
    now = datetime.now(UTC)
    expires = (now + timedelta(days=days)).isoformat() if days is not None else None

    with transaction(conn):
        track = _resolve_track(conn, key)
        aliases = _keys(track)
        placeholders = ", ".join("?" for _ in aliases)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mix_feedback (
                track_key TEXT NOT NULL, scene TEXT NOT NULL, slot TEXT NOT NULL,
                action TEXT NOT NULL, note TEXT NOT NULL, recorded_at TEXT NOT NULL,
                expires_at TEXT,
                PRIMARY KEY (track_key, scene, slot)
            )
        """)
        condition = f"track_key IN ({placeholders}) AND scene = ?"
        if action == "reset":
            conn.execute(f"DELETE FROM mix_feedback WHERE {condition}", (*aliases, scene))
        else:
            slot = _ACTION_SLOT[action]
            conn.execute(
                f"DELETE FROM mix_feedback WHERE {condition} AND slot = ?", (*aliases, scene, slot)
            )
            conn.execute("""
                INSERT INTO mix_feedback (track_key, scene, slot, action, note, recorded_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (track["key"], scene, slot, action, note, now.isoformat(), expires))
    return {
        "ok": True, "key": track["key"], "action": action,
        "scene": scene, "expires_at": expires,
    }


def annotate(conn, key, *, tags=None, scene="", note="") -> dict:
    """Remember user-supplied tags and notes with their recording and scene provenance."""
    scene = canonical_scene(scene)
    note = require_text(note, "备注", maximum=1000, empty=True)
    tags = MixSpec.validate({"tags": [] if tags is None else tags}).tags
    if not tags and not note:
        raise ValueError("标注需要至少一个标签或一条备注")
    recorded_at = datetime.now(UTC).isoformat()
    with transaction(conn):
        track = _resolve_track(conn, key)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mix_annotation (
                annotation_id INTEGER PRIMARY KEY,
                track_key TEXT NOT NULL, scene TEXT NOT NULL, tag TEXT NOT NULL,
                note TEXT NOT NULL, recorded_at TEXT NOT NULL
            )
        """)
        for tag in tags or ("",):
            conn.execute("""
                INSERT INTO mix_annotation (track_key, scene, tag, note, recorded_at)
                VALUES (?, ?, ?, ?, ?)
            """, (track["key"], scene, tag, note, recorded_at))
    return {"ok": True, "key": track["key"], "scene": scene, "tags": list(tags), "note": note}


def _rows_by_key(conn, table):
    rows = defaultdict(list)
    if table in _EVIDENCE_TABLES and _table_exists(conn, table):
        for row in conn.execute(f"SELECT * FROM {table}"):
            rows[row["track_key"]].append(dict(row))
    return rows


def _signals(conn, tracks):
    if find_spec(f"{__package__}.listening") is None:
        return {}
    from . import listening

    return {
        server: listening.signals(conn, server)
        for server in sorted({track["server_key"] for track in tracks if track["server_key"]})
    }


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
    last_played: datetime | None
    plays: int
    early_stops: int
    listening_seen: datetime | None
    old_since: datetime | None
    playable: bool
    liked: bool

    @classmethod
    def collect(cls, track, signals, feedback_rows, annotation_rows, scene, now):
        aliases = _keys(track)
        scopes = {"", scene}
        feedback = {}
        for key in aliases:
            for row in feedback_rows[key]:
                if row["scene"] not in scopes or _timestamp(row["recorded_at"]) > now:
                    continue
                slot = (row["scene"], row["slot"])
                if slot not in feedback or row["recorded_at"] > feedback[slot]["recorded_at"]:
                    feedback[slot] = row
        active = [
            row for row in feedback.values()
            if not row["expires_at"] or _timestamp(row["expires_at"]) > now
        ]
        annotations = [
            {name: row[name] for name in ("track_key", "scene", "tag", "note", "recorded_at")}
            | {"source": "manual"}
            for key in aliases for row in annotation_rows[key]
            if row["scene"] in scopes and _timestamp(row["recorded_at"]) <= now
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
        last_played = max(filter(None, (_timestamp(track["last_played"]), listening_seen)), default=None)
        global_preference = feedback.get(("", "preference"))
        active_preference = global_preference if global_preference in active else None
        liked = (
            active_preference["action"] == "like" if active_preference
            else bool(track["liked"] or track["starred"])
        )
        return cls(
            track, memberships, {normalize(row["name"]) for row in history},
            artists, genres, tags,
            {("歌手", value) for value in artists}
            | {("流派", value) for value in genres}
            | {("标签", value) for value in tags},
            annotations, active, last_played,
            max(track["play_count"] or 0, signal.get("plays") or 0),
            signal.get("early_stops") or 0, listening_seen,
            min((_timestamp(row["snapshot_at"]) for row in history), default=None),
            bool(track["nav_id"] and not track["missing"]), liked,
        )


def _profile(evidence, scene):
    totals = defaultdict(float)
    counts = Counter()
    for item in evidence:
        weight = float(item.liked) + max(0, (item.track["rating"] or 0) - 3) * 0.5
        weight += max(
            (2.0 if row["action"] == "fit" else 1.0 if row["action"] == "like" else 0.0
             for row in item.feedback), default=0.0,
        )
        if _blocked(item, scene):
            continue
        for feature in item.features:
            totals[feature] += weight
            counts[feature] += 1
    return {feature: total / (counts[feature] + 2) for feature, total in totals.items()}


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
        if playlists[f"include_{scope}"].keys() - observed:
            return False
        if playlists[f"exclude_{scope}"].keys() & observed:
            return False
    for field, observed in (
        ("titles", {normalize(item.track["title"])}),
        ("albums", {normalize(item.track["album"] or "")}), ("artists", item.artists),
        ("genres", item.genres), ("tags", item.tags),
    ):
        include = set(map(normalize, getattr(spec, field)))
        exclude = set(map(normalize, getattr(spec, f"exclude_{field}")))
        if (include and not include & observed) or exclude & observed:
            return False
    if spec.instrumental_only and not (item.tags | item.genres) & _INSTRUMENTAL:
        return False
    if spec.exclude_recent_days and item.last_played:
        if item.last_played >= now - timedelta(days=spec.exclude_recent_days):
            return False
    return not _blocked(item, spec.scene)


def _age_days(stamp, now):
    return max(0.0, (now - stamp).total_seconds() / 86400)


def _score(item, spec, playlists, profile, now):
    track = item.track
    score = 0.0
    reasons = []
    scene_evidence = False

    def add(amount, reason):
        nonlocal score
        score += amount
        reasons.append(reason)

    for scope, description in (("current", "当前歌单"), ("history", "历史歌单")):
        matches = set(playlists[f"include_{scope}"]).intersection(item.memberships[scope])
        names = sorted({row["name"] for row in track["memberships"][scope] if row["playlist_id"] in matches})
        if names:
            reasons.append(f"{description}归属 · {'、'.join(names)}")
    preferred = playlists["prefer_history"].keys() & item.memberships["history"]
    if preferred:
        names = sorted({row["name"] for row in track["memberships"]["history"] if row["playlist_id"] in preferred})
        add(4.0, f"参考历史收藏 · {'、'.join(names)}")
        scene_evidence = bool(spec.scene)

    for field, observed, label in (
        ("titles", {normalize(track["title"])}, "歌名（保留版本标记）"),
        ("albums", {normalize(track["album"] or "")}, "专辑"),
        ("artists", item.artists, "歌手"), ("genres", item.genres, "流派"),
        ("tags", item.tags, "手工标签"),
    ):
        matches = [value for value in getattr(spec, field) if normalize(value) in observed]
        if matches:
            reasons.append(f"匹配{label} · {'、'.join(matches)}")
    if spec.keys:
        reasons.append("匹配指定曲目版本")
    if spec.instrumental_only:
        if item.tags & _INSTRUMENTAL:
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
    if item.listening_seen and item.early_stops:
        age = _age_days(item.listening_seen, now)
        if age < 14:
            add(-min(item.early_stops, 3) * (14 - age) / 28, "近期监听有早停信号，降低重复推荐")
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
        scene_words = set(SCENES.get(spec.scene, (spec.scene,)))
        if scene_words & item.tags or any(row["scene"] for row in item.annotations):
            add(3.0, "手工场景标注")
            scene_evidence = True
        elif any(
            word in name if not word.isascii() else re.search(rf"\b{re.escape(word)}\b", name)
            for word in scene_words for name in item.historical_names
        ):
            add(2.4, "曾收藏在与该场景名称相关的 QQ 歌单，可能适合")
            scene_evidence = True
        elif (item.genres | item.tags) & _SCENE_TAGS.get(spec.scene, set()):
            add(1.9, "流派或标签和场景有一定关联，可能适合")
            scene_evidence = True
        if not scene_evidence:
            reasons.append("场景适配未知")

    affinities = [(profile.get(feature, 0.0), feature) for feature in item.features]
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


def _rotation(seed, key):
    return int.from_bytes(hashlib.sha256(f"{seed}\0{key}".encode()).digest()[:4]) / 2**32


def _select(candidates, evidence, spec):
    artist_counts = Counter()
    target = spec.target_minutes * 60 if spec.target_minutes else None
    selected = []
    total = 0.0
    while candidates and len(selected) < spec.limit:
        available = candidates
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
        best = max(available, key=lambda row: (
            row["score"] - 1.25 * max(
                (artist_counts[artist] for artist in evidence[row["key"]].artists), default=0
            ),
            row["tie_break"],
            row["key"],
        ))
        repeated = max((artist_counts[artist] for artist in evidence[best["key"]].artists), default=0)
        best["score"] = round(best["score"] - 1.25 * repeated, 3)
        if repeated:
            best["reasons"].append("优先让不同歌手进入前面的选曲")
        del best["tie_break"]
        candidates.remove(best)
        selected.append(best)
        artist_counts.update(evidence[best["key"]].artists)
        total += best["duration"] or 0
    return selected, total


def generate(conn, spec, *, now=None) -> dict:
    """Apply rules, rank recordings with local evidence, and explain the results."""
    spec = MixSpec.validate(spec)
    now = datetime.now(UTC) if now is None else _timestamp(now)
    if now is None:
        raise ValueError("now 需要有效的 ISO 8601 时间")
    with transaction(conn, write=False):
        tracks = catalog.tracks(conn)
        playlists = _resolve_playlists(conn, spec)
        all_signals = _signals(conn, tracks)
        feedback_rows = _rows_by_key(conn, "mix_feedback")
        annotation_rows = _rows_by_key(conn, "mix_annotation")

    evidence = {
        track["key"]: Evidence.collect(track, all_signals, feedback_rows, annotation_rows, spec.scene, now)
        for track in tracks
    }
    profile = _profile(evidence.values(), spec.scene)
    rotating = spec.mode in {"discover", "old"}
    seed = spec.seed or (now.date().isoformat() if rotating else "")
    candidates = []
    scene_evidence_by_key = {}
    for item in evidence.values():
        if not _matches(item, spec, playlists, now):
            continue
        track = item.track
        score, reasons, scene_evidence = _score(item, spec, playlists, profile, now)
        tie_break = _rotation(seed, track["key"]) if seed else 0.0
        if rotating:
            score += tie_break * 0.9
        scene_evidence_by_key[track["key"]] = scene_evidence
        candidates.append({
            **{name: track[name] for name in ("key", "title", "artists", "album", "nav_id", "duration")},
            "playable": item.playable, "reasons": reasons,
            "score": score, "tie_break": tie_break,
            "annotations": item.annotations,
        })

    unknown_duration = sum(not row["duration"] for row in candidates)
    unknown_play_time = sum(evidence[row["key"]].last_played is None for row in candidates)
    had_candidates = bool(candidates)
    items, total = _select(candidates, evidence, spec)
    warnings = []
    if not tracks:
        warnings.append("曲库还没有曲目")
    elif not had_candidates:
        warnings.append("没有符合规则的曲目")
    elif not items:
        warnings.append("没有可用于本次时长目标的曲目")
    if spec.scene and items and not any(scene_evidence_by_key[row["key"]] for row in items):
        warnings.append("本次候选没有该场景的适配证据，排序参考已有个人偏好")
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
    if args.text is not None:
        spec = parse(conn, args.text)
    elif args.spec is not None:
        spec = _read_spec(args.spec)
    else:
        spec = load(conn, args.name)
    spec = MixSpec.validate(spec).json()
    if args.playable:
        spec["playable_only"] = True
    if args.limit is not None:
        spec["limit"] = args.limit
    result = generate(conn, spec)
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


def register(subparsers) -> None:
    """Register mix selection, saved rules, and local annotations with the CLI."""
    def command(parsers, name, label, handler, renderer):
        parser = parsers.add_parser(name, help=label, description=label)
        parser.set_defaults(handler=handler, renderer=renderer)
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
    command(commands, "run", "重新选歌", lambda args, conn: generate(conn, load(conn, args.name)),
            _render_mix).add_argument("name")

    entry = command(
        subparsers, "feedback", "记录曲目偏好",
        lambda args, conn: feedback(conn, args.key, args.action, scene=args.scene, note=args.note, days=args.days),
        lambda result: f"已记录反馈 · {result['key']} · {result['action']}",
    )
    entry.add_argument("key")
    entry.add_argument("action", choices=(*_ACTION_SLOT, "reset"))
    entry.add_argument("--scene", default="")
    entry.add_argument("--days", type=int)
    entry.add_argument("--note", default="")

    annotation = command(
        subparsers, "annotate", "为曲目保存标签和备注",
        lambda args, conn: annotate(conn, args.key, tags=args.tag, scene=args.scene, note=args.note),
        lambda result: f"已保存标注 · {result['key']}",
    )
    annotation.add_argument("key")
    annotation.add_argument("--tag", action="append", default=[])
    annotation.add_argument("--scene", default="")
    annotation.add_argument("--note", default="")
