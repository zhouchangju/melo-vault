"""Private SQLite storage for the catalog and its consumers."""

import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

SCHEMA_VERSION = 1
DATABASE_NAME = "catalog.sqlite3"

_SCHEMA = """
CREATE TABLE qq_account (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    account_digest TEXT NOT NULL
);
CREATE TABLE qq_snapshot (
    snapshot_id TEXT PRIMARY KEY,
    captured_at TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE
);
CREATE INDEX qq_snapshot_time ON qq_snapshot (captured_at, snapshot_id);

CREATE TABLE qq_song (
    mid TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL REFERENCES qq_snapshot,
    FOREIGN KEY (mid, snapshot_id) REFERENCES qq_observation DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE qq_observation (
    mid TEXT NOT NULL REFERENCES qq_song,
    snapshot_id TEXT NOT NULL REFERENCES qq_snapshot,
    title TEXT NOT NULL,
    artists TEXT NOT NULL,
    album TEXT,
    PRIMARY KEY (mid, snapshot_id)
);
CREATE VIEW qq_current AS
SELECT observation.*
FROM qq_song AS song
JOIN qq_observation AS observation USING (mid, snapshot_id);
CREATE TABLE qq_list (
    snapshot_id TEXT NOT NULL REFERENCES qq_snapshot,
    playlist_id TEXT NOT NULL,
    name TEXT NOT NULL,
    liked INTEGER NOT NULL CHECK (liked IN (0, 1)),
    song_count INTEGER NOT NULL CHECK (song_count >= 0),
    PRIMARY KEY (snapshot_id, playlist_id)
);
CREATE TABLE qq_member (
    snapshot_id TEXT NOT NULL,
    playlist_id TEXT NOT NULL,
    mid TEXT NOT NULL REFERENCES qq_song,
    PRIMARY KEY (snapshot_id, playlist_id, mid),
    FOREIGN KEY (snapshot_id, playlist_id) REFERENCES qq_list
);
CREATE INDEX qq_member_mid ON qq_member (mid, snapshot_id);

CREATE TABLE nav_track (
    nav_key TEXT PRIMARY KEY,
    server_key TEXT NOT NULL,
    nav_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artists TEXT NOT NULL,
    album TEXT,
    duration REAL,
    genre TEXT,
    play_count INTEGER,
    last_played TEXT,
    rating INTEGER,
    starred INTEGER CHECK (starred IN (0, 1)),
    missing INTEGER NOT NULL DEFAULT 0 CHECK (missing IN (0, 1)),
    path TEXT,
    UNIQUE (server_key, nav_id)
);
CREATE TABLE match_event (
    event_id INTEGER PRIMARY KEY,
    mid TEXT NOT NULL REFERENCES qq_song,
    nav_key TEXT NOT NULL REFERENCES nav_track,
    action TEXT NOT NULL CHECK (action IN ('auto', 'confirm', 'reject', 'unlink')),
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX match_event_mid ON match_event (mid, event_id);
CREATE TABLE match_pair (
    mid TEXT NOT NULL REFERENCES qq_song,
    nav_key TEXT NOT NULL REFERENCES nav_track,
    action TEXT NOT NULL CHECK (action IN ('auto', 'confirm', 'reject', 'unlink')),
    PRIMARY KEY (mid, nav_key)
);
CREATE UNIQUE INDEX active_qq ON match_pair (mid) WHERE action IN ('auto', 'confirm');
CREATE UNIQUE INDEX active_nav ON match_pair (nav_key) WHERE action IN ('auto', 'confirm');
"""


@contextmanager
def transaction(conn: sqlite3.Connection, *, write: bool = True):
    """Run an atomic operation, or a savepoint inside an existing transaction."""
    savepoint = f"melo_{uuid4().hex}" if conn.in_transaction else None
    if savepoint:
        conn.execute(f"SAVEPOINT {savepoint}")
    else:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        if savepoint:
            conn.execute(f"RELEASE {savepoint}")
        else:
            conn.commit()
    except BaseException:
        if savepoint:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
        else:
            conn.rollback()
        raise


def _check_private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    right_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not right_type or info.st_uid != os.getuid() or (not directory and info.st_nlink != 1):
        raise ValueError("数据目录或数据库不是当前用户独占的普通路径")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("数据目录和数据库必须采用私有权限（目录 700，文件 600）")


def connect(home: Path) -> sqlite3.Connection:
    """Open or initialize the catalog in an owner-only directory."""
    home = home.expanduser()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private(home, directory=True)
    database = home / DATABASE_NAME
    try:
        fd = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    _check_private(database, directory=False)
    conn = sqlite3.connect(database, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            with transaction(conn):
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    for statement in _SCHEMA.strip().split(";"):
                        if statement.strip():
                            conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION:
                    raise ValueError("数据库版本不受支持")
    except BaseException:
        conn.close()
        raise
    return conn
