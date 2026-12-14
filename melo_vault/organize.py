"""Classification from catalog observations and explicitly accepted suggestions."""

import json
import math
import os
import re
import stat
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from . import audio_features, catalog, collections, db
from .mix_spec import normalize

_PLAYLIST_CATEGORIES = {
    "language": {
        "中文": ("中文歌", "中文歌曲"),
        "国语": ("国语歌", "国语歌曲"),
        "粤语": ("粤语歌", "粤语歌曲", "广东歌", "cantonese"),
        "英语": ("英文", "英文歌", "英文歌曲", "英语歌", "english"),
        "日语": ("日文", "日语歌", "日文歌", "japanese"),
        "韩语": ("韩文", "韩语歌", "韩文歌", "korean"),
        "法语": ("法语歌", "french"),
        "西语": ("西班牙语", "西语歌", "spanish"),
    },
    "region": {
        "华语": ("华语歌曲", "华语音乐"),
        "欧美": ("欧美音乐", "欧美歌曲"),
        "日韩": ("日韩音乐", "日韩歌曲"),
    },
    "style": {
        "器乐": ("纯音乐", "instrumental"),
        "氛围": ("ambient", "氛围音乐"),
        "轻音乐": ("easy listening",),
        "摇滚": ("rock", "摇滚乐"),
        "流行": ("pop", "流行音乐"),
        "抒情": ("抒情歌", "抒情歌曲", "ballad"),
        "民谣": ("folk",),
        "爵士": ("jazz", "爵士乐"),
        "古典": ("classical", "古典音乐"),
        "电子": ("electronic", "电子音乐"),
        "舞曲": ("edm", "电子舞曲", "dance"),
        "说唱": ("嘻哈", "hip hop", "hip-hop", "rap"),
        "Lo-fi": ("lofi",),
        "影视原声": ("原声", "ost", "soundtrack"),
        "国风": ("中国风",),
        "古风": ("古风音乐", "古风歌曲"),
        "古韵": (),
    },
    "mood": {
        "怀旧": ("复古",),
        "动感": (),
        "力量": (),
        "轻声": (),
        "治愈": ("治愈系",),
        "伤感": ("忧伤",),
        "激昂": (),
        "甜美": (),
    },
    "theme": {
        "经典": ("经典老歌", "经典金曲", "金曲"),
        "动漫": ("动画", "动漫歌曲"),
        "游戏": ("游戏音乐", "游戏原声"),
        "爱情": ("情歌",),
        "影视": ("影视金曲",),
    },
    "activity": {
        "学习": ("备考", "toefl", "toefl进行曲", "omscs", "study"),
        "专注": ("深度工作", "focus"),
        "写代码": ("编程", "coding", "写代码听"),
        "运动": ("跑步", "健身", "workout", "running", "健身歌单", "跑步歌单"),
        "睡前": ("助眠", "sleep"),
        "放松": ("relax",),
        "夜间开车": ("夜间驾驶", "晚上开车", "深夜开车", "夜间公路", "night drive"),
        "通勤": ("commute", "上下班", "上下班路上", "上班路上", "下班路上"),
        "唱歌": ("我能唱的歌", "ktv", "karaoke"),
    },
}
_PLAYLIST_NAMES = {
    normalize(name): (group, tag)
    for group, categories in _PLAYLIST_CATEGORIES.items()
    for tag, names in categories.items()
    for name in (tag, *names)
}
_MUSIC_PREFIXES = sorted(
    (name for name, (group, _) in _PLAYLIST_NAMES.items() if group in {"region", "language"}),
    key=len, reverse=True,
)
_NOISE = {
    "喜欢", "我喜欢", "我的喜欢", "我喜欢的音乐", "favorites", "liked",
    "待整理", "待分类", "待处理", "未分类", "新建歌单", "临时", "测试", "pending",
    "其他", "默认", "默认歌单", "杂项", "噪声", "noise", "todo", "to do",
}
_ERA = re.compile(r"(?:((?:19|20)\d0|\d0)(?:s|年代)|(\d{2})后)")
_YEAR = re.compile(r"((?:19|20)\d{2})(年度?)?\s*(.*)")
_YEAR_SUFFIXES = {"精选", "金曲", "老歌", "怀旧", "经典", "收藏", "回顾", "歌单"}
_AI_PREFIX = re.compile(r"^(?:ai\s*[·・:：]\s*)+", re.IGNORECASE)
_CATEGORY_SEPARATOR = re.compile(r"\s*[与和·・/|]\s*")
_EXCLUDED_PREFIX = re.compile(r"^(?:todo\b|(?:待整理|待分类|待处理)\s*[:：-]|(?:不是|并非|不要|排除|不含))")

