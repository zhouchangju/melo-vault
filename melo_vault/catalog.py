"""Import music metadata, retain its history, and review recording links."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path

from .db import transaction

_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ACTIVE = ("auto", "confirm")
_ACTIVE_SQL = "action IN ('auto', 'confirm')"
_NAV_ID_HISTORY = """
CREATE TABLE IF NOT EXISTS nav_id_history (
    server_key TEXT NOT NULL,
    nav_id TEXT NOT NULL,
    nav_key TEXT NOT NULL REFERENCES nav_track,
    recycled INTEGER NOT NULL CHECK (recycled IN (0, 1)),
    PRIMARY KEY (server_key, nav_id)
)
"""


MAX_RECORDING_YEAR = 9999
_NAV_RECORDING_YEAR = f"""
CREATE TABLE IF NOT EXISTS nav_recording_year (
    nav_key TEXT PRIMARY KEY NOT NULL REFERENCES nav_track,
    year INTEGER NOT NULL CHECK (typeof(year) = 'integer' AND year BETWEEN 1 AND {MAX_RECORDING_YEAR})
)
"""


class CatalogError(ValueError):
    """Invalid catalog input or a conflicting catalog operation."""


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    account_digest: str
    captured_at: str
    digest: str
    playlists: list[dict]
    songs: list[dict]


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _text(value, field, *, optional=False, limit=None) -> str | None:
    if value is None and optional:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or (limit is not None and len(value) > limit)
        or any(unicodedata.category(char) in ("Cc", "Cs") for char in value)
    ):
        raise CatalogError(f"{field} 需要有效文本")
    return value


def _integer(value, field, *, minimum=0, maximum=2**63 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise CatalogError(f"{field} 需要范围内的整数")
    return value


def _boolean(value, field) -> bool:
    if type(value) is not bool:
        raise CatalogError(f"{field} 需要布尔值")
    return value


def _timestamp(value, field) -> str:
    raw = _text(value, field)
    try:
        if "T" not in raw:
            raise ValueError
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(UTC).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        raise CatalogError(f"{field} 需要带时区的 ISO 8601 时间") from None


def _array(value, field) -> list:
    if not isinstance(value, list):
        raise CatalogError(f"{field} 需要数组")
    return value


def _object(value, required, optional=()) -> None:
    if not isinstance(value, dict) or not set(required) <= value.keys() <= (set(required) | set(optional)):
        raise CatalogError("QQ 快照字段缺失或格式不受支持")


def _json_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise CatalogError("QQ 快照含重复 JSON 字段")
    return obj


def _bad_json_constant(_value):
    raise CatalogError("QQ 快照含无效 JSON 数值")


def _load_snapshot(path: Path, *, expected_id: str | None) -> Snapshot:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise CatalogError("快照必须是普通 JSON 文件")
            raw = json.load(
                handle, object_pairs_hook=_json_object, parse_constant=_bad_json_constant
            )
    except CatalogError:
        raise
    except (OSError, ValueError, RecursionError):
        raise CatalogError("无法读取 QQ 快照 JSON") from None

    _object(raw, ("snapshot_id", "account_id", "created_at", "playlists", "songs"))
    snapshot_id = _text(raw["snapshot_id"], "snapshot_id")
    if not _SAFE_ID.fullmatch(snapshot_id) or (
        expected_id is not None and snapshot_id != expected_id
    ):
        raise CatalogError("快照 ID 无效或与目录名不符")
    account = _text(raw["account_id"], "account_id")
    captured_at = _timestamp(raw["created_at"], "created_at")

    playlists = {}
    for row in _array(raw["playlists"], "playlists"):
        _object(row, ("playlist_id", "dirid", "name", "owner_id", "liked", "song_count"))
        playlist_id = _text(row["playlist_id"], "playlist_id")
        _integer(row["dirid"], "dirid", minimum=-(2**63))
        if _text(row["owner_id"], "owner_id") != account:
            raise CatalogError("歌单归属与快照账号不符")
        _text(row["name"], "歌单名")
        _boolean(row["liked"], "liked")
        _integer(row["song_count"], "song_count")
        if playlist_id in playlists:
            raise CatalogError("快照含重复歌单 ID")
        playlists[playlist_id] = row

    seen = set()
    counts = Counter()
    songs = _array(raw["songs"], "songs")
    for row in songs:
        _object(
            row, ("song_mid", "title", "artists", "existing_playlists"),
            ("song_id", "song_type", "album"),
        )
        mid = _text(row["song_mid"], "song_mid", limit=128)
        _text(row.get("song_id"), "song_id", optional=True)
        if row.get("song_type") is not None:
            _integer(row["song_type"], "song_type", minimum=-(2**63))
        _text(row["title"], "歌名")
        _album(row.get("album"))
        for artist in _array(row["artists"], "artists"):
            _text(artist, "歌手")
        members = [
            _text(member, "歌单引用")
            for member in _array(row["existing_playlists"], "existing_playlists")
        ]
        if mid in seen:
            raise CatalogError("快照含重复歌曲 MID")
        if not members or len(members) != len(set(members)) or not set(members) <= playlists.keys():
            raise CatalogError("歌曲含缺失、重复或未知的歌单引用")
        seen.add(mid)
        counts.update(members)

    if any(counts[key] != row["song_count"] for key, row in playlists.items()):
        raise CatalogError("歌单歌曲数量与快照归属不符")

    content = {key: value for key, value in raw.items() if key != "snapshot_id"}
    content["created_at"] = captured_at
    return Snapshot(
        snapshot_id, _digest(account), captured_at, _digest(_json(content)),
        list(playlists.values()), songs,
    )


def import_qq(conn: sqlite3.Connection, path: Path) -> dict:
    """Import one snapshot file or a directory containing ID/snapshot.json."""
    if path.is_symlink():
        raise CatalogError("快照路径不能是符号链接")
    if path.is_dir():
        paths = sorted(path.glob("*/snapshot.json"))
        if not paths:
            raise CatalogError("目录中没有 */snapshot.json")
        if any(file.parent.is_symlink() for file in paths):
            raise CatalogError("快照子目录不能是符号链接")
        snapshots = [_load_snapshot(file, expected_id=file.parent.name) for file in paths]
    else:
        snapshots = [_load_snapshot(path, expected_id=None)]

    imported = 0
    with transaction(conn):
        for snapshot in sorted(snapshots, key=lambda s: (s.captured_at, s.snapshot_id)):
            imported += _save_snapshot(conn, snapshot)
        if imported:
            _match_exact(conn)
    return {"imported": imported, "unchanged": len(snapshots) - imported}


def _save_snapshot(conn, snapshot: Snapshot) -> bool:
    account = conn.execute("SELECT account_digest FROM qq_account").fetchone()
    if account and account["account_digest"] != snapshot.account_digest:
        raise CatalogError("此目录已绑定另一个 QQ 账号")
    existing = conn.execute(
        "SELECT snapshot_id, digest FROM qq_snapshot WHERE snapshot_id = ? OR digest = ?",
        (snapshot.snapshot_id, snapshot.digest),
    ).fetchall()
    if existing:
        if len(existing) == 1 and tuple(existing[0]) == (snapshot.snapshot_id, snapshot.digest):
            return False
        raise CatalogError("快照 ID 与内容摘要冲突")

    conn.execute("INSERT OR IGNORE INTO qq_account VALUES (1, ?)", (snapshot.account_digest,))
    conn.execute(
        "INSERT INTO qq_snapshot VALUES (?, ?, ?)",
        (snapshot.snapshot_id, snapshot.captured_at, snapshot.digest),
    )
    conn.executemany(
        "INSERT INTO qq_list VALUES (?, ?, ?, ?, ?)",
        [
            (snapshot.snapshot_id, row["playlist_id"], row["name"], row["liked"], row["song_count"])
            for row in snapshot.playlists
        ],
    )
    for row in snapshot.songs:
        conn.execute(
            """
            INSERT INTO qq_song VALUES (?, ?)
            ON CONFLICT(mid) DO UPDATE SET snapshot_id = excluded.snapshot_id
            WHERE (SELECT captured_at, snapshot_id FROM qq_snapshot
                   WHERE snapshot_id = excluded.snapshot_id)
                > (SELECT captured_at, snapshot_id FROM qq_snapshot
                   WHERE snapshot_id = qq_song.snapshot_id)
            """,
            (row["song_mid"], snapshot.snapshot_id),
        )
        conn.execute(
            "INSERT INTO qq_observation VALUES (?, ?, ?, ?, ?)",
            (
                row["song_mid"], snapshot.snapshot_id, row["title"],
                _json(row["artists"]), _album(row.get("album")),
            ),
        )
        conn.executemany(
            "INSERT INTO qq_member VALUES (?, ?, ?)",
            [(snapshot.snapshot_id, playlist_id, row["song_mid"]) for playlist_id in row["existing_playlists"]],
        )
    return True


def _album(value) -> str | None:
    if value == "":
        return None
    return _text(value, "专辑", optional=True)


def _nav_artists(row) -> list[str]:
    if "artists" in row:
        artists = _array(row["artists"], "artists")
        if artists:
            return [
                _text(artist.get("name") if isinstance(artist, dict) else artist, "歌手")
                for artist in artists
            ]
    artist = row.get("artist")
    return [_text(artist, "歌手")] if artist not in (None, "") else []


def _nav_fields(row) -> dict:
    if not isinstance(row, dict):
        raise CatalogError("Navidrome 曲目需要 getSong 对象")
    if _boolean(row.get("isDir", False), "isDir"):
        raise CatalogError("Navidrome getSong 对象是目录")
    values = {
        "nav_id": _text(row.get("id"), "id"),
        "title": _text(row.get("title"), "歌名"),
        "missing": _boolean(row.get("missing", False), "missing"),
    }
    if "artists" in row or "artist" in row:
        values["artists"] = _json(_nav_artists(row))
    if "album" in row:
        values["album"] = _album(row["album"])
    for field in ("genre", "path"):
        if field in row:
            values[field] = None if row[field] == "" else _text(row[field], field, optional=True)
    if "duration" in row:
        duration = row["duration"]
        if duration is not None and (
            type(duration) not in (int, float)
            or not 0 <= duration <= 2**63 - 1
            or not isfinite(duration)
        ):
            raise CatalogError("duration 需要非负秒数")
        values["duration"] = duration
    for source, field, maximum in (
        ("playCount", "play_count", 2**63 - 1),
        ("userRating", "rating", 5),
    ):
        if source in row:
            values[field] = (
                _integer(row[source], source, maximum=maximum) if row[source] is not None else None
            )
    if "played" in row:
        played = row["played"]
        values["last_played"] = _timestamp(played, "played") if played not in (None, "") else None
    elif values.get("play_count") == 0:
        values["last_played"] = None
    if "starred" in row:
        starred = row["starred"]
        if type(starred) is bool or starred is None:
            values["starred"] = starred
        else:
            if starred != "":
                _timestamp(starred, "starred")
            values["starred"] = bool(starred)
    if not values["missing"] and ("year" in row or row.get("type") == "music"):
        year = row.get("year")
        values["year"] = year if type(year) is int and 1 <= year <= MAX_RECORDING_YEAR else None
    if row.get("type") == "music" and not values["missing"]:
        values.setdefault("artists", "[]")
        values.setdefault("album", None)
        values.setdefault("path", None)
        values.setdefault("play_count", 0)
        values.setdefault("rating", 0)
        values.setdefault("starred", False)
        if values["play_count"] == 0:
            values.setdefault("last_played", None)
    return values


def sync_tracks(
    conn: sqlite3.Connection, server_key: str, tracks: list[dict], *, complete: bool = False,
) -> dict:
    """Upsert backend songs. A complete batch includes explicit marks for newly absent IDs."""
    if not _SAFE_ID.fullmatch(_text(server_key, "server_key")):
        raise CatalogError("server_key 需要无凭据的本地标识")
    rows = [_nav_fields(row) for row in _array(tracks, "tracks")]
    if len({row["nav_id"] for row in rows}) != len(rows):
        raise CatalogError("Navidrome 批次含重复曲目 ID")
    with transaction(conn):
        conn.execute(_NAV_ID_HISTORY)
        conn.execute(_NAV_RECORDING_YEAR)
        history = {row["nav_id"]: row for row in conn.execute(
            "SELECT nav_id, nav_key, recycled FROM nav_id_history WHERE server_key = ?", (server_key,)
        )}
        known = {row["nav_id"]: row for row in conn.execute(
            "SELECT * FROM nav_track WHERE server_key = ?", (server_key,)
        )}
        by_key = {row["nav_key"]: row for row in known.values()}
        updates = {}
        for row in rows:
            nav_id = row["nav_id"]
            historical = history.get(nav_id)
            if historical is not None and historical["recycled"]:
                continue
            previous = known.get(nav_id)
            if row["missing"]:
                if previous is not None:
                    conn.execute("UPDATE nav_track SET missing = 1 WHERE nav_key = ?", (previous["nav_key"],))
                elif historical is None:
                    updates[nav_id] = row
                continue
            original = previous if historical is None else by_key[historical["nav_key"]]
            if original is not None and _recycled_id(original, row):
                if previous is not None:
                    conn.execute("UPDATE nav_track SET missing = 1 WHERE nav_key = ?", (previous["nav_key"],))
                if complete:
                    conn.execute(
                        "INSERT INTO nav_id_history VALUES (?, ?, ?, 1) "
                        "ON CONFLICT(server_key, nav_id) DO UPDATE SET recycled = 1",
                        (server_key, nav_id, original["nav_key"]),
                    )
                continue
            if historical is None or previous is not None or complete:
                updates[nav_id] = row

        if complete:
            _rebind_exact_ids(conn, server_key, known, history, rows, updates)
        for nav_id in history.keys() - known.keys():
            updates.pop(nav_id, None)
        for row in updates.values():
            previous = known.get(row["nav_id"])
            nav_key = previous["nav_key"] if previous else _nav_key(server_key, row["nav_id"])
            update_year = "year" in row
            year = row.pop("year", None)
            if previous is not None and not update_year:
                effective = dict(previous) | row
                update_year = (
                    _signature(previous) != _signature(effective)
                    or _album_key(previous) != _album_key(effective)
                )
            values = {"nav_key": nav_key, "server_key": server_key, "artists": "[]"} | row
            changes = ", ".join(f"{field} = excluded.{field}" for field in row if field != "nav_id")
            conn.execute(
                f"""
                INSERT INTO nav_track ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})
                ON CONFLICT(server_key, nav_id) DO UPDATE SET {changes}
                """,
                tuple(values.values()),
            )
            if update_year:
                _set_recording_year(conn, nav_key, year)
        linked = _match_exact(conn) if rows else 0
    return {"synced": len(rows), "auto_linked": linked}


def _set_recording_year(conn, nav_key, year):
    if year is None:
        conn.execute("DELETE FROM nav_recording_year WHERE nav_key = ?", (nav_key,))
    else:
        conn.execute(
            "INSERT INTO nav_recording_year VALUES (?, ?) ON CONFLICT(nav_key) DO UPDATE SET year = excluded.year",
            (nav_key, year),
        )


def _normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _signature(row) -> tuple[str, tuple[str, ...]]:
    artists = tuple(sorted(_normalized(artist) for artist in json.loads(row["artists"])))
    return _normalized(row["title"]), artists


_VERSION_SUFFIX = re.compile(
    r"\s*(?:[\[(]\s*|\s+-\s+)"
    r"(?:live\b|acoustic\b|remaster(?:ed)?\b|remix\b|demo\b|instrumental\b|"
    r"radio edit\b|现场|演唱会|重制|混音|伴奏|原声|不插电)[^\]\)]*[\]\)]?$"
)


def _review_signature(row) -> tuple[str, tuple[str, ...]]:
    title, artists = _signature(row)
    return _VERSION_SUFFIX.sub("", title) or title, artists


def _album_key(row) -> str:
    return _normalized(row["album"] or "")


def _minor_text_edit(before: str, after: str) -> bool:
    if before == after:
        return True
    words_before = re.findall(r"[^\W_]+", before)
    words_after = re.findall(r"[^\W_]+", after)
    if words_before and "".join(words_before) == "".join(words_after):
        return True
    if len(words_before) != len(words_after):
        return False
    changed = [(old, new) for old, new in zip(words_before, words_after) if old != new]
    if len(changed) != 1:
        return False
    short, long = sorted(changed[0], key=len)
    if len(short) < 5 or len(long) - len(short) > 1 or not (short.isalpha() and long.isalpha()):
        return False
    index = next((i for i, pair in enumerate(zip(short, long)) if pair[0] != pair[1]), len(short))
    if len(short) != len(long):
        return short[index:] == long[index + 1:]
    return (
        short[index + 1:] == long[index + 1:]
        or short[index:index + 2] == long[index:index + 2][::-1]
        and short[index + 2:] == long[index + 2:]
    )


def _recycled_id(previous, incoming) -> bool:
    if "artists" not in incoming:
        return False
    old_title, old_artists = _review_signature(previous)
    new_title, new_artists = _review_signature(incoming)
    return bool(old_artists and new_artists) and (
        not _minor_text_edit(old_title, new_title)
        or not any(_minor_text_edit(old, new) for old in old_artists for new in new_artists)
    )


def _rebind_exact_ids(conn, server_key, known, history, observed, updates) -> None:
    """Keep the stable key when a census finds one exact recording under another ID."""
    old_groups, current_groups = defaultdict(list), defaultdict(list)
    for nav_id, previous in known.items():
        if nav_id not in updates:
            old_groups[_signature(previous)].append(previous)
    for incoming in observed:
        if not incoming["missing"]:
            nav_id = incoming["nav_id"]
            effective = dict(known[nav_id]) if nav_id in known else {"artists": "[]", "album": None}
            effective.update(incoming)
            current_groups[_signature(effective)].append(effective)

    for signature, current in current_groups.items():
        if not signature[1]:
            continue
        for candidate in current:
            nav_id, album = candidate["nav_id"], _album_key(candidate)
            if not album or nav_id in known or nav_id not in updates:
                continue
            previous = [row for row in old_groups[signature] if _album_key(row) in ("", album)]
            if len(previous) != 1 or _album_key(previous[0]) != album:
                continue
            if sum(_album_key(row) in ("", album) for row in current) != 1:
                continue
            old = previous[0]
            historical = history.get(nav_id)
            if historical is not None and historical["nav_key"] != old["nav_key"]:
                continue
            conn.execute(
                "INSERT INTO nav_id_history VALUES (?, ?, ?, 0) "
                "ON CONFLICT(server_key, nav_id) DO NOTHING",
                (server_key, old["nav_id"], old["nav_key"]),
            )
            row = updates.pop(nav_id)
            if "year" in row:
                _set_recording_year(conn, old["nav_key"], row.pop("year"))
            values = dict.fromkeys(
                ("duration", "genre", "play_count", "last_played", "rating", "starred", "path")
            ) | row
            fields = ", ".join(f"{field} = ?" for field in values)
            conn.execute(f"UPDATE nav_track SET {fields} WHERE nav_key = ?",
                         (*values.values(), old["nav_key"]))


def publication_recordings(conn: sqlite3.Connection, server_key: str, ids) -> dict:
    """Resolve active IDs and their non-recycled aliases to cached Navidrome versions."""
    wanted = set(ids)
    active = {row["nav_id"]: row for row in conn.execute(
        "SELECT * FROM nav_track WHERE server_key = ? AND missing = 0", (server_key,),
    )}
    recordings = {nav_id: active[nav_id] for nav_id in wanted & active.keys()}
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nav_id_history'"
    ).fetchone():
        by_key = {row["nav_key"]: row for row in active.values()}
        for nav_id, nav_key, recycled in conn.execute(
            "SELECT nav_id, nav_key, recycled FROM nav_id_history WHERE server_key = ?",
            (server_key,),
        ):
            if nav_id not in wanted:
                continue
            if recycled or nav_key not in by_key:
                recordings.pop(nav_id, None)
            else:
                recordings[nav_id] = by_key[nav_key]
    return recordings


def publication_identity_matches(expected, song: dict, *, historical: bool = False) -> bool:
    """Check live identity against the cached Navidrome title, artists and album."""
    incoming = {"artists": "[]", "album": None} | _nav_fields(song)
    signature = _signature(expected)
    album = _album_key(expected)
    if historical and not (signature[1] and album):
        return False
    return signature == _signature(incoming) and album == _album_key(incoming)


def _match_exact(conn) -> int:
    qq_groups = defaultdict(list)
    nav_groups = defaultdict(list)
    qq = {row["mid"]: row for row in conn.execute("SELECT * FROM qq_current ORDER BY mid")}
    available = {row["nav_key"]: row for row in conn.execute(
        "SELECT * FROM nav_track WHERE missing = 0 ORDER BY nav_key"
    )}
    decided, linked_qq, linked_nav = set(), set(), set()
    for mid, key, action in conn.execute("SELECT mid, nav_key, action FROM match_pair").fetchall():
        if (action == "auto" and key in available
                and _candidate_reason(qq[mid], available[key]) != "exact_title_artists_album"):
            conn.execute("DELETE FROM match_pair WHERE mid = ? AND nav_key = ?", (mid, key))
            _match_history(conn, mid, key, "unlink", "metadata_changed")
            continue
        decided.add((mid, key))
        if action in _ACTIVE:
            linked_qq.add(mid)
            linked_nav.add(key)

    for row in qq.values():
        signature = _signature(row)
        if signature[1]:
            qq_groups[signature].append(row)
    for row in available.values():
        nav_groups[_signature(row)].append(row)

    linked = 0
    for signature, songs in qq_groups.items():
        candidates = nav_groups[signature]
        for song in songs:
            album = _album_key(song)
            mid = song["mid"]
            if not album or mid in linked_qq:
                continue
            if sum(_album_key(other) in ("", album) for other in songs) != 1:
                continue
            possible = [row for row in candidates if _album_key(row) in ("", album)]
            if len(possible) != 1:
                continue
            nav_key = possible[0]["nav_key"]
            if _album_key(possible[0]) != album or nav_key in linked_nav or (mid, nav_key) in decided:
                continue
            _record_match(conn, mid, nav_key, "auto", "exact_title_artists_album")
            linked += 1
    return linked


def _record_match(conn, mid, nav_key, action, reason) -> None:
    conn.execute(
        """
        INSERT INTO match_pair VALUES (?, ?, ?)
        ON CONFLICT(mid, nav_key) DO UPDATE SET action = excluded.action
        """,
        (mid, nav_key, action),
    )
    _match_history(conn, mid, nav_key, action, reason)


def _match_history(conn, mid, nav_key, action, reason) -> None:
    now = datetime.now(UTC).isoformat(timespec="microseconds")
    conn.execute(
        "INSERT INTO match_event (mid, nav_key, action, reason, recorded_at) VALUES (?, ?, ?, ?, ?)",
        (mid, nav_key, action, reason, now),
    )


def set_match(conn: sqlite3.Connection, action: str, qq_mid: str, nav_key: str) -> dict:
    """Confirm, reject, or unlink an explicit QQ and Navidrome pair."""
    if action not in ("confirm", "reject", "unlink"):
        raise CatalogError("未知的匹配操作")
    preferred_mid = qq_mid.removeprefix("qq:")
    with transaction(conn):
        qq = conn.execute(
            "SELECT mid FROM qq_song WHERE mid IN (?, ?) ORDER BY (mid = ?) DESC LIMIT 1",
            (preferred_mid, qq_mid, preferred_mid),
        ).fetchone()
        if qq is None:
            raise CatalogError("找不到 QQ 曲目")
        mid = qq["mid"]
        nav = conn.execute("SELECT missing FROM nav_track WHERE nav_key = ?", (nav_key,)).fetchone()
        if nav is None:
            raise CatalogError("找不到 Navidrome 曲目")
        current = conn.execute(
            "SELECT action FROM match_pair WHERE mid = ? AND nav_key = ?", (mid, nav_key)
        ).fetchone()
        previous = current["action"] if current else None
        changed = previous != action
        if changed:
            if action == "unlink" and previous not in _ACTIVE:
                raise CatalogError("此曲目组合当前没有关联")
            if action == "confirm":
                if nav["missing"]:
                    raise CatalogError("Navidrome 曲目当前缺失")
                conflict = conn.execute(
                    f"""
                    SELECT 1 FROM match_pair
                    WHERE {_ACTIVE_SQL} AND (mid = ? OR nav_key = ?)
                    AND (mid != ? OR nav_key != ?)
                    """,
                    (mid, nav_key, mid, nav_key),
                ).fetchone()
                if conflict:
                    raise CatalogError("曲目已有其他关联，请先解绑")
            _record_match(conn, mid, nav_key, action, f"manual_{action}")
    return {"qq_mid": mid, "nav_key": nav_key, "action": action, "changed": changed}


def _membership_rows(conn, *, include_members: bool) -> list[dict]:
    member_field = ", member.mid" if include_members else ""
    member_join = "JOIN qq_member AS member USING (snapshot_id, playlist_id)" if include_members else ""
    rows = conn.execute(
        f"""
        SELECT list.snapshot_id, list.playlist_id, list.name, list.liked, list.song_count,
               snapshot.captured_at AS snapshot_at,
               list.snapshot_id = (SELECT snapshot_id FROM qq_snapshot
                                   ORDER BY captured_at DESC, snapshot_id DESC LIMIT 1) AS current
               {member_field}
        FROM qq_list AS list
        JOIN qq_snapshot AS snapshot USING (snapshot_id)
        {member_join}
        ORDER BY snapshot.captured_at, snapshot.snapshot_id, list.playlist_id
        """
    )
    return [
        dict(row) | {"liked": bool(row["liked"]), "current": bool(row["current"]), "source": "qq"}
        for row in rows
    ]


def lists(conn: sqlite3.Connection, *, history: bool = False) -> list[dict]:
    """Return playlist states, optionally including all snapshots."""
    rows = _membership_rows(conn, include_members=False)
    return rows if history else [row for row in rows if row["current"]]


def _nav_details(row, recycled, years) -> dict:
    if row is None:
        return dict.fromkeys(
            ("nav_key", "server_key", "nav_id", "duration", "genre", "play_count",
             "last_played", "rating", "starred", "path", "year")
        ) | {"missing": True}
    values = {field: row[field] for field in (
        "nav_key", "server_key", "nav_id", "duration", "genre", "play_count",
        "last_played", "rating", "starred", "path", "missing",
    )}
    values["year"] = years.get(values["nav_key"])
    values["missing"] = bool(values["missing"])
    if (values["server_key"], values["nav_id"]) in recycled:
        values["nav_id"] = None
    if values["starred"] is not None:
        values["starred"] = bool(values["starred"])
    return values


def tracks(conn: sqlite3.Connection, *, server_key: str | None = None) -> list[dict]:
    """Return stable catalog records with current and historical memberships."""
    with transaction(conn, write=False):
        membership = defaultdict(list)
        for row in _membership_rows(conn, include_members=True):
            membership[row.pop("mid")].append(row)

        rows = conn.execute("SELECT * FROM nav_track") if server_key is None else conn.execute(
            "SELECT * FROM nav_track WHERE server_key = ?", (server_key,),
        )
        nav = {row["nav_key"]: row for row in rows}
        years = {}
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nav_recording_year'"
        ).fetchone():
            years = dict(conn.execute("SELECT nav_key, year FROM nav_recording_year"))
        recycled = set()
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'nav_id_history'"
        ).fetchone():
            recycled = {tuple(row) for row in conn.execute(
                "SELECT server_key, nav_id FROM nav_id_history WHERE recycled = 1"
            )}
        linked = {
            row["mid"]: row["nav_key"] for row in conn.execute(
                f"SELECT mid, nav_key FROM match_pair WHERE {_ACTIVE_SQL}"
            )
        }

        records = []
        for row in conn.execute("SELECT * FROM qq_current ORDER BY mid"):
            mid = row["mid"]
            history = membership[mid]
            current = [item for item in history if item["current"]]
            backend = nav.get(linked.get(mid))
            records.append({
                "key": f"qq:{mid}",
                "title": row["title"],
                "artists": json.loads(row["artists"]),
                "album": row["album"],
                "source": "linked" if backend else "qq",
                "qq_mid": mid,
                "liked": any(item["liked"] for item in current),
                "memberships": {"current": current, "history": history},
            } | _nav_details(backend, recycled, years))

        for key in sorted(nav.keys() - set(linked.values())):
            row = nav[key]
            records.append({
                "key": key,
                "title": row["title"],
                "artists": json.loads(row["artists"]),
                "album": row["album"],
                "source": "navidrome",
                "qq_mid": None,
                "liked": False,
                "memberships": {"current": [], "history": []},
            } | _nav_details(row, recycled, years))
    return records


def _nav_key(server_key, nav_id):
    return "nav:" + _digest(_json([server_key, nav_id]))


def account_recordings(conn, server_key):
    """Include QQ-only recordings and recordings owned by this Navidrome account."""
    with transaction(conn, write=False):
        foreign_mids = {row["mid"] for row in conn.execute(f"""
            SELECT mid FROM match_pair JOIN nav_track USING (nav_key)
            WHERE {_ACTIVE_SQL} AND server_key != ?
        """, (server_key,))}
        return [row for row in tracks(conn, server_key=server_key) if row["qq_mid"] not in foreign_mids]


def recording_aliases(conn, recordings):
    """Index stable recording keys and verified historical keys for the supplied catalog rows."""
    aliases = {}
    by_nav = {}
    for track in recordings:
        aliases[track["key"]] = track
        if nav_key := track.get("nav_key"):
            by_nav[nav_key] = aliases[nav_key] = track
    if by_nav and conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'nav_id_history'"
    ).fetchone():
        for row in conn.execute(
            "SELECT server_key, nav_id, nav_key FROM nav_id_history WHERE recycled = 0"
        ):
            if (track := by_nav.get(row["nav_key"])) is not None:
                aliases.setdefault(_nav_key(row["server_key"], row["nav_id"]), track)
    return aliases


def _versions(row) -> dict:
    return {"title": row["title"], "artists": json.loads(row["artists"]), "album": row["album"]}


def _candidate_reason(qq, nav) -> str:
    if nav["missing"]:
        return "missing"
    if _signature(qq) != _signature(nav):
        return "title_version_differs"
    if not _album_key(qq) or not _album_key(nav):
        return "missing_album"
    if _album_key(qq) != _album_key(nav):
        return "album_version_differs"
    return "exact_title_artists_album"


def match_report(conn: sqlite3.Connection) -> list[dict]:
    """Return each QQ song's active link and exact or version-related candidates."""
    with transaction(conn, write=False):
        nav = {row["nav_key"]: row for row in conn.execute("SELECT * FROM nav_track ORDER BY nav_key")}
        by_signature = defaultdict(dict)
        for key, row in nav.items():
            signature = _review_signature(row)
            if signature[1]:
                by_signature[signature][key] = row
        decisions = defaultdict(dict)
        active_nav = {}
        for row in conn.execute("SELECT * FROM match_pair ORDER BY nav_key"):
            decisions[row["mid"]][row["nav_key"]] = row["action"]
            if row["action"] in _ACTIVE:
                active_nav[row["nav_key"]] = row["mid"]

        report = []
        for qq in conn.execute("SELECT * FROM qq_current ORDER BY mid"):
            mid = qq["mid"]
            pairs = decisions[mid]
            candidates = by_signature.get(_review_signature(qq), {}) | {key: nav[key] for key in pairs}
            options = []
            for key, candidate in sorted(candidates.items()):
                options.append({
                    "nav_key": key,
                    "server_key": candidate["server_key"],
                    "nav_id": candidate["nav_id"],
                    **_versions(candidate),
                    "reason": _candidate_reason(qq, candidate),
                    "decision": pairs.get(key),
                    "linked_elsewhere": key in active_nav and active_nav[key] != mid,
                })
            active = next((option for option in options if option["decision"] in _ACTIVE), None)
            if active:
                status = active["decision"]
                reason = "manual_confirm" if status == "confirm" else "exact_title_artists_album"
            elif any(option["decision"] is None and option["reason"] != "missing" for option in options):
                status, reason = "review", "review_candidates"
            else:
                status, reason = "unmatched", "no_available_candidate"
            report.append({
                "key": f"qq:{mid}", "qq_mid": mid, **_versions(qq),
                "status": status, "reason": reason, "active": active, "candidates": options,
            })
    return report


