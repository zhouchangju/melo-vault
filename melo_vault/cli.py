"""Command-line entry point for Melo Vault."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from . import catalog, db, nav_transport

_STAT_LABELS = {
    "tracks": "曲目",
    "qq_only": "仅 QQ",
    "navidrome_only": "仅 Navidrome",
    "linked": "已关联",
    "snapshots": "QQ 快照",
    "current_lists": "当前歌单",
    "list_observations": "歌单历史记录",
}
_MATCH_LABELS = {
    "auto": "自动关联",
    "confirm": "人工确认",
    "reject": "人工拒绝",
    "unlink": "人工解绑",
    "review": "待确认",
    "unmatched": "未匹配",
    "exact_title_artists_album": "歌名、歌手和专辑一致",
    "missing": "曲目当前缺失",
    "title_version_differs": "歌名中的版本不同",
    "missing_album": "专辑信息缺失",
    "album_version_differs": "专辑或版本不同",
    "manual_confirm": "已人工确认版本",
    "review_candidates": "需要核对候选版本",
    "no_available_candidate": "没有可用候选",
}
_SOURCE_LABELS = {"qq": "QQ", "navidrome": "Navidrome", "linked": "QQ 与 Navidrome"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "错误：命令或参数无效，请查看 --help。\n")


def _command(subparsers, name, help_text, handler, renderer=None):
    parser = subparsers.add_parser(name, help=help_text, description=help_text)
    parser.set_defaults(handler=handler, renderer=renderer)
    return parser


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)


def _write_export(path: Path, payload: dict) -> None:
    path = path.expanduser()
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".melo-export-", delete=False
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(_json(payload) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temp_path, path)
    except FileExistsError:
        raise catalog.CatalogError("导出目标已存在") from None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _export(args, conn):
    payload = catalog.export_catalog(conn)
    if args.path is None:
        return payload
    _write_export(args.path, payload)
    return {"exported": len(payload["tracks"])}


def _render_export(result):
    return f"已导出 {result['exported']} 首曲目" if "exported" in result else _json(result)


def _render_lists(rows):
    return "\n".join(
        f"{row['snapshot_at']}  {row['name']} [{row['playlist_id']}]  "
        f"{row['song_count']} 首  {'当前' if row['current'] else '历史'}"
        + ("  我喜欢" if row["liked"] else "")
        for row in rows
    ) or "暂无歌单"


def _track_line(row):
    artists = "、".join(row["artists"]) or "歌手未知"
    album = row["album"] or "专辑未知"
    return f"{row['title']} / {artists} / {album}  [{row['key']}]"


def _candidate_lines(match):
    lines = []
    for option in match["candidates"]:
        line = f"  {_track_line(option | {'key': option['nav_key']})}"
        notes = [_MATCH_LABELS[option["reason"]]]
        if option["linked_elsewhere"]:
            notes.append("已关联其他 QQ 曲目")
        if option["decision"]:
            notes.append(_MATCH_LABELS[option["decision"]])
        lines.append(f"{line}  {'、'.join(notes)}")
    return lines


def _render_matches(rows):
    lines = []
    for row in rows:
        lines.append(f"{_track_line(row)}  {_MATCH_LABELS[row['status']]}")
        lines.extend(_candidate_lines(row))
    return "\n".join(lines) or "暂无 QQ 曲目"


def _render_show(track):
    lines = [_track_line(track), f"来源  {_SOURCE_LABELS[track['source']]}"]
    match = track["match"]
    if match:
        lines.append(f"{_MATCH_LABELS[match['status']]}  {_MATCH_LABELS[match['reason']]}")
        lines.extend(_candidate_lines(match))
    if track["memberships"]["history"]:
        lines.extend(["歌单归属", _render_lists(track["memberships"]["history"])])
    if len(track["qq_observations"]) > 1:
        lines.append("QQ 曲目版本")
        lines.extend(
            f"{row['snapshot_at']}  {_track_line(row | {'key': row['snapshot_id']})}"
            for row in track["qq_observations"]
        )
    for event in track["match_history"]:
        label = "录音信息已变，撤销自动匹配" if event["reason"] == "metadata_changed" else _MATCH_LABELS[event["action"]]
        lines.append(f"{event['recorded_at']}  {label}  {event['nav_key']}")
    return "\n".join(lines)


def register(subparsers) -> None:
    """Register the catalog commands on the root command parser."""
    _command(subparsers, "init", "初始化曲库", lambda args, conn: {"initialized": True},
             lambda result: "曲库已初始化")
    _command(
        subparsers, "import-qq", "导入 QQ 快照",
        lambda args, conn: catalog.import_qq(conn, args.path.expanduser()),
        lambda result: f"导入 {result['imported']} 份，重复 {result['unchanged']} 份",
    ).add_argument("path", type=Path, metavar="PATH")
    _command(
        subparsers, "stats", "查看曲库统计", lambda args, conn: catalog.stats(conn),
        lambda result: "\n".join(f"{label}  {result[key]}" for key, label in _STAT_LABELS.items()),
    )
    _command(
        subparsers, "lists", "查看 QQ 歌单",
        lambda args, conn: catalog.lists(conn, history=args.history), _render_lists,
    ).add_argument("--history", action="store_true", help="显示历次快照中的歌单")
    _command(
        subparsers, "search", "按歌名、歌手或专辑搜索",
        lambda args, conn: catalog.search(conn, args.query),
        lambda rows: "\n".join(_track_line(row) for row in rows) or "没有找到曲目",
    ).add_argument("query", metavar="QUERY")
    _command(
        subparsers, "show", "查看曲目版本、歌单及匹配历史",
        lambda args, conn: catalog.show(conn, args.key), _render_show,
    ).add_argument("key", metavar="KEY")

    match = subparsers.add_parser("match", help="查看或处理版本匹配")
    match_commands = match.add_subparsers(dest="action", required=True)
    _command(match_commands, "report", "查看匹配及候选",
             lambda args, conn: catalog.match_report(conn), _render_matches)
    for action, label in (("confirm", "确认关联"), ("reject", "拒绝关联"), ("unlink", "解除关联")):
        decision = _command(
            match_commands, action, label,
            lambda args, conn: catalog.set_match(conn, args.action, args.qq_mid, args.nav_key),
            lambda result: (
                f"{_MATCH_LABELS[result['action']]}  {result['qq_mid']}  {result['nav_key']}"
                if result["changed"] else "此前已记录这一操作"
            ),
        )
        decision.add_argument("qq_mid", metavar="QQ_MID")
        decision.add_argument("nav_key", metavar="NAV_KEY")

    group = subparsers.add_parser("catalog", help="导出曲库")
    commands = group.add_subparsers(required=True)
    _command(commands, "export", "导出本地 JSON", _export, _render_export).add_argument(
        "path", nargs="?", type=Path, metavar="PATH", help="省略时输出到终端",
    )


def main(argv: list[str] | None = None) -> int:
    from . import (
        collections,
        flow,
        listening,
        lyric_align,
        lyric_sources,
        mixes,
        navidrome,
        organize,
        relay,
        runtime,
    )

    try:
        parser = Parser(prog="melo", description="Melo Vault 个人音乐曲库")
        parser.add_argument("--home", type=Path, metavar="PATH", help="曲库数据目录")
        parser.add_argument("--json", action="store_true", help="以 JSON 输出")
        commands = parser.add_subparsers(dest="command", required=True)
        register(commands)
        for module in (navidrome, mixes, listening, runtime, flow, relay, organize, collections):
            module.register(commands)
        lyrics = commands.add_parser("lyrics", help="抓取、检查或对齐本地歌词")
        lyrics_commands = lyrics.add_subparsers(required=True)
        lyric_sources.register(lyrics_commands)
        lyric_align.register(lyrics_commands)
        args = parser.parse_args(argv)

        home = args.home or Path(os.environ.get("MELO_HOME") or "~/.melo-vault")
        try:
            args.home = Path(os.path.abspath(home.expanduser()))
        except RuntimeError:
            raise ValueError("无法展开曲库数据目录。") from None
        if getattr(args, "requires_db", True):
            with closing(db.connect(args.home)) as conn:
                catch_up = args.command in ("mix", "mixes", "context", "curate")
                if catch_up or args.command in ("collection", "classify", "feedback", "annotate", "annotations"):
                    account = nav_transport.configured_account(args.home)
                    args.server_key = account.server_key if account else None
                    if catch_up and account:
                        listening.catch_up(conn, args.home, account)
                result = args.handler(args, conn)
        else:
            result = args.handler(args, None)
        renderer = getattr(args, "renderer", None)
        print(_json(result) if args.json or renderer is None else renderer(result), flush=True)
    except BrokenPipeError:
        if sys.stdout is sys.__stdout__:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        return 1
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError:
        print("错误：无法读取或写入本地文件。", file=sys.stderr)
        return 1
    except sqlite3.Error:
        print("错误：无法读取或写入曲库数据库。", file=sys.stderr)
        return 1
    return 0
