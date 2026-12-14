"""Orchestrate local music refresh, ordered curation, and verified publication."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from . import catalog, db, listening, mixes, navidrome
from .flow_context import context_command, render_context
from .mix_spec import MixSpec, canonical_scene, require_text
from .nav_transport import clean_text

_HISTORY_DDL = """
    CREATE TABLE IF NOT EXISTS flow_history (
        revision INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        payload TEXT NOT NULL
    )
"""
_HISTORY_INDEX = """
    CREATE INDEX IF NOT EXISTS flow_history_name_revision ON flow_history (name, revision DESC)
"""


def _history_exists(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'flow_history'"
    ).fetchone() is not None


def _record_history(conn, result):
    payload = {
        field: result[field]
        for field in ("source", "items", "publication", "warnings", "playable_count", "status")
    }
    payload["publication"] = {
        field: result["publication"][field]
        for field in ("playlist_id", "state", "count", "keys", "skipped")
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    with db.transaction(conn):
        conn.execute(_HISTORY_DDL)
        conn.execute(_HISTORY_INDEX)
        name = result["name"]
        latest = conn.execute(
            "SELECT revision, payload FROM flow_history WHERE name = ? ORDER BY revision DESC LIMIT 1",
            (name,),
        ).fetchone()
        if latest is not None and latest["payload"] == encoded:
            return latest["revision"]
        return conn.execute(
            "INSERT INTO flow_history (name, recorded_at, payload) VALUES (?, ?, ?)",
            (name, datetime.now(UTC).isoformat(), encoded),
        ).lastrowid


def _history_command(args, conn):
    if not 1 <= args.limit <= 100:
        raise ValueError("历史批次需要 1 至 100 条")
    name = _playlist_name(args.name)
    rows = []
    if _history_exists(conn):
        for row in conn.execute(
            "SELECT * FROM flow_history WHERE name = ? ORDER BY revision DESC LIMIT ?",
            (name, args.limit),
        ):
            entry = json.loads(row["payload"])
            rows.append({
                "revision": row["revision"], "recorded_at": row["recorded_at"],
                "source": entry["source"], "count": entry["publication"]["count"],
                "candidate_count": len(entry["items"]),
            })
    return {"name": name, "history": rows}


def _explain_command(args, conn):
    name = _playlist_name(args.name)
    if args.revision is not None and not 1 <= args.revision < 2**63:
        raise ValueError("历史编号无效")
    row = None
    if _history_exists(conn):
        if args.revision is None:
            row = conn.execute(
                "SELECT * FROM flow_history WHERE name = ? ORDER BY revision DESC LIMIT 1", (name,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM flow_history WHERE name = ? AND revision = ?", (name, args.revision),
            ).fetchone()
    if row is None:
        raise ValueError("没有找到该歌单的已核验发布历史")
    return {"name": name, "revision": row["revision"], "recorded_at": row["recorded_at"]} | json.loads(
        row["payload"]
    )


def _playlist_name(value):
    if not clean_text(value) or len(value) > 255 or value != value.strip():
        raise ValueError("歌单名称无效")
    return value


def _preview_item(track, reasons):
    return {field: track[field] for field in ("key", "title", "artists", "album", "duration")} | {
        "playable": bool(track["nav_id"] and not track["missing"]),
        "reasons": reasons,
    }


def _selection(conn, path, scene, library):
    try:
        raw = mixes._read_spec(path)
    except ValueError:
        raise ValueError("无法读取选曲 JSON，请检查文件大小、格式和重复字段") from None
    if (
        not isinstance(raw, dict) or raw.keys() != {"items"}
        or not isinstance(raw["items"], list) or not 1 <= len(raw["items"]) <= 1000
    ):
        raise ValueError("选曲 JSON 需要 items 数组，含 1 至 1000 条选曲")
    lookup = {}
    for track in library:
        lookup[track["key"]] = track
        if track["nav_key"]:
            lookup[track["nav_key"]] = track
    items, tracks, seen = [], [], set()
    for index, row in enumerate(raw["items"], 1):
        if not isinstance(row, dict) or row.keys() != {"key", "reason"}:
            raise ValueError(f"第 {index} 条选曲只能含 key 和 reason")
        key = require_text(row["key"], "曲目键", maximum=255)
        reason = require_text(row["reason"], "选曲理由", maximum=1000)
        if key != row["key"] or key not in lookup:
            raise ValueError(f"第 {index} 条选曲缺少有效的本地曲目键")
        track = lookup[key]
        if track["key"] in seen:
            raise ValueError(f"第 {index} 条选曲重复指向同一曲库记录")
        seen.add(track["key"])
        tracks.append(track)
        items.append(_preview_item(track, [reason]))
    _check_selection_feedback(conn, tracks, scene)
    return items


def _check_selection_feedback(conn, tracks, scene):
    evidence = mixes.collect_evidence(conn, tracks, MixSpec(scene=scene), datetime.now(UTC))
    for track in tracks:
        if mixes._blocked(evidence[track["key"]], scene):
            raise ValueError(f"选曲 {track['key']} 已被当前负反馈排除")


def _rule_roster(conn, name, source, spec, *, playable, library, server_key):
    spec = MixSpec.validate(spec).json()
    if playable:
        spec["playable_only"] = True
    result = mixes.generate(conn, spec, tracks=library, server_key=server_key)
    items = [
        {field: row[field] for field in ("key", "title", "artists", "album", "duration", "playable", "reasons")}
        for row in result["items"]
    ]
    roster = _new_roster(name, source, items, result["warnings"], spec["scene"])
    roster["playable_only"] = spec["playable_only"]
    if not spec["playable_only"] and roster["publication"]["skipped"]:
        roster["warnings"].append("可加 --playable，按同一规则只从可播放曲目重新选歌")
    return roster


def _new_roster(name, source, items, warnings, scene):
    missing = [{"key": row["key"], "reason": "missing"} for row in items if not row["playable"]]
    playable = [row["key"] for row in items if row["playable"]]
    return {
        "name": name, "source": source, "items": items, "warnings": warnings, "scene": scene,
        "status": "complete" if playable and not missing else "partial",
        "playable_count": len(playable),
        "publication": {
            "state": "local_preview" if playable else "no_playable",
            "applied": False, "changed": False, "playlist_id": None,
            "keys": playable, "count": len(playable), "skipped": missing,
        },
    }


def _failed_publication(result, message):
    result["status"] = "partial"
    result["publication"].update(state="failed", error=message)
    return result


def _publish_roster(conn, client, result, *, apply):
    if not result["playable_count"]:
        return result
    try:
        publication = navidrome.publish(
            conn, client, result["name"], [row["key"] for row in result["items"]], apply=apply,
            before_write=lambda: _check_roster_feedback(conn, result["items"], result["scene"]),
        )
    except ValueError as error:
        return _failed_publication(result, str(error))
    except sqlite3.Error:
        return _failed_publication(result, "无法读取或写入发布回执，请先核对远端歌单")

    result["publication"] = {
        field: publication[field] for field in ("state", "applied", "changed", "playlist_id", "count")
    } | {
        "keys": [row["key"] for row in publication["items"]],
        "skipped": [{field: row[field] for field in ("key", "reason")} for row in publication["skipped"]],
    }
    if publication["skipped"]:
        result["status"] = "partial"
    if result["publication"]["state"] == "verified":
        try:
            result["revision"] = _record_history(conn, result)
        except sqlite3.Error:
            result["status"] = "partial"
            result["warnings"].append("远端歌单已核验，本地选曲历史写入失败")
    return result


def _curate_command(args, conn):
    name = _playlist_name(args.name)
    library = catalog.tracks(conn, server_key=args.server_key)
    if args.selection is not None:
        if args.playable:
            raise ValueError("--playable 只用于按规则选歌")
        scene = canonical_scene(args.scene) if args.scene is not None else ""
        with db.transaction(conn, write=False):
            items = _selection(conn, args.selection, scene, library)
        result = _new_roster(name, "selection", items, [], scene)
    else:
        if args.scene is not None:
            raise ValueError("--scene 只用于 --selection")
        if args.text is not None:
            source, spec = "text", mixes.parse(conn, args.text, tracks=library)
        elif args.spec is not None:
            source, spec = "spec", mixes._read_spec(args.spec)
        else:
            source, spec = "saved", mixes.load(conn, name)
        result = _rule_roster(
            conn, name, source, spec, playable=args.playable, library=library, server_key=args.server_key,
        )
    if args.apply and result["playable_count"]:
        try:
            client = navidrome.Client.from_home(args.home)
        except ValueError as error:
            return _failed_publication(result, str(error))
        if args.selection is not None:
            with db.transaction(conn, write=False):
                _check_roster_feedback(conn, items, scene)
        _publish_roster(conn, client, result, apply=True)
    return result


def _check_roster_feedback(conn, items, scene):
    tracks = {track["key"]: track for track in catalog.tracks(conn)}
    ordered = []
    for item in items:
        key = item["key"]
        if key not in tracks:
            raise ValueError(f"选曲 {key} 已不在当前曲库")
        ordered.append(tracks[key])
    _check_selection_feedback(conn, ordered, scene)


def _ingest(conn, home, client):
    listening.ingest(conn, home, client.server_key, client.username)


def _stage(operation, *, show_counts=()):
    try:
        data = operation()
    except ValueError as error:
        return {"state": "failed", "error": str(error)}
    except OSError:
        return {"state": "failed", "error": "无法访问本地数据"}
    except sqlite3.Error:
        return {"state": "failed", "error": "无法读取或写入曲库数据库"}
    return {"state": "complete"} | {field: data[field] for field in show_counts}


def _import_qq(conn, directory):
    directory = directory.expanduser()
    if not directory.is_dir():
        raise ValueError("请选择现有 QQ 快照集的根目录")
    return catalog.import_qq(conn, directory)


def _refresh_command(args, conn):
    if args.apply and args.name is None and not args.all:
        raise ValueError("刷新并发布需要指定 --name 或 --all")
    if args.playable and args.name is None and not args.all:
        raise ValueError("--playable 需要指定 --name 或 --all")
    names = mixes.names(conn) if args.all else []
    if args.name is not None:
        names = [_playlist_name(args.name)]
    rules = [(name, mixes.load(conn, name)) for name in names]
    stages = {"qq": {"state": "skipped"}}
    if args.qq_dir is not None:
        stages["qq"] = _stage(
            lambda: _import_qq(conn, args.qq_dir), show_counts=("imported", "unchanged"),
        )

    client = None
    try:
        client = navidrome.Client.from_home(args.home)
    except ValueError as error:
        stages["navidrome"] = {"state": "failed", "error": str(error)}
        stages["listening"] = {"state": "skipped", "reason": "没有可用的 Navidrome 配置"}
    if client is not None:
        stages["navidrome"] = _stage(
            lambda: navidrome.sync(conn, client),
            show_counts=("synced", "auto_linked", "available", "marked_missing"),
        )
        stages["listening"] = (
            _stage(lambda: _ingest(conn, args.home, client)) if stages["navidrome"]["state"] == "complete"
            else {"state": "skipped", "reason": "Navidrome 同步未完成"}
        )
    failed = any(stage["state"] == "failed" for stage in stages.values())
    playlists = []
    for name, spec in rules:
        try:
            server_key = client.server_key if client else None
            library = catalog.tracks(conn, server_key=server_key)
            result = _rule_roster(
                conn, name, "saved", spec, playable=args.playable, library=library, server_key=server_key,
            )
        except ValueError as error:
            playlists.append({
                "name": name, "status": "partial", "items": [], "warnings": [str(error)],
                "playable_count": 0, "publication": {"state": "failed", "skipped": []},
            })
            continue
        if failed and result["playable_count"]:
            result["status"] = "partial"
            result["warnings"].append("刷新有步骤失败，歌单保留为本地预览")
        elif client is not None:
            _publish_roster(conn, client, result, apply=args.apply)
        playlists.append(result)
    warnings = ["暂无保存的规则"] if args.all and not rules else []
    return {
        "status": "partial" if failed or any(row["status"] == "partial" for row in playlists) else "complete",
        "stages": stages, "playlists": playlists, "warnings": warnings,
    }


def _render_roster(result):
    publication = result["publication"]
    status = {"complete": "完成", "partial": "部分完成"}[result.get("status", "complete")]
    state = {
        "local_preview": "本地预览", "no_playable": "没有可播放曲目，保留远端歌单",
        "preview": "发布预览", "verified": "已核验远端顺序", "failed": "未完成发布检查",
    }[publication["state"]]
    lines = [f"{result['name']} · {status} · {state} · 可播放 {result['playable_count']} 首"]
    if result.get("playable_only"):
        lines.append("仅从可播放曲目选歌")
    if publication.get("state") in {"preview", "verified"}:
        lines.append(f"通过发布检查 {publication['count']} 首")
    if publication.get("error"):
        lines.append(publication["error"])
    skipped = {row["key"]: row["reason"] for row in publication["skipped"]}
    for index, row in enumerate(result["items"], 1):
        marker = {"missing": "（缺音源）", "duplicate": "（重复录音）"}.get(skipped.get(row["key"]), "")
        artists = "、".join(row["artists"]) or "歌手未知"
        lines.append(f"{index}. {row['title']} / {artists} [{row['key']}]{marker}")
        lines.append(f"   {'；'.join(row['reasons'])}")
    lines.extend(f"提示 · {warning}" for warning in result["warnings"])
    if "revision" in result:
        lines.append(f"发布历史 #{result['revision']}")
    return "\n".join(lines)


def _render_refresh(result):
    lines = ["刷新完成" if result["status"] == "complete" else "刷新部分完成"]
    for stage, detail in result["stages"].items():
        label = {"qq": "QQ 快照", "navidrome": "Navidrome 曲库", "listening": "监听事件"}[stage]
        state = {"complete": "完成", "failed": "失败", "skipped": "跳过"}[detail["state"]]
        lines.append(f"{label} · {state}")
        for field, caption in (
            ("imported", "新导入"), ("unchanged", "已导入"), ("available", "可用"), ("marked_missing", "新标为缺失"),
        ):
            if field in detail:
                lines.append(f"  {caption} {detail[field]}")
        if message := detail.get("error") or detail.get("reason"):
            lines.append(f"  {message}")
    lines.extend(_render_roster(roster) for roster in result["playlists"])
    lines.extend(result["warnings"])
    return "\n".join(lines)


def _render_history(result):
    if not result["history"]:
        return f"{result['name']} · 暂无已核验发布历史"
    return "\n".join([result["name"]] + [
        f"#{row['revision']} · {row['recorded_at']} · {row['count']} 首"
        for row in result["history"]
    ])


def register(subparsers):
    """Register the end-to-end workflow commands with the root CLI."""
    def command(name, label, handler, renderer):
        parser = subparsers.add_parser(name, help=label, description=label)
        parser.set_defaults(handler=handler, renderer=renderer)
        return parser

    refresh = command("refresh", "更新本地曲库与监听记录，预览或更新指定歌单", _refresh_command, _render_refresh)
    refresh.add_argument("--qq-dir", type=Path, metavar="PATH", help="导入现有 QQ 快照集")
    group = refresh.add_mutually_exclusive_group()
    group.add_argument("--name", metavar="NAME", help="运行一个已保存规则")
    group.add_argument("--all", action="store_true", help="运行所有已保存规则")
    refresh.add_argument("--apply", action="store_true", help="将通过检查的曲目发布到 Navidrome")
    refresh.add_argument("--playable", action="store_true", help="按规则只从可播放曲目选歌")

    curate = command("curate", "预览或发布选曲顺序和理由", _curate_command, _render_roster)
    curate.add_argument("name", metavar="NAME", help="歌单名称，省略选曲来源时也是已保存规则名称")
    group = curate.add_mutually_exclusive_group()
    group.add_argument("--text", metavar="TEXT", help="按支持的中文句式选歌")
    group.add_argument("--spec", type=Path, metavar="PATH", help="按 JSON 规则选歌")
    group.add_argument("--selection", type=Path, metavar="PATH", help="按 JSON 中的曲目键和理由顺序选歌")
    curate.add_argument("--apply", action="store_true", help="发布到 Navidrome 并回读核验")
    curate.add_argument("--playable", action="store_true", help="按规则只从可播放曲目选歌")
    curate.add_argument("--scene", metavar="SCENE", help="检查有序选曲的场景负反馈")

    context = command("context", "读取供选曲使用的本地曲库批次", context_command, render_context)
    context.add_argument("--spec", type=Path, metavar="PATH", help="按 JSON 规则筛选候选")
    context.add_argument("--scene", metavar="SCENE", help="读取全局和指定场景的反馈与标签")
    context.add_argument("--offset", type=int, default=0)
    context.add_argument("--limit", type=int, default=30)

    history = command("history", "查看歌单的已核验发布记录", _history_command, _render_history)
    history.add_argument("name", metavar="NAME")
    history.add_argument("--limit", type=int, default=20)

    explain = command("explain", "回顾一次发布的曲目、理由和实际顺序", _explain_command, _render_roster)
    explain.add_argument("name", metavar="NAME")
    explain.add_argument("--revision", type=int, metavar="N")