def show(conn: sqlite3.Connection, key: str) -> dict:
    """Resolve a stable key and return both source versions and match history."""
    with transaction(conn, write=False):
        rows = tracks(conn)
        track = next((row for row in rows if key in (row["key"], row["nav_key"])), None)
        if track is None:
            track = next((row for row in rows if key == row["qq_mid"]), None)
        if track is None:
            raise CatalogError("找不到曲目")

        qq_mid, nav_key = track["qq_mid"], track["nav_key"]
        qq = conn.execute("SELECT * FROM qq_current WHERE mid = ?", (qq_mid,)).fetchone()
        nav = conn.execute("SELECT * FROM nav_track WHERE nav_key = ?", (nav_key,)).fetchone()
        history = conn.execute(
            """
            SELECT mid AS qq_mid, nav_key, action, reason, recorded_at FROM match_event
            WHERE mid = ? OR nav_key = ? ORDER BY event_id
            """,
            (qq_mid, nav_key),
        )
        observations = conn.execute(
            """
            SELECT observation.*, snapshot.captured_at AS snapshot_at
            FROM qq_observation AS observation JOIN qq_snapshot AS snapshot USING (snapshot_id)
            WHERE mid = ? ORDER BY snapshot.captured_at, snapshot.snapshot_id
            """,
            (qq_mid,),
        )
        report = next((row for row in match_report(conn) if row["qq_mid"] == qq_mid), None) if qq else None
        return {
            **track,
            "versions": {"qq": _versions(qq) if qq else None, "navidrome": _versions(nav) if nav else None},
            "qq_observations": [
                _versions(row) | {"snapshot_id": row["snapshot_id"], "snapshot_at": row["snapshot_at"]}
                for row in observations
            ],
            "match": report,
            "match_history": [dict(row) for row in history],
        }