_AI_TABLE = """
CREATE TABLE IF NOT EXISTS organize_suggestion (
    track_key TEXT NOT NULL,
    label_key TEXT NOT NULL,
    tag TEXT NOT NULL,
    confidence REAL NOT NULL,
    reason TEXT NOT NULL,
    dismissed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (track_key, label_key)
)
"""


def aliases(track):
    return tuple(dict.fromkeys(key for key in (track["key"], track["nav_key"]) if key))


def _category_name(name):
    name = normalize(_AI_PREFIX.sub("", normalize(name)))
    if name and not _EXCLUDED_PREFIX.match(name) and not (_NOISE & set(_CATEGORY_SEPARATOR.split(name))):
        return name
    return ""


def playlist_name(row):
    return "" if row["liked"] else _category_name(row["name"])


def _playlist_categories(name):
    if name in _PLAYLIST_NAMES:
        return (_PLAYLIST_NAMES[name],)
    if era := _ERA.fullmatch(name):
        decade, cohort = era.groups()
        if cohort is not None:
            return (("era", f"{cohort}后"),)
        if len(decade) == 2:
            decade = ("20" if int(decade) < 30 else "19") + decade
        return (("era", f"{decade}年代"),)
    if year := _YEAR.fullmatch(name):
        value, marker, suffix = year.groups()
        category = _PLAYLIST_NAMES.get(suffix)
        if suffix in _YEAR_SUFFIXES or (marker and (not suffix or category)):
            return (("era", f"{value}年"),) + ((category,) if category else ())
    for prefix in _MUSIC_PREFIXES:
        if name.startswith(prefix):
            suffix = _PLAYLIST_NAMES.get(name[len(prefix):].strip())
            if suffix and suffix[0] in {"style", "mood", "theme"}:
                return _PLAYLIST_NAMES[prefix], suffix
    return ()


def _from_name(name):
    return (
        category
        for token in _CATEGORY_SEPARATOR.split(_category_name(name))
        for category in _playlist_categories(token)
    )


def table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def suggestions(conn):
    rows = defaultdict(dict)
    if table_exists(conn, "organize_suggestion"):
        for row in conn.execute("SELECT * FROM organize_suggestion"):
            rows[row["track_key"]][row["label_key"]] = row
    return rows


def _evidence(tag, group, source, confidence, reason, **details):
    return {
        "tag": tag, "group": group, "source": source,
        "confidence": confidence, "reason": reason, **details,
    }


def labels(track, annotations, suggestion_rows, metrics=None, *, user_collections=()):
    """Return evidence rows with provenance. Aliases share suggestions and observations."""
    observed = defaultdict(set)
    for row in track["memberships"]["history"]:
        if row["liked"]:
            continue
        scope = "playlist_current" if row["current"] else "playlist_history"
        for category in _from_name(row["name"]):
            observed[(*category, scope)].add(row["name"])
    result = [
        _evidence(tag, group, scope, 0.95, "QQ 歌单名称匹配分类词汇", playlists=sorted(names))
        for (group, tag, scope), names in sorted(observed.items())
    ]
    collection_evidence = defaultdict(set)
    for name in user_collections:
        for category in _from_name(name):
            collection_evidence[category].add(name)
    result.extend(
        _evidence(tag, group, "collection", 0.92, "个人收藏集名称匹配分类词汇", evidence=min(names))
        for (group, tag), names in sorted(collection_evidence.items())
    )
    genres = {normalize(value): value.strip() for value in re.split(r"[,;，；/]", track["genre"] or "")
              if normalize(value)}
    result.extend(_evidence(tag, "style", "genre", 1.0, "Navidrome 流派字段")
                  for tag in sorted(genres.values()))
    result.extend(
        _evidence(row["tag"], "manual", "manual", 1.0, "启用的手工标注",
                  scene=row["scene"], annotation_id=row["annotation_id"])
        for row in annotations if row["tag"]
    )
    song_keys = aliases(track)
    proposed = defaultdict(list)
    for key in song_keys:
        for label_key, row in suggestion_rows.get(key, {}).items():
            proposed[label_key].append(row)
    for _, rows in sorted(proposed.items()):
        if not any(row["dismissed"] for row in rows):
            row = rows[0]
            result.append(_evidence(row["tag"], "suggestion", "ai", row["confidence"], row["reason"]))
    if metrics:
        spread = metrics["section_spread_db"]
        if spread is not None and metrics["rms_dbfs"] is not None:
            if spread <= 3 and metrics["rms_dbfs"] >= -55:
                result.append(_evidence("音量平稳", "dynamics", "audio", 0.65,
                                        "分析片段的完整分段 RMS 差不超过 3 dB"))
            elif spread >= 12:
                result.append(_evidence("音量起伏", "dynamics", "audio", 0.65,
                                        "分析片段的完整分段 RMS 差至少 12 dB"))
    return result


