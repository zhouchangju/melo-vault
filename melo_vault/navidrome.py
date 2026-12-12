"""Navidrome catalog, private playlist publication, and indexed saved queues."""

import fcntl
import json
import os
import sqlite3
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from . import catalog, db
from .nav_transport import (
    Client,
    NavidromeError,
    _check_private,
    clean_text,
    username_key,
)

_PAGE_SIZE = 300
_MAX_PAGES = 10_000
_CENSUS_DDL = """
CREATE TABLE IF NOT EXISTS nav_census (
    server_key TEXT PRIMARY KEY,
    song_count INTEGER NOT NULL,
    last_scan TEXT
)
"""
_RECEIPT_DDL = """
CREATE TABLE IF NOT EXISTS nav_publish_receipt (
    server_key TEXT NOT NULL,
    name_key TEXT NOT NULL,
    name TEXT NOT NULL,
    playlist_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'verified', 'uncertain')),
    ids TEXT NOT NULL,
    PRIMARY KEY (server_key, name_key),
    UNIQUE (server_key, playlist_id),
    CHECK (state != 'verified' OR playlist_id IS NOT NULL)
)
"""


def _invalid():
    return NavidromeError("Navidrome 响应结构无效")


def _object(payload: dict, key: str) -> dict:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise _invalid()
    return value


