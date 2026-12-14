"""Manage private user collections of stable catalog recordings."""

from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import uuid4

from . import catalog, db
from .mix_spec import normalize, require_text

_DETAILS = """
SELECT c.collection_id, c.name, c.description, c.created_at, c.updated_at,
       (SELECT COUNT(*) FROM user_collection_item WHERE collection_id = c.collection_id) AS track_count
FROM user_collection AS c
"""


def _has_collections(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'user_collection'"
    ).fetchone() is not None


def _scope_column(conn):
    if any(row["name"] == "server_key" for row in conn.execute("PRAGMA table_info(user_collection)")):
        return "c.server_key"
    return "''"


def _create_tables(conn):
    legacy = _has_collections(conn) and _scope_column(conn) != "c.server_key"
    if legacy:
        conn.execute("ALTER TABLE user_collection_item RENAME TO user_collection_item_legacy")
        conn.execute("ALTER TABLE user_collection RENAME TO user_collection_legacy")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_collection (
            collection_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            server_key TEXT NOT NULL DEFAULT '',
            name_key TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (server_key, name_key)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_collection_item (
            collection_id TEXT NOT NULL REFERENCES user_collection(collection_id) ON DELETE CASCADE,
            track_key TEXT NOT NULL,
            added_at TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (collection_id, track_key)
        )
    """)

    if legacy:
        conn.execute("""
            INSERT INTO user_collection (collection_id, name, name_key, description, created_at, updated_at)
            SELECT collection_id, name, name_key, description, created_at, updated_at FROM user_collection_legacy
        """)
        conn.execute("""
            INSERT INTO user_collection_item (collection_id, track_key, added_at, note)
            SELECT collection_id, track_key, added_at, note FROM user_collection_item_legacy
        """)
        conn.execute("DROP TABLE user_collection_item_legacy")
        conn.execute("DROP TABLE user_collection_legacy")


def _find(conn, identifier, server_key):
    identifier = require_text(identifier, "收藏夹标识")
    if _has_collections(conn):
        row = conn.execute(_DETAILS + f"""
            WHERE {_scope_column(conn)} = ? AND (c.collection_id = ? OR c.name_key = ?)
            ORDER BY c.collection_id = ? DESC LIMIT 1
        """, (server_key or "", identifier, normalize(identifier), identifier)).fetchone()
        if row is not None:
            return dict(row)
    raise ValueError("找不到收藏夹")


def list_collections(conn, *, server_key=None, tracks=None) -> list[dict]:
    with db.transaction(conn, write=False):
        if not _has_collections(conn):
            return []
        scope = server_key or ""
        folders = [dict(row) for row in conn.execute(
            _DETAILS + f" WHERE {_scope_column(conn)} = ? ORDER BY c.name_key", (scope,),
        )]
        if folders:
            visible = catalog.account_recordings(conn, scope) if tracks is None else tracks
            counts = Counter(
                entry["collection_id"]
                for entries in track_memberships(conn, visible, server_key=scope).values()
                for entry in entries
            )
            for folder in folders:
                folder["track_count"] = counts[folder["collection_id"]]
        return folders


def get(conn, identifier: str, *, server_key=None, tracks=None) -> dict:
    with db.transaction(conn, write=False):
        scope = server_key or ""
        result = _find(conn, identifier, scope)
        visible = catalog.account_recordings(conn, scope) if tracks is None else tracks
        aliases = catalog.recording_aliases(conn, visible.values() if isinstance(visible, Mapping) else visible)
        seen = set()
        items = []
        for row in conn.execute("""
            SELECT track_key, added_at, note FROM user_collection_item
            WHERE collection_id = ? ORDER BY added_at, track_key
        """, (result["collection_id"],)):
            track = aliases.get(row["track_key"])
            if track is not None and track["key"] not in seen:
                seen.add(track["key"])
                items.append(dict(row))
        result["items"] = items
        result["track_count"] = len(items)
        return result


def _check_name(conn, name_key, server_key, *, except_id=""):
    if conn.execute(
        "SELECT 1 FROM user_collection WHERE server_key = ? AND name_key = ? AND collection_id != ?",
        (server_key, name_key, except_id),
    ).fetchone():
        raise ValueError("这个收藏夹名称已存在")


def create(conn, name: str, *, description: str = "", server_key: str = "") -> dict:
    server_key = server_key or ""
    name = require_text(name, "收藏夹名称")
    name_key = normalize(name)
    description = require_text(description, "收藏夹说明", maximum=1000, empty=True)
    now = datetime.now(UTC).isoformat()
    collection_id = "col_" + uuid4().hex[:16]
    with db.transaction(conn):
        _create_tables(conn)
        _check_name(conn, name_key, server_key)
        conn.execute("""
            INSERT INTO user_collection (collection_id, server_key, name, name_key, description, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (collection_id, server_key, name, name_key, description, now, now))
        return get(conn, collection_id, server_key=server_key)


def rename(
    conn, identifier: str, name: str, *, description: str | None = None, server_key: str = "",
) -> dict:
    server_key = server_key or ""
    name = require_text(name, "收藏夹名称")
    name_key = normalize(name)
    if description is not None:
        description = require_text(description, "收藏夹说明", maximum=1000, empty=True)
    with db.transaction(conn):
        current = _find(conn, identifier, server_key)
        collection_id = current["collection_id"]
        _create_tables(conn)
        _check_name(conn, name_key, server_key, except_id=collection_id)
        if description is None:
            description = current["description"]
        if (name, description) != (current["name"], current["description"]):
            conn.execute("""
                UPDATE user_collection SET name = ?, name_key = ?, description = ?, updated_at = ?
                WHERE collection_id = ?
            """, (name, name_key, description, datetime.now(UTC).isoformat(), collection_id))
        return get(conn, collection_id, server_key=server_key)


def delete(conn, identifier: str, *, server_key: str = "") -> dict:
    with db.transaction(conn):
        current = _find(conn, identifier, server_key)
        conn.execute("DELETE FROM user_collection WHERE collection_id = ?", (current["collection_id"],))
    return {"collection_id": current["collection_id"], "name": current["name"], "deleted": True}


def _track(conn, key, server_key):
    key = require_text(key, "曲目标识")
    tracks = catalog.account_recordings(conn, server_key or "")
    aliases = catalog.recording_aliases(conn, tracks)
    track = aliases.get(key)
    if track is None:
        raise ValueError("找不到曲目")
    return track, tuple(alias for alias, row in aliases.items() if row is track)


def _touch(conn, collection_id, now):
    conn.execute("UPDATE user_collection SET updated_at = ? WHERE collection_id = ?", (now, collection_id))


def add_track(conn, identifier: str, key: str, *, note: str = "", server_key: str = "") -> dict:
    note = require_text(note, "备注", maximum=1000, empty=True)
    with db.transaction(conn):
        collection_id = _find(conn, identifier, server_key)["collection_id"]
        track, aliases = _track(conn, key, server_key)
        stored_key = track["nav_key"] or track["key"]
        placeholders = ", ".join("?" for _ in aliases)
        condition = f"collection_id = ? AND track_key IN ({placeholders})"
        params = (collection_id, *aliases)
        matches = conn.execute(f"""
            SELECT track_key, added_at, note FROM user_collection_item WHERE {condition}
            ORDER BY added_at, track_key
        """, params).fetchall()
        now = datetime.now(UTC).isoformat()
        if len(matches) == 1 and matches[0]["note"] == note:
            return {"collection_id": collection_id, "track_key": track["key"], "added": False}
        if matches:
            conn.execute(f"DELETE FROM user_collection_item WHERE {condition}", params)
        conn.execute("""
            INSERT INTO user_collection_item (collection_id, track_key, added_at, note) VALUES (?, ?, ?, ?)
        """, (collection_id, stored_key, matches[0]["added_at"] if matches else now, note))
        _touch(conn, collection_id, now)
    return {"collection_id": collection_id, "track_key": track["key"], "added": not matches}


def remove_track(conn, identifier: str, key: str, *, server_key: str = "") -> dict:
    with db.transaction(conn):
        collection_id = _find(conn, identifier, server_key)["collection_id"]
        track, aliases = _track(conn, key, server_key)
        placeholders = ", ".join("?" for _ in aliases)
        count = conn.execute(f"""
            DELETE FROM user_collection_item WHERE collection_id = ? AND track_key IN ({placeholders})
        """, (collection_id, *aliases)).rowcount
        if count:
            _touch(conn, collection_id, datetime.now(UTC).isoformat())
    return {"collection_id": collection_id, "track_key": track["key"], "removed": bool(count)}


def track_memberships(conn, tracks, *, server_key=None) -> dict[str, list[dict]]:
    with db.transaction(conn, write=False):
        if not _has_collections(conn):
            return {}
        aliases = catalog.recording_aliases(conn, tracks.values() if isinstance(tracks, Mapping) else tracks)
        memberships = {}
        for row in conn.execute(f"""
            SELECT i.track_key, c.collection_id, c.name
            FROM user_collection_item AS i JOIN user_collection AS c USING (collection_id)
            WHERE {_scope_column(conn)} = ?
            ORDER BY c.name_key
        """, (server_key or "",)):
            if (track := aliases.get(row["track_key"])) is not None:
                memberships.setdefault(track["key"], {})[row["collection_id"]] = row["name"]
    return {
        key: [{"collection_id": collection_id, "name": name} for collection_id, name in entries.items()]
        for key, entries in memberships.items()
    }


def _change_track(args, conn):
    server_key = args.server_key or ""
    if args.collection_command == "add":
        return add_track(conn, args.identifier, args.key, note=args.note, server_key=server_key)
    return remove_track(conn, args.identifier, args.key, server_key=server_key)


def _render_list(rows):
    return "\n".join(f"{row['name']}  {row['collection_id']}  {row['track_count']} 首" for row in rows) or "暂无收藏夹"


def _render_collection(row):
    lines = [_render_list([row])]
    if row["description"]:
        lines.append(row["description"])
    lines.extend(
        f"{item['track_key']}  {item['note']}".rstrip() for item in row["items"]
    )
    return "\n".join(lines)


def register(subparsers) -> None:
    group = subparsers.add_parser("collection", help="管理个人收藏夹")
    commands = group.add_subparsers(dest="collection_command", required=True)
    commands.add_parser("list", help="列出收藏夹").set_defaults(
        handler=lambda args, conn: list_collections(conn, server_key=args.server_key), renderer=_render_list,
    )
    new = commands.add_parser("create", help="创建收藏夹")
    new.add_argument("name", metavar="名称")
    new.add_argument("--description", default="", help="收藏夹说明")
    new.set_defaults(
        handler=lambda args, conn: create(
            conn, args.name, description=args.description, server_key=args.server_key or "",
        ),
        renderer=_render_collection,
    )
    edit = commands.add_parser("rename", help="重命名收藏夹")
    edit.add_argument("identifier", metavar="收藏夹")
    edit.add_argument("name", metavar="新名称")
    edit.add_argument("--description", help="收藏夹说明")
    edit.set_defaults(
        handler=lambda args, conn: rename(
            conn, args.identifier, args.name, description=args.description, server_key=args.server_key or "",
        ),
        renderer=_render_collection,
    )
    show = commands.add_parser("show", help="查看收藏夹内容")
    show.add_argument("identifier", metavar="收藏夹")
    show.set_defaults(handler=lambda args, conn: get(conn, args.identifier, server_key=args.server_key), renderer=_render_collection)
    remove = commands.add_parser("delete", help="删除收藏夹")
    remove.add_argument("identifier", metavar="收藏夹")
    remove.set_defaults(
        handler=lambda args, conn: delete(conn, args.identifier, server_key=args.server_key or ""),
        renderer=lambda row: f"已删除收藏夹 {row['name']}",
    )
    add_track_command = commands.add_parser("add", help="添加曲目到收藏夹")
    add_track_command.add_argument("identifier", metavar="收藏夹")
    add_track_command.add_argument("key", metavar="曲目标识")
    add_track_command.add_argument("--note", default="", help="曲目备注")
    add_track_command.set_defaults(
        handler=_change_track,
        renderer=lambda row: "已添加曲目" if row["added"] else "曲目已在收藏夹中",
    )
    remove_track_command = commands.add_parser("remove", help="从收藏夹移除曲目")
    remove_track_command.add_argument("identifier", metavar="收藏夹")
    remove_track_command.add_argument("key", metavar="曲目标识")
    remove_track_command.set_defaults(
        handler=_change_track,
        renderer=lambda row: "已移除曲目" if row["removed"] else "收藏夹中没有此曲目",
    )
