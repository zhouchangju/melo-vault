"""Durable relay sessions, playback positions, and Navidrome playback occurrences."""

import json
import time
from collections import Counter
from dataclasses import dataclass, field

from . import db

_MAX_INTEGER = 2**53 - 1
_MAX_QUEUE = 500


class RequestError(ValueError):
    def __init__(self, status, message, **fields):
        super().__init__(message)
        self.status = status
        self.payload = {"error": message, **fields}


def text(body, key, maximum, *, default=None, empty=False):
    value = body.get(key, default)
    if (
        not isinstance(value, str)
        or len(value) > maximum
        or (not empty and not value.strip())
        or any(0xD800 <= ord(char) <= 0xDFFF for char in value)
    ):
        raise RequestError(400, "请求文字字段无效")
    return value


def integer(body, key, minimum=0, maximum=_MAX_INTEGER, *, default=None):
    value = body.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise RequestError(400, "请求数字字段无效")
    return value


def boolean(body, key, *, default=None):
    value = body.get(key, default)
    if type(value) is not bool:
        raise RequestError(400, "请求布尔字段无效")
    return value


def _queue_keys(values):
    if not isinstance(values, list) or not 1 <= len(values) <= _MAX_QUEUE:
        raise RequestError(400, "播放队列为空或过长")
    return tuple(text({"key": key}, "key", 256) for key in values)


@dataclass
class Playback:
    epoch: int = 0
    owner: str = ""
    label: str = ""
    index: int = 0
    position_ms: int = 0
    playing: bool = False
    items: list[dict] = field(default_factory=list)
    repeat: str = "off"
    shuffle: bool = False
    seq: int = 0
    reported_id: str = ""
    reported_playing: bool = False
    source_order: list[str] = field(default_factory=list)

    def public(self):
        return {
            "epoch": self.epoch, "owner": self.owner, "label": self.label,
            "index": self.index, "position_ms": self.position_ms, "playing": self.playing,
            "items": self.items, "repeat": self.repeat, "shuffle": self.shuffle,
        }