def _rows(payload: dict, key: str) -> list[dict]:
    rows = payload.get(key, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise _invalid()
    return rows


def _song_id(row: dict) -> str:
    value = row.get("id")
    if not clean_text(value) or row.get("isDir", False) is not False:
        raise _invalid()
    return value


def _nonnegative(value) -> bool:
    return type(value) is int and 0 <= value <= 2**63 - 1


def _scan_snapshot(client: Client) -> tuple[int, str | None]:
    scan = _object(client.call("getScanStatus"), "scanStatus")
    last_scan = scan.get("lastScan")
    if (type(scan.get("scanning")) is not bool or not _nonnegative(scan.get("count"))
            or (last_scan is not None and not clean_text(last_scan))):
        raise _invalid()
    if scan["scanning"] or scan.get("error"):
        raise NavidromeError("Navidrome 扫描中或上次扫描失败，无法确认完整曲库")
    return scan["count"], last_scan


def _census(client: Client, expected: int) -> Iterator[dict]:
    seen = set()
    for _ in range(_MAX_PAGES):
        response = client.call(
            "search3", query="", artistCount=0, albumCount=0,
            songCount=_PAGE_SIZE, songOffset=len(seen),
        )
        page = _rows(_object(response, "searchResult3"), "song")
        if not page:
            if len(seen) != expected:
                raise NavidromeError("Navidrome 搜索曲目数与扫描计数不同，无法确认完整曲库")
            return
        if len(page) > _PAGE_SIZE:
            raise _invalid()
        for row in page:
            track_id = _song_id(row)
            if track_id in seen:
                raise NavidromeError("Navidrome 搜索分页返回重复曲目，曲库未更新")
            if row.get("missing", False) is not False or not clean_text(row.get("title")):
                raise _invalid()
            seen.add(track_id)
            if len(seen) > expected:
                raise NavidromeError("Navidrome 搜索结果超过扫描计数，曲库未更新")
            yield row
    raise NavidromeError("Navidrome 搜索分页超过限制，曲库未更新")


def sync(conn: sqlite3.Connection, client: Client) -> dict:
    """Check a complete census before changing catalog availability."""
    with db.transaction(conn):
        known = list(conn.execute("SELECT nav_key, server_key, nav_id, title, missing FROM nav_track"))
        if any(row["server_key"] != client.server_key for row in known):
            raise NavidromeError("当前曲库属于另一个 Navidrome 服务或账号")
        start = _scan_snapshot(client)
        first = [row["id"] for row in _census(client, start[0])]
        second = {row["id"]: row for row in _census(client, start[0])}
        if first != list(second) or start != _scan_snapshot(client):
            raise NavidromeError("Navidrome 曲库在同步期间发生变化")
        absent = [
            {"id": row["nav_id"], "title": row["title"], "missing": True}
            for row in known if not row["missing"] and row["nav_id"] not in second
        ]
        result = catalog.sync_tracks(conn, client.server_key, list(second.values()) + absent, complete=True)
        conn.execute(_CENSUS_DDL)
        conn.execute(
            "INSERT OR REPLACE INTO nav_census (server_key, song_count, last_scan) VALUES (?, ?, ?)",
            (client.server_key, *start),
        )
        available = {row[0] for row in conn.execute("SELECT nav_key FROM nav_track WHERE missing = 0")}
        marked_missing = sum(not row["missing"] and row["nav_key"] not in available for row in known)
    return result | {"available": len(available), "marked_missing": marked_missing,
                     "server_key": client.server_key}


def _song_summary(row: dict) -> dict:
    result = {"id": _song_id(row)}
    for key in ("title", "artist", "album"):
        if clean_text(row.get(key)):
            result[key] = row[key]
    if _nonnegative(row.get("duration")):
        result["duration"] = row["duration"]
    return result


def now_playing(client: Client) -> dict:
    """Return current playback reports for the configured user."""
    rows = _rows(_object(client.call("getNowPlaying"), "nowPlaying"), "entry")
    entries = []
    for row in rows:
        if not _same_user(row.get("username"), client):
            continue
        entry = _song_summary(row)
        for key in ("playerName", "state"):
            if clean_text(row.get(key)):
                entry[key] = row[key]
        for key in ("minutesAgo", "playerId", "positionMs"):
            if _nonnegative(row.get(key)):
                entry[key] = row[key]
        entries.append(entry)
    return {"entries": entries, "count": len(entries)}


def _same_user(value, client: Client) -> bool:
    return clean_text(value) and username_key(value) == username_key(client.username)


def _resolve(conn, client, keys, *, playlist: bool) -> tuple[list[dict], list[dict]]:
    if not isinstance(keys, Sequence) or isinstance(keys, (str, bytes)) or not keys:
        raise NavidromeError("需要至少一个曲库键")
    rows = {}
    for row in catalog.tracks(conn):
        rows[row["key"]] = row
        if row["nav_key"] is not None:
            rows[row["nav_key"]] = row
    items, skipped, seen = [], [], set()
    for key in keys:
        if not clean_text(key) or not key.startswith(("qq:", "nav:")) or key not in rows:
            raise NavidromeError("请提供曲库中的稳定曲目键")
        row = rows[key]
        track_id = row["nav_id"]
        if track_id is not None and row["server_key"] != client.server_key:
            raise NavidromeError("曲目仍关联到另一个 Navidrome 服务或账号")
        item = {"key": key, "title": row["title"], "artists": row["artists"],
                "album": row["album"], "nav_id": track_id}
        if row["missing"] or track_id is None:
            if not playlist:
                raise NavidromeError("队列包含当前没有音源的曲目")
            skipped.append(item | {"reason": "missing"})
        elif playlist and track_id in seen:
            skipped.append(item | {"reason": "duplicate"})
        else:
            items.append(item)
            seen.add(track_id)
    if not items:
        raise NavidromeError("没有可播放的曲目，未写入 Navidrome")
    return items, skipped


def _playable_id(song: dict) -> str:
    if (song.get("missing", False) is not False or song.get("isVideo", False) is not False
            or song.get("type", "music") != "music"):
        raise NavidromeError("Navidrome 曲目无法播放，请重新同步")
    return _song_id(song)


def _check_recording(song, expected, *, historical=False) -> None:
    try:
        matches = catalog.publication_identity_matches(expected, song, historical=historical)
    except catalog.CatalogError:
        raise _invalid() from None
    if not matches:
        raise NavidromeError("Navidrome 录音与曲库版本不同，请重新同步")


def _get_song(client, track_id, expected=None, *, allow_retired=False) -> dict | None:
    try:
        song = _object(client.call("getSong", id=track_id), "song")
    except NavidromeError as error:
        if error.code != 70:
            raise
        if allow_retired:
            return None
        raise NavidromeError("Navidrome 曲目已不可用，请重新同步") from None
    if _playable_id(song) != track_id:
        raise _invalid()
    if expected is not None:
        _check_recording(song, expected, historical=track_id != expected["nav_id"])
    return song


def _preflight(client: Client, ids: Sequence[str], recordings=None) -> dict[str, dict]:
    return {
        track_id: _get_song(client, track_id, recordings[track_id] if recordings is not None else None)
        for track_id in dict.fromkeys(ids)
    }


def _check_census(conn, client) -> None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nav_census'"
    ).fetchone():
        return
    row = conn.execute(
        "SELECT song_count, last_scan FROM nav_census WHERE server_key = ?",
        (client.server_key,),
    ).fetchone()
    if row is None or tuple(row) != _scan_snapshot(client):
        raise NavidromeError("Navidrome 曲库扫描状态已变，请重新同步")


