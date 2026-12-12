"""Playback log ingestion, account isolation, and CLI registration."""

import argparse
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from melo_vault import catalog, db, listening, mixes, navidrome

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

    def test_new_play_does_not_reactivate_expired_early_stops(self):
        now = datetime(2026, 3, 10, tzinfo=UTC)
        at = int(now.timestamp() * 1000)
        catalog.sync_tracks(self.conn, self.server, [{"id": "track", "title": "A"}])
        old = record("playback_report", at - 90 * 86400000, state="stopped", position_ms=1100)
        self.log.write_bytes(old + record("scrobble", at))
        self.ingest()
        row = mixes.generate(self.conn, {}, now=now)["items"][0]
        self.assertFalse(any("早停" in reason for reason in row["reasons"]))
        self.assertEqual(listening.stats(self.conn, self.server)["early_stops"], 1)
        self.log.write_bytes(record("playback_report", at, state="stopped", position_ms=2100))
        self.ingest()
        later = mixes.generate(self.conn, {}, now=now)["items"][0]
        self.assertAlmostEqual(row["score"] - later["score"], 0.5)
        self.assertTrue(any("早停" in reason for reason in later["reasons"]))

    def test_expired_session_does_not_look_like_a_new_play(self):
        now = datetime(2026, 5, 1, tzinfo=UTC)
        at = int(now.timestamp() * 1000)
        catalog.sync_tracks(self.conn, self.server, [{"id": "track", "title": "A"}])
        self.log.write_bytes(record("playback_report", at - 4 * 86400000, state="playing", position_ms=9000)
                             + record("playback_report", at, state="expired", position_ms=9000))
        self.ingest()
        data = listening.signals(self.conn, self.server)["track"]
        self.assertEqual(data["last_seen"], (now - timedelta(days=4)).isoformat())
        self.assertEqual(len(mixes.generate(self.conn, {"exclude_recent_days": 3}, now=now)["items"]), 1)

    def test_listener_history_follows_a_proven_exact_rebind(self):
        source = {"id": "track", "title": "歌", "artist": "歌手", "album": "唱片"}
        catalog.sync_tracks(self.conn, self.server, [source], complete=True)
        self.log.write_bytes(record("scrobble", 3000))
        self.ingest()
        catalog.sync_tracks(self.conn, self.server, [
            source | {"missing": True}, source | {"id": "replacement"}
        ], complete=True)
        counts = listening.signals(self.conn, self.server)
        self.assertEqual(set(counts), {"replacement"})
        self.assertEqual(counts["replacement"]["plays"], 1)
        self.assertEqual(listening.history(self.conn, self.server)[0]["nav_id"], "track")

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
            "early_stops": 1, "last_position_ms": 7800, "early_stop_times": ["1970-01-01T00:00:02+00:00"],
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

    def test_selecting_from_cli_and_context_uses_new_events_without_remote_sync(self):
        config = {"url": "http://127.0.0.1:1", "username": "listener", "password_file": "secret"}
        for name, data in (("navidrome.json", json.dumps(config)), ("secret", "fixture")):
            path = self.home / name
            path.touch(mode=0o600)
            path.write_text(data)
        backend = navidrome.Client.from_home(self.home).server_key
        catalog.sync_tracks(self.conn, backend, [{"id": "track", "title": "A"}])
        now = int(datetime.now(UTC).timestamp() * 1000)
        self.log.write_bytes(record("scrobble", now))

        def run(*args):
            data = subprocess.check_output([
                sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", *args,
            ])
            return json.loads(data)

        self.assertEqual(run("mix", "避开最近7天听过的歌")["items"], [])
        with self.log.open("ab") as stream:
            stream.write(record("scrobble", now - 120000))
        self.assertEqual(run("context")["items"][0]["play_count"], 2)
        self.assertEqual(run("listening", "import")["unchanged"], 2)

    def test_offline_previews_scope_playable_tracks_and_events_without_a_password(self):
        config = {"url": "http://127.0.0.1:1", "username": "listener", "password_file": "absent"}
        path = self.home / "navidrome.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(config))
        backend = navidrome.Client(config["url"], config["username"], "fixture").server_key
        catalog.sync_tracks(self.conn, backend, [{"id": "track", "title": "当前录音"}])
        catalog.sync_tracks(self.conn, "previous", [{"id": "old", "title": "旧账号", "starred": True}])
        listening.ingest(self.conn, self.home, backend, "listener")
        mixes.save(self.conn, "当前曲库", {"limit": 1, "playable_only": True})
        self.log.write_bytes(record("scrobble", int(datetime.now(UTC).timestamp() * 1000)))

        for args in (("mix", "--name", "当前曲库"), ("mixes", "run", "当前曲库"),
                     ("curate", "当前曲库"), ("context",)):
            with self.subTest(args=args):
                result = json.loads(subprocess.check_output([
                    sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", *args,
                ], stderr=subprocess.STDOUT))
                self.assertEqual([row["title"] for row in result["items"]], ["当前录音"])
                if args[0] == "context":
                    self.assertEqual(result["items"][0]["play_count"], 1)
