"""Playback log ingestion, account isolation, and CLI registration."""

import argparse
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from melo_vault import db, listening, navidrome

STORAGE = Path("runtime/data/plugins/melo-listening/storage")


def record(kind, timestamp_ms, *, username="listener", **fields):
    return json.dumps({
        "version": 1, "username": username, "kind": kind,
        "timestamp_ms": timestamp_ms, "nav_id": "track", "duration_ms": 12000,
        **fields,
    }).encode() + b"\n"


class ListeningTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.storage = self.home / STORAGE
        self.storage.mkdir(mode=0o700, parents=True)
        self.log = self.storage / "events-1.jsonl"
        self.conn = self.enterContext(closing(db.connect(self.home)))
        self.server = "local-server"

    def ingest(self):
        return listening.ingest(self.conn, self.home, self.server, "Listener")

    def test_reimport_rotation_and_tail(self):
        start = record("playback_report", 1000, state="starting", position_ms=0)
        stop = record("playback_report", 2000, state="stopped", position_ms=2000)
        finish = record("playback_report", 4000, state="stopped", position_ms=7800)
        scrobble = record("scrobble", 4000)
        pause = record("playback_report", 3000, state="paused", position_ms=2000)
        self.log.write_bytes(start + stop + pause + finish + scrobble[:-4])
        self.assertEqual(self.ingest(), {"imported": 4, "unchanged": 0, "skipped": 0})
        self.assertEqual(listening.signals(self.conn, self.server)["track"]["plays"], 0)
        self.log.rename(self.storage / "events-1-archive.jsonl")
        self.log.write_bytes(start + finish + scrobble + record("scrobble", 4000, duration_ms=13000))
        self.assertEqual(self.ingest(), {"imported": 1, "unchanged": 7, "skipped": 0})
        self.assertEqual(self.ingest()["imported"], 0)
        self.assertEqual(listening.stats(self.conn, self.server),
                         {"events": 5, "tracks": 1, "plays": 1, "early_stops": 1})
        self.assertEqual(listening.signals(self.conn, self.server), {"track": {
            "last_seen": "1970-01-01T00:00:04+00:00", "plays": 1,
            "early_stops": 1, "last_position_ms": 7800,
        }})
        with self.log.open("ab") as stream:
            stream.write(record("scrobble", 8000)[:-1])
        self.assertEqual(self.ingest()["imported"], 0)
        with self.log.open("ab") as stream:
            stream.write(b"\n")
        self.assertEqual(self.ingest()["imported"], 1)
        self.assertEqual(listening.signals(self.conn, self.server)["track"]["plays"], 2)

    def test_rollback_and_account_scope(self):
        self.assertEqual(listening.signals(self.conn, self.server), {})
        self.log.write_bytes(
            record("scrobble", 3000, username="someone-else")
            + b'{"incomplete":\n'
            + record("scrobble", 4000, token="private", title="private", path="/private")
            + record("scrobble", True)
        )
        with self.assertRaises(RuntimeError), db.transaction(self.conn):
            self.assertEqual(self.ingest(), {"imported": 1, "unchanged": 0, "skipped": 3})
            raise RuntimeError("interrupted")
        self.assertEqual(listening.history(self.conn, self.server), [])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(self.ingest()["imported"], 1)
        self.assertNotIn("private", json.dumps(listening.history(self.conn, self.server)))
        self.assertEqual(listening.signals(self.conn, "another-server"), {})
        for server, username in [("another-server", "Listener"), (self.server, "someone-else")]:
            with self.assertRaisesRegex(ValueError, "已绑定"):
                listening.ingest(self.conn, self.home, server, username)

    def test_cli_works_with_private_fixture_without_requesting_server(self):
        for name, value in {
            "navidrome.json": json.dumps(
                {"url": "http://127.0.0.1:1", "username": "Listener", "password_file": "secret"}
            ),
            "secret": "test-only-secret",
        }.items():
            path = self.home / name
            path.touch(mode=0o600, exist_ok=False)
            path.write_text(value)
        self.log.write_bytes(record("now_playing", 1000, position_ms=1000))
        parser = argparse.ArgumentParser()
        listening.register(parser.add_subparsers(required=True))
        for command, key, value in [
            (["import"], "imported", 1),
            (["history", "--limit", "1"], "kind", "now_playing"),
            (["stats"], "events", 1),
        ]:
            with self.subTest(command=command):
                args = parser.parse_args(["listening", *command])
                args.home = self.home
                result = args.handler(args, self.conn)
                self.assertEqual((result[0] if isinstance(result, list) else result)[key], value)
                self.assertNotIn("test-only-secret", args.renderer(result))
        client = navidrome.Client.from_home(self.home)
        self.assertEqual(listening.signals(self.conn, client.server_key)["track"]["plays"], 0)