def search(conn: sqlite3.Connection, query: str) -> list[dict]:
    """Search visible catalog rows by normalized title, artists, or album."""
    query = _normalized(_text(query, "搜索词"))
    return [
        row for row in tracks(conn)
        if any(query in _normalized(value) for value in (
            row["title"], row["album"] or "", *row["artists"],
        ))
    ]


def stats(conn: sqlite3.Connection) -> dict:
    """Count catalog sources and current and historical playlist records."""
    with transaction(conn, write=False):
        sources = Counter(row["source"] for row in tracks(conn))
        playlist_rows = lists(conn, history=True)
        count = conn.execute("SELECT COUNT(*) FROM qq_snapshot").fetchone()[0]
        return {
            "tracks": sources.total(),
            "qq_only": sources["qq"],
            "navidrome_only": sources["navidrome"],
            "linked": sources["linked"],
            "snapshots": count,
            "current_lists": sum(row["current"] for row in playlist_rows),
            "list_observations": len(playlist_rows),
        }


def export_catalog(conn: sqlite3.Connection) -> dict:
    """Return a catalog export without local paths or raw account identifiers."""
    with transaction(conn, write=False):
        records = tracks(conn)
        for row in records:
            row.pop("path")
        return {
            "version": 1,
            "tracks": records,
            "lists": lists(conn, history=True),
            "snapshots": [dict(row) for row in conn.execute(
                """
                SELECT snapshot_id, captured_at AS snapshot_at FROM qq_snapshot
                ORDER BY captured_at, snapshot_id
                """
            )],
        }