def _track_index(tracks):
    return {key: track for track in tracks for key in aliases(track)}


def _suggestion_text(value, length):
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError("建议字段需要可打印文本")
    value = value.strip()
    if not value or len(value) > length:
        raise ValueError(f"建议字段需要 1 至 {length} 个可打印字符")
    return value


def _read_suggestions(path):
    try:
        fd = os.open(path.expanduser(), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError
            raw = handle.read(65_537)
        if len(raw) > 65_536:
            raise ValueError
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=catalog._json_object,
                             parse_constant=catalog._bad_json_constant)
    except (OSError, ValueError, RecursionError):
        raise ValueError("建议文件需要有效的 UTF-8 JSON，最多 65536 字节且字段不能重复") from None

    if not isinstance(payload, dict) or set(payload) != {"items"}:
        raise ValueError("建议文件根对象需要且仅接受 items")
    items = payload["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= 250:
        raise ValueError("items 需要 1 至 250 项")
    parsed = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {"key", "labels"}:
            raise ValueError("每项建议需要且仅接受 key 和 labels")
        key = _suggestion_text(item["key"], 160)
        entries = item["labels"]
        if not isinstance(entries, list) or not 1 <= len(entries) <= 12:
            raise ValueError("每首曲目需要 1 至 12 个建议标签")
        prepared = {}
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"tag", "confidence", "reason"}:
                raise ValueError("每个标签需要且仅接受 tag、confidence 和 reason")
            tag = _suggestion_text(entry["tag"], 64)
            reason = _suggestion_text(entry["reason"], 500)
            confidence = entry["confidence"]
            if type(confidence) not in (int, float) or not 0 < confidence <= 1 or not math.isfinite(confidence):
                raise ValueError("建议置信度需要大于 0 且不超过 1")
            label_key = normalize(tag)
            if label_key in prepared:
                raise ValueError("同一项存在重复建议标签")
            prepared[label_key] = tag, min(confidence, 0.75), reason
        parsed.append((key, prepared))
    return parsed


def import_suggestions(conn, path, *, apply=False):
    incoming = _read_suggestions(path)
    counts = Counter(changed=0, unchanged=0, dismissed=0)
    with db.transaction(conn, write=apply):
        index = _track_index(catalog.tracks(conn))
        persisted = suggestions(conn)
        if apply:
            conn.execute(_AI_TABLE)
        selected = set()
        for key, entries in incoming:
            track = index.get(key)
            if track is None:
                raise ValueError("建议含未知的稳定曲目键")
            if track["key"] in selected:
                raise ValueError("建议重复提交同一曲目或其别名")
            selected.add(track["key"])
            for label_key, values in entries.items():
                previous = [
                    (alias, persisted[alias][label_key]) for alias in aliases(track)
                    if label_key in persisted.get(alias, {})
                ]
                if any(row["dismissed"] for _, row in previous):
                    counts["dismissed"] += 1
                    continue
                if previous and all(tuple(row[field] for field in ("tag", "confidence", "reason")) == values
                                    for _, row in previous):
                    counts["unchanged"] += 1
                    continue
                counts["changed"] += 1
                if apply:
                    for alias, _ in previous or [(key, None)]:
                        conn.execute("""
                            INSERT INTO organize_suggestion VALUES (?, ?, ?, ?, ?, 0)
                            ON CONFLICT(track_key, label_key) DO UPDATE SET
                                tag = excluded.tag, confidence = excluded.confidence, reason = excluded.reason
                        """, (alias, label_key, *values))
    return {"apply": apply, "tracks": len(selected), **counts}


def dismiss_suggestion(conn, key, tag):
    tag = _suggestion_text(tag, 64)
    label_key = normalize(tag)
    with db.transaction(conn):
        track = _track_index(catalog.tracks(conn)).get(key)
        if track is None:
            raise ValueError("找不到稳定曲目键")
        persisted = suggestions(conn)
        previous = [persisted.get(alias, {}).get(label_key) for alias in aliases(track)]
        if not any(previous):
            raise ValueError("找不到该曲目的 AI 建议")
        changed = False
        for alias, row in zip(aliases(track), previous, strict=True):
            if row is None or not row["dismissed"]:
                conn.execute("""
                    INSERT INTO organize_suggestion VALUES (?, ?, ?, 0, '', 1)
                    ON CONFLICT(track_key, label_key) DO UPDATE SET dismissed = 1
                """, (alias, label_key, tag))
                changed = True
    return {"key": track["key"], "tag": tag, "changed": changed}