def _dedupe_recordings(items, skipped, songs) -> list[dict]:
    seen = set()
    unique = []
    for item in items:
        mbid = songs[item["nav_id"]].get("musicBrainzId")
        try:
            recording = UUID(mbid) if isinstance(mbid, str) else None
        except ValueError:
            recording = None
        if recording is not None and recording in seen:
            skipped.append(item | {"reason": "duplicate"})
            continue
        if recording is not None:
            seen.add(recording)
        unique.append(item)
    return unique


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold().strip()


@dataclass(frozen=True)
class _Receipt:
    name: str
    playlist_id: str | None
    state: str
    ids: tuple[str, ...]


def _receipt(conn, client, key) -> _Receipt | None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nav_publish_receipt'"
    ).fetchone()
    if not exists:
        return None
    row = conn.execute(
        "SELECT name, playlist_id, state, ids FROM nav_publish_receipt "
        "WHERE server_key = ? AND name_key = ?", (client.server_key, key),
    ).fetchone()
    if row is None:
        return None
    try:
        name, playlist_id, state, encoded = row
        ids = json.loads(encoded)
        if (not clean_text(name) or (playlist_id is not None and not clean_text(playlist_id))
                or state not in ("pending", "verified", "uncertain")
                or state == "verified" and playlist_id is None
                or not isinstance(ids, list) or not ids or not all(clean_text(id) for id in ids)):
            raise ValueError
        return _Receipt(name, playlist_id, state, tuple(ids))
    except (ValueError, TypeError):
        raise NavidromeError("本地 Navidrome 发布回执无效") from None


def _save_receipt(conn, client, key, receipt: _Receipt) -> None:
    with db.transaction(conn):
        conn.execute(_RECEIPT_DDL)
        conn.execute(
            """
            INSERT INTO nav_publish_receipt (server_key, name_key, name, playlist_id, state, ids)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(server_key, name_key) DO UPDATE SET
                playlist_id = excluded.playlist_id, state = excluded.state, ids = excluded.ids
            """,
            (client.server_key, key, receipt.name, receipt.playlist_id,
             receipt.state, json.dumps(receipt.ids)),
        )