def initialize(conn):
    with db.transaction(conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS relay_session (
                token_hash TEXT PRIMARY KEY,
                account TEXT NOT NULL,
                host TEXT NOT NULL,
                credential_fingerprint TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS relay_playback (
                account TEXT PRIMARY KEY,
                data TEXT NOT NULL
            )
        """)


def create_session(conn, token_hash, account, host, credential_fingerprint, *, previous_hash="", limit=128):
    with db.transaction(conn):
        if previous_hash:
            delete_session(conn, previous_hash, account, host)
        count = conn.execute("SELECT COUNT(*) FROM relay_session").fetchone()[0]
        if count >= limit:
            conn.execute("""
                DELETE FROM relay_session WHERE rowid IN (
                    SELECT rowid FROM relay_session ORDER BY last_seen, rowid LIMIT ?
                )
            """, (count - limit + 1,))
        now = time.time_ns()
        conn.execute("""
            INSERT INTO relay_session (token_hash, account, host, credential_fingerprint, created_at, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (token_hash, account, host, credential_fingerprint, now, now))


def has_session(conn, token_hash, account, host, credential_fingerprint):
    return conn.execute("""
        SELECT 1 FROM relay_session
        WHERE token_hash = ? AND account = ? AND host = ? AND credential_fingerprint = ?
    """, (token_hash, account, host, credential_fingerprint)).fetchone() is not None


def touch_session(conn, token_hash, account, host, credential_fingerprint):
    with db.transaction(conn):
        cursor = conn.execute("""
            UPDATE relay_session SET last_seen = ?
            WHERE token_hash = ? AND account = ? AND host = ? AND credential_fingerprint = ?
        """, (time.time_ns(), token_hash, account, host, credential_fingerprint))
        return cursor.rowcount > 0


def delete_session(conn, token_hash, account, host):
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM relay_session WHERE token_hash = ? AND account = ? AND host = ?",
            (token_hash, account, host),
        )


def clear_sessions(conn, *, keep_fingerprint=None):
    with db.transaction(conn):
        if keep_fingerprint is None:
            conn.execute("DELETE FROM relay_session")
        else:
            conn.execute("DELETE FROM relay_session WHERE credential_fingerprint != ?", (keep_fingerprint,))


def read(conn, account):
    row = conn.execute("SELECT data FROM relay_playback WHERE account = ?", (account,)).fetchone()
    return Playback(**json.loads(row["data"])) if row else Playback()


@dataclass(frozen=True)
class Transport:
    action: str
    device: str
    label: str
    epoch: int
    keys: tuple[str, ...] = ()
    index: int = 0
    position_ms: int = 0
    playing: bool = False
    repeat: str = "off"
    shuffle: bool = False
    seq: int = 0
    ended: bool = False
    source_order: tuple[str, ...] = ()

    @classmethod
    def parse(cls, body):
        action = text(body, "action", 16)
        if action not in ("load", "claim", "update", "reorder"):
            raise RequestError(400, "播放操作无效")
        ended = boolean(body, "ended", default=False)
        if ended and (action != "update" or boolean(body, "playing")):
            raise RequestError(400, "播放结束时不能同时标记为播放中")
        common = (
            action, text(body, "device", 128), text(body, "label", 80, empty=True),
            integer(body, "epoch"),
        )
        if action == "claim":
            return cls(*common)
        keys = _queue_keys(body.get("keys")) if action in ("load", "reorder") else ()
        seq = integer(body, "seq", 1) if action in ("update", "reorder") else 0
        shuffle = boolean(body, "shuffle")
        if action == "reorder":
            return cls(*common, keys, integer(body, "index"), shuffle=shuffle, seq=seq)
        source_order = ()
        if action == "load" and "source_order" in body:
            source_order = _queue_keys(body["source_order"])
            if not shuffle or Counter(source_order) != Counter(keys):
                raise RequestError(400, "原顺序必须与随机播放队列包含相同曲目")
        repeat = text(body, "repeat", 3)
        if repeat not in ("off", "one", "all"):
            raise RequestError(400, "循环方式无效")
        return cls(
            *common, keys, integer(body, "index"), integer(body, "position_ms"),
            boolean(body, "playing"), repeat, shuffle, seq, ended, source_order,
        )


def _playable(track):
    if track is None:
        raise RequestError(422, "队列包含无法播放的曲目")
    return track


def _restore_order(source_order, prefix):
    consumed = Counter(prefix)
    order = list(prefix)
    for key in source_order:
        if consumed[key]:
            consumed[key] -= 1
        else:
            order.append(key)
    return order


def _apply(playback, request, make_lookup):
    if request.epoch != playback.epoch or (
        request.action in ("update", "reorder")
        and (request.device != playback.owner or request.seq <= playback.seq)
    ):
        raise RequestError(409, "播放已转移", state=playback.public())

    lookup = make_lookup({item["nav_id"] for item in playback.items})
    resolved = [lookup(item["key"], item["nav_id"]) for item in playback.items]
    if playback.reported_id:
        current = resolved[playback.index]
        playback.reported_id = current["nav_id"] if current else ""
        if not current:
            playback.reported_playing = False
    items = [
        item | {"nav_id": track["nav_id"]} if track else item
        for item, track in zip(playback.items, resolved)
    ]

    if request.action == "claim":
        if not playback.items:
            raise RequestError(422, "当前没有可接力的队列")
        _playable(resolved[playback.index])
        playback.items = items
        playback.epoch += 1
        playback.owner, playback.label = request.device, request.label
        playback.seq, playback.playing = 0, True
        return []

    if request.action == "reorder":
        keys = tuple(item["key"] for item in items)
        after_current = playback.index + 1
        if (
            not items or request.index != playback.index
            or request.keys[:after_current] != keys[:after_current]
            or Counter(request.keys[after_current:]) != Counter(keys[after_current:])
        ):
            raise RequestError(409, "重排必须保留当前曲目和队列内容", state=playback.public())
        _playable(resolved[playback.index])
        order = request.keys
        if request.shuffle and not playback.shuffle:
            playback.source_order = list(keys)
        elif not request.shuffle and playback.source_order:
            order = _restore_order(playback.source_order, keys[:after_current])
            playback.source_order = []
        by_key = {item["key"]: item for item in items}
        playback.items = [by_key[key] for key in order]
        playback.shuffle, playback.seq = request.shuffle, request.seq
        return []

    if request.action == "load":
        items = [_playable(lookup(key)) for key in request.keys]
        playback.source_order = list(request.source_order)
    elif not request.shuffle:
        playback.source_order = []
    if request.index >= len(items):
        raise RequestError(422, "播放位置超出队列")
    if request.ended and request.index != playback.index:
        raise RequestError(409, "结束事件与当前曲目不符", state=playback.public())

    events = []
    previous_position = playback.position_ms
    changed = request.action == "load" or request.index != playback.index
    if changed and playback.reported_id:
        events.append((playback.reported_id, "stopped", previous_position))
        playback.reported_id = ""
        playback.reported_playing = False

    playback.items = items
    playback.index, playback.position_ms = request.index, request.position_ms
    playback.playing, playback.repeat, playback.shuffle = request.playing, request.repeat, request.shuffle
    playback.label = request.label

    if request.action == "load":
        playback.epoch += 1
        playback.owner, playback.seq = request.device, 0
        return events

    playback.seq = request.seq
    if request.playing:
        nav_id = _playable(resolved[request.index])["nav_id"]
        if not playback.reported_id:
            events.append((nav_id, "starting", request.position_ms))
        playback.reported_id, playback.reported_playing = nav_id, True
        events.append((nav_id, "playing", request.position_ms))
    elif request.ended and playback.reported_id:
        events.append((playback.reported_id, "stopped", request.position_ms))
        playback.reported_id = ""
        playback.reported_playing = False
    elif playback.reported_playing:
        events.append((playback.reported_id, "paused", request.position_ms))
        playback.reported_playing = False
    return events


def apply(conn, account, request, make_lookup):
    with db.transaction(conn):
        playback = read(conn, account)
        events = _apply(playback, request, make_lookup)
        conn.execute("""
            INSERT INTO relay_playback (account, data) VALUES (?, ?)
            ON CONFLICT(account) DO UPDATE SET data=excluded.data
        """, (account, json.dumps(vars(playback), ensure_ascii=False, allow_nan=False)))
    return playback.public(), events