def classify_command(args, conn):
    from . import mixes

    if not 1 <= args.limit <= 100 or args.offset < 0:
        raise ValueError("分类分页需要非负偏移和 1 至 100 首曲目")
    with db.transaction(conn, write=False):
        tracks = catalog.tracks(conn, server_key=args.server_key)
        index = _track_index(tracks)
        if args.key is not None and args.key not in index:
            raise ValueError("找不到稳定曲目键")
        scope = mixes._evidence_server(conn, {t["server_key"] for t in tracks if t["server_key"] is not None}, args.server_key)
        annotation_rows = mixes._annotation_rows(
            conn, datetime.now(UTC), server_key=scope, include_local=args.server_key is None,
        )
        proposed = suggestions(conn)
        audio = audio_features.cached(conn)
        memberships = collections.track_memberships(conn, tracks, server_key=scope)
        groups = defaultdict(Counter)
        items = []
        matched = 0
        unclassified = 0
        for track in sorted(tracks, key=lambda row: row["key"]):
            active = [row for alias in aliases(track) for row in annotation_rows[alias] if row["enabled"]]
            metrics = audio_features.cached_metrics(track, audio)
            evidence = labels(track, active, proposed, metrics,
                              user_collections=(row["name"] for row in memberships.get(track["key"], ())))
            unclassified += not evidence
            by_group = {(row["group"], normalize(row["tag"])) for row in evidence}
            for group, tag in by_group:
                groups[group][tag] += 1
            if args.key is not None and index[args.key] is not track:
                continue
            if args.unclassified and evidence:
                continue
            if args.tag is not None and not any(normalize(row["tag"]) == normalize(args.tag) for row in evidence):
                continue
            if matched >= args.offset and len(items) < args.limit:
                items.append({
                    "key": track["key"], "title": track["title"], "artists": track["artists"],
                    "labels": evidence, "audio": metrics,
                })
            matched += 1
    end = args.offset + args.limit
    return {
        "total": len(tracks), "classified": len(tracks) - unclassified, "unclassified": unclassified,
        "groups": {group: dict(sorted(counts.items())) for group, counts in sorted(groups.items())},
        "matched": matched, "offset": args.offset,
        "next_offset": end if end < matched else None, "items": items,
    }


def render_classification(result):
    groups = {
        "language": "语言", "region": "地域", "style": "风格", "theme": "主题",
        "activity": "场景", "mood": "情绪", "era": "年代", "dynamics": "音量变化",
        "manual": "手工标签", "suggestion": "AI 建议",
    }
    sources = {
        "manual": "手工", "ai": "AI 建议", "audio": "音频分析", "genre": "文件流派",
        "playlist_current": "当前歌单", "playlist_history": "历史歌单", "collection": "个人收藏集",
    }
    lines = [f"曲目 {result['total']} 首 · 已分类 {result['classified']} · 未分类 {result['unclassified']}"]
    for group, counts in result["groups"].items():
        lines.append(f"{groups.get(group, group)}  " + "、".join(f"{tag} ({count})" for tag, count in counts.items()))
    lines.append(f"符合条件 {result['matched']} 首")
    for item in result["items"]:
        lines.append(f"{item['key']}  {item['title']}  {' / '.join(item['artists'])}")
        for row in item["labels"]:
            detail = " · " + "、".join(row["playlists"]) if "playlists" in row else ""
            if row["source"] == "collection":
                detail = f" · {row['evidence']}"
            source = sources.get(row["source"], row["source"])
            lines.append(f"  {row['tag']} [{source} {row['confidence']:g}] {row['reason']}{detail}")
    if result["next_offset"] is not None:
        lines.append(f"下一页 --offset {result['next_offset']}")
    return "\n".join(lines)


def register(commands):
    classify = commands.add_parser("classify", help="查看自动分类及来源")
    classify.add_argument("--tag")
    classify.add_argument("--key")
    classify.add_argument("--unclassified", action="store_true")
    classify.add_argument("--limit", type=int, default=20)
    classify.add_argument("--offset", type=int, default=0)
    classify.set_defaults(handler=classify_command, renderer=render_classification)

    group = commands.add_parser("suggestions", help="导入或撤回 AI 分类建议")
    actions = group.add_subparsers(required=True)
    load = actions.add_parser("import", help="预览或应用本地 JSON 建议")
    load.add_argument("path", type=Path)
    load.add_argument("--apply", action="store_true")
    load.set_defaults(handler=lambda args, conn: import_suggestions(conn, args.path, apply=args.apply))
    dismiss = actions.add_parser("dismiss", help="撤回曲目的 AI 标签")
    dismiss.add_argument("key")
    dismiss.add_argument("tag")
    dismiss.set_defaults(handler=lambda args, conn: dismiss_suggestion(conn, args.key, args.tag))

    audio_features.register(commands)