@contextmanager
def _publication_lock(conn):
    if conn.in_transaction:
        raise NavidromeError("发布需要独立数据库事务以保存回执")
    database = next((filename for _, name, filename in conn.execute("PRAGMA database_list")
                     if name == "main"), "")
    if not database:
        raise NavidromeError("发布需要持久化曲库以保存回执")
    lock = Path(database).with_name(".navidrome-publish.lock")
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError:
        raise NavidromeError("无法打开 Navidrome 发布锁") from None
    try:
        _check_private(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NavidromeError("已有 Navidrome 发布正在运行") from None
        except OSError:
            raise NavidromeError("无法取得 Navidrome 发布锁") from None
        yield
    finally:
        os.close(fd)


def _check_collisions(client, name_key, playlist_id) -> None:
    playlists = _rows(_object(client.call("getPlaylists"), "playlists"), "playlist")
    same_name = []
    for row in playlists:
        if not clean_text(row.get("name")) or not clean_text(row.get("id")):
            raise _invalid()
        if _name_key(row["name"]) == name_key:
            same_name.append(row["id"])
    allowed = [playlist_id] if playlist_id is not None else []
    if same_name != allowed:
        raise NavidromeError("Navidrome 歌单同名、已改名或不可见")


def _playlist_identity(row, client, name, expected_id=None) -> str:
    playlist_id = row.get("id")
    if (not clean_text(playlist_id) or (expected_id is not None and playlist_id != expected_id)
            or row.get("name") != name or not _same_user(row.get("owner"), client)
            or row.get("public", False) is not False or row.get("readonly") is not False
            or row.get("validUntil") is not None):
        raise NavidromeError("Navidrome 歌单必须是本人拥有且可编辑的普通私有歌单")
    return playlist_id


def _playlist_entries(client, name, playlist_id) -> list[dict]:
    row = _object(client.call("getPlaylist", id=playlist_id), "playlist")
    _playlist_identity(row, client, name, playlist_id)
    entries = _rows(row, "entry")
    count = row.get("songCount", len(entries))
    if not _nonnegative(count) or count != len(entries):
        raise NavidromeError("Navidrome 歌单曲目返回不完整")
    return entries


def _verify_receipt(client, name_key, receipt: _Receipt, recordings, *, replacing=False) -> None:
    if receipt.playlist_id is None:
        raise NavidromeError("上次创建结果不确定且没有已确认的歌单 ID，请检查服务器并另用歌单名称")
    if not all(track_id in recordings for track_id in receipt.ids):
        raise NavidromeError("上次发布的歌单仍有曲目缺失或 ID 已复用，未覆盖")
    if replacing:
        _check_live_receipt(client, receipt, recordings, allow_retired=True)
    _check_playlist_recordings(client, name_key, receipt, recordings)
    if not replacing:
        _check_live_receipt(client, receipt, recordings, allow_retired=False)
        if receipt.state != "verified":
            _check_playlist_recordings(client, name_key, receipt, recordings)


def _check_playlist_recordings(client, name_key, receipt, recordings):
    _check_collisions(client, name_key, receipt.playlist_id)
    entries = _playlist_entries(client, receipt.name, receipt.playlist_id)
    if tuple(_playable_id(entry) for entry in entries) != receipt.ids:
        if receipt.state == "verified":
            raise NavidromeError("Navidrome 歌单已被手工修改，未覆盖")
        raise NavidromeError("上次发布结果不确定，歌单与待核验顺序不同，未覆盖")
    for track_id, entry in zip(receipt.ids, entries):
        expected = recordings[track_id]
        _check_recording(entry, expected, historical=track_id != expected["nav_id"])


def _check_live_receipt(client, receipt, recordings, *, allow_retired):
    for track_id in dict.fromkeys(receipt.ids):
        expected = recordings[track_id]
        current_id = expected["nav_id"]
        retired = track_id != current_id
        _get_song(client, track_id, expected, allow_retired=allow_retired and retired)
        if retired:
            _get_song(client, current_id, expected)


def publish(conn: sqlite3.Connection, client: Client, name: str, keys,
            *, apply: bool = False, before_write: Callable[[], None] | None = None) -> dict:
    """Preview or apply a stable-key playlist using a durable receipt."""
    if not clean_text(name) or len(name) > 255 or name != name.strip():
        raise NavidromeError("歌单名称无效")
    key = _name_key(name)
    if not apply:
        return _publish(conn, client, name, key, keys, apply=False)
    with _publication_lock(conn):
        return _publish(conn, client, name, key, keys, apply=True, before_write=before_write)


def _publish(conn, client, name, key, keys, *, apply, before_write=None) -> dict:
    items, skipped = _resolve(conn, client, keys, playlist=True)
    requested = tuple(item["nav_id"] for item in items)
    receipt = _receipt(conn, client, key)
    known_id = receipt.playlist_id if receipt is not None else None
    if receipt is not None and receipt.name != name:
        raise NavidromeError("歌单名称与已保存的发布回执不同")
    recordings = catalog.publication_recordings(
        conn, client.server_key, requested + (receipt.ids if receipt is not None else ()),
    )
    if any(track_id not in recordings or recordings[track_id]["nav_id"] != track_id
           for track_id in requested):
        raise NavidromeError("Navidrome 曲库关联已变，请重新同步")
    _check_census(conn, client)
    songs = _preflight(client, requested, recordings)
    items = _dedupe_recordings(items, skipped, songs)
    ids = tuple(item["nav_id"] for item in items)
    writing = apply and (receipt is None or receipt.state == "verified" and receipt.ids != ids)
    if writing:
        _check_census(conn, client)
        _preflight(client, ids, recordings)
    if receipt is None:
        _check_collisions(client, key, None)
    else:
        if receipt.state != "verified" and apply:
            _save_receipt(conn, client, key, _Receipt(name, known_id, "uncertain", receipt.ids))
        _verify_receipt(client, key, receipt, recordings, replacing=writing)
    result = {
        "name": name, "playlist_id": known_id, "applied": apply, "count": len(ids),
        "ids": list(ids), "items": items, "skipped": skipped, "skipped_count": len(skipped),
        "server_key": client.server_key,
    }
    if not apply:
        return result | {"state": "preview", "changed": False}
    if receipt is not None and receipt.ids == ids:
        reconciled = receipt.state != "verified"
        if reconciled:
            _save_receipt(conn, client, key, _Receipt(name, known_id, "verified", ids))
        return result | {"state": "verified", "changed": False, "reconciled": reconciled}
    if receipt is not None and receipt.state != "verified":
        _save_receipt(conn, client, key, _Receipt(name, known_id, "verified", receipt.ids))
        raise NavidromeError("上次发布已核验，请重新执行以更新歌单")

    _check_census(conn, client)
    with db.transaction(conn):
        current, _ = _resolve(conn, client, keys, playlist=True)
        if tuple(item["nav_id"] for item in current) != requested:
            raise NavidromeError("预检期间音源关联已变，请重新选歌")
        if before_write:
            before_write()
        _save_receipt(conn, client, key, _Receipt(name, known_id, "pending", ids))
    params = {"playlistId": known_id} if known_id is not None else {"name": name}
    try:
        created = _object(client.call("createPlaylist", **params, songId=ids), "playlist")
        known_id = _playlist_identity(created, client, name, expected_id=known_id)
        _save_receipt(conn, client, key, _Receipt(name, known_id, "pending", ids))
        _verify_receipt(client, key, _Receipt(name, known_id, "pending", ids), recordings)
    except (ValueError, sqlite3.Error):
        _save_receipt(conn, client, key, _Receipt(name, known_id, "uncertain", ids))
        raise NavidromeError("Navidrome 写入结果不确定，已保存回执，歌单未获核验") from None
    _save_receipt(conn, client, key, _Receipt(name, known_id, "verified", ids))
    return result | {"playlist_id": known_id, "state": "verified", "changed": True,
                     "reconciled": False}


def get_queue(client: Client) -> dict:
    """Read the saved queue with its zero-based current index."""
    row = _object(client.call("getPlayQueueByIndex"), "playQueueByIndex")
    if not _same_user(row.get("username"), client):
        raise NavidromeError("Navidrome 保存队列属于其他账号")
    items = [_song_summary(item) for item in _rows(row, "entry")]
    index, position = row.get("currentIndex"), row.get("position", 0)
    if (not _nonnegative(position)
            or (items and (not _nonnegative(index) or index >= len(items)))
            or (not items and (index is not None or position != 0))):
        raise _invalid()
    return {"ids": [item["id"] for item in items], "items": items, "index": index,
            "position_ms": position, "count": len(items), "username": row["username"]}


def _queue_shape(ids, index, position_ms) -> list[str]:
    if (not isinstance(ids, Sequence) or isinstance(ids, (str, bytes)) or not ids
            or not all(clean_text(track_id) for track_id in ids)
            or not _nonnegative(index) or index >= len(ids) or not _nonnegative(position_ms)):
        raise NavidromeError("队列需要曲目、有效的从零开始序号和非负毫秒位置")
    return list(ids)


def save_queue(client: Client, ids, index: int, position_ms: int) -> dict:
    """Save a queue and verify its repeated IDs, current index, and position."""
    ids = _queue_shape(ids, index, position_ms)
    _preflight(client, ids)
    try:
        client.call("savePlayQueueByIndex", id=ids, currentIndex=index, position=position_ms)
        result = get_queue(client)
    except ValueError:
        raise NavidromeError("Navidrome 队列写入结果不确定，请读取服务器队列") from None
    if (result["ids"], result["index"], result["position_ms"]) != (ids, index, position_ms):
        raise NavidromeError("Navidrome 队列回读与提交的顺序、序号或位置不同")
    return result


def status(client: Client) -> dict:
    response = client.call("ping")
    result = {"connected": True, "server_key": client.server_key}
    for key in ("version", "serverVersion"):
        value = response.get(key)
        if isinstance(value, str) and value and all(c.isascii() and (c.isalnum() or c in ".+-")
                                                     for c in value) and len(value) < 80:
            result[key] = value
    return result


def _render_roster(result: dict) -> str:
    rows = result.get("items", result.get("entries", []))
    title = f"{len(rows)} 首"
    if "name" in result:
        title += f"  {result['name']}  跳过 {result['skipped_count']} 首"
    if "applied" in result:
        title += "  已应用" if result["applied"] else "  预览"
    if result.get("index") is not None:
        title += f"  当前序号 {result['index']}  位置 {result['position_ms']} 毫秒"
    return "\n".join([title, *(row.get("title", "未知曲目") for row in rows)])


def _queue_command(args, conn):
    client = Client.from_home(args.home)
    items, _ = _resolve(conn, client, args.keys, playlist=False)
    ids = _queue_shape([item["nav_id"] for item in items], args.index, args.position_ms)
    if args.apply:
        return save_queue(client, ids, args.index, args.position_ms) | {"applied": True}
    _preflight(client, ids)
    return {"items": items, "ids": ids, "index": args.index, "position_ms": args.position_ms,
            "count": len(ids), "applied": False}


def _command(group, name, help_text, handler, renderer):
    parser = group.add_parser(name, help=help_text)
    parser.set_defaults(handler=handler, renderer=renderer)
    return parser


def register(subparsers) -> None:
    nav = subparsers.add_parser("nav", help="连接 Navidrome 曲库")
    commands = nav.add_subparsers(required=True)
    _command(commands, "status", "检查 Navidrome 连接",
             lambda args, conn: status(Client.from_home(args.home)),
             lambda result: "已连接 Navidrome")
    _command(commands, "sync", "同步 Navidrome 曲库",
             lambda args, conn: sync(conn, Client.from_home(args.home)),
             lambda result: (f"可播放 {result['available']} 首，"
                             f"新标记缺失 {result['marked_missing']} 首，"
                             f"新关联 {result['auto_linked']} 首"))
    _command(commands, "now", "查看此账号的播放报告",
             lambda args, conn: now_playing(Client.from_home(args.home)), _render_roster)
    publication = _command(
        commands, "publish", "预览或发布私有歌单",
        lambda args, conn: publish(
            conn, Client.from_home(args.home), args.name, args.keys, apply=args.apply,
        ),
        _render_roster,
    )
    publication.add_argument("name", metavar="NAME")
    publication.add_argument("keys", nargs="+", metavar="KEY")
    publication.add_argument("--apply", action="store_true", help="写入并回读核验")

    queue = subparsers.add_parser("queue", help="查看或保存 Navidrome 续听队列")
    commands = queue.add_subparsers(required=True)
    _command(commands, "show", "查看保存的队列",
             lambda args, conn: get_queue(Client.from_home(args.home)), _render_roster)
    save = _command(commands, "save", "预览或保存支持重复曲目的队列", _queue_command,
                    _render_roster)
    save.add_argument("--index", type=int, required=True, help="从零开始的当前曲目序号")
    save.add_argument("--position-ms", type=int, required=True, help="当前曲目的毫秒位置")
    save.add_argument("keys", nargs="+", metavar="KEY")
    save.add_argument("--apply", action="store_true", help="写入并回读核验")
