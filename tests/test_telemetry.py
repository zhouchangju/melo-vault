"""Player telemetry and append-only feedback behavior."""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from melo_vault import catalog, db, mixes, telemetry
from melo_vault.nav_transport import configured_account
from tests.test_catalog import child, snapshot


class TelemetryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.home / "navidrome.json"
        config.touch(mode=0o600)
        config.write_text(json.dumps({
            "url": "http://127.0.0.1:1", "username": "test", "password_file": "unused",
        }))
        self.server = configured_account(self.home).server_key
        self.conn = self.enterContext(closing(db.connect(self.home)))
        catalog.sync_tracks(self.conn, self.server, [child()])
        self.key = catalog.tracks(self.conn)[0]["key"]

    def event(self, event_id="first", **fields):
        return {
            "event_id": event_id, "track_key": self.key, "started_at": "2026-12-08T20:00:00+08:00",
            "ended_at": "2026-12-08T20:01:00+08:00", "listened_ms": 55_000,
            "duration_ms": 100_000, "end_reason": "pause_exit", "source": "catalog",
        } | fields

    def record(self, *events, **kwargs):
        return telemetry.record_batch(self.conn, self.server, events, **kwargs)

    def cli(self, *args):
        process = subprocess.run(
            [sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", "listening", *args],
            text=True, capture_output=True, check=True,
        )
        return json.loads(process.stdout)

    def test_batch_is_atomic_and_validates_stale_events_before_skipping(self):
        self.assertEqual(telemetry.signals(self.conn, self.server), {})
        self.assertEqual(telemetry.recent_sessions(self.conn, self.server), [])
        invalid = (
            {"event_id": "x" * 129}, {"end_reason": []}, {"source": "unknown"}, {"listened_ms": -1},
            {"duration_ms": 2**63}, {"duration_ms": False}, {"local_hour": 24}, {"local_weekday": 7},
            {"lyrics_opened": "true"}, {"offline": 1}, {"repeat_count": -1}, {"seek_back_count": True},
            {"ended_at": "2025-12-08T12:00:00Z"}, {"started_at": "2026-12-08T12:00:00"},
            {"device": "x" * 81}, {"track_key": "nav:"}, {"scene": None}, {"path": "/fixture"},
        )
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.record(self.event(), self.event("bad", track_key="nav:gone") | fields)
        with self.assertRaises(ValueError):
            telemetry.record_batch(self.conn, self.server, [self.event()] * 51)
        self.assertEqual(telemetry.recent_sessions(self.conn, self.server), [])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'telemetry_session'"
        ).fetchone())

    def test_idempotency_utc_normalization_and_account_isolation(self):
        catalog.sync_tracks(self.conn, "other", [child("foreign", title="Other")])
        tracks = {track["nav_id"]: track for track in catalog.tracks(self.conn)}
        foreign = tracks["foreign"]
        result = self.record(
            self.event(device="播放器"), self.event(listened_ms=1),
            self.event("foreign", track_key=foreign["key"]),
            self.event("stale", track_key="nav:gone"),
        )
        self.assertEqual(result, {"recorded": 1, "duplicate": 1, "skipped": 2})
        self.assertEqual(self.record(
            self.event("callback-foreign", track_key=foreign["key"]),
            resolve_track=lambda key: foreign,
        )["skipped"], 1)
        self.assertEqual(self.record(
            self.event("callback", nav_id="nav-a"), resolve_track=lambda key: tracks["nav-a"],
        )["recorded"], 1)
        rows = telemetry.recent_sessions(self.conn, self.server)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["started_at"], "2026-12-08T12:00:00+00:00")
        self.assertEqual(rows[1]["listened_ms"], 55_000)
        for private in ("path", "nav_id", "server_key", "recorded_at"):
            self.assertNotIn(private, rows[0])
        self.assertEqual(telemetry.signals(self.conn, "other"), {})
        self.assertEqual(self.record(self.event("wrong-id", nav_id="foreign"))["skipped"], 1)

    def test_recordings_follow_rebinds_and_qq_links(self):
        self.assertEqual(self.record(self.event(nav_id="nav-a"))["recorded"], 1)
        catalog.sync_tracks(self.conn, self.server, [
            child(missing=True),
            child("replacement"),
        ], complete=True)
        self.assertEqual(self.record(self.event("offline", nav_id="nav-a", offline=True))["recorded"], 1)
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot()))
        catalog.import_qq(self.conn, qq)
        self.assertEqual(telemetry.signals(self.conn, self.server)["qq:mid-a"]["session_plays"], 2)
        self.assertEqual(self.record(self.event("via-qq", track_key="qq:mid-a"))["recorded"], 1)
        self.assertEqual(
            telemetry.record_batch(self.conn, "other", [self.event("foreign-qq", track_key="qq:mid-a")])["skipped"],
            1,
        )
        catalog.sync_tracks(self.conn, self.server, [
            child("replacement"), child("nav-a", title="Recycled"),
        ], complete=True)
        self.assertEqual(self.record(self.event("recycled", nav_id="nav-a"))["skipped"], 1)
        self.assertEqual(telemetry.signals(self.conn, self.server)["qq:mid-a"]["session_plays"], 3)

    def test_play_thresholds_skip_recency_and_profile(self):
        events = [
            self.event("a", end_reason="completed", listened_ms=100_000, local_hour=6,
                       scene="写代码", repeat_count=2, seek_back_count=3, lyrics_opened=True),
            self.event("b", listened_ms=50_000, local_hour=12, offline=True, scene="coding"),
            self.event("c", listened_ms=240_000, duration_ms=600_000, local_hour=18, scene="通勤"),
            self.event("d", listened_ms=30_000, duration_ms=0, local_hour=23),
            self.event("e", listened_ms=1, duration_ms=None, end_reason="completed", local_hour=5),
            self.event("f", listened_ms=10_000, end_reason="pause_exit"),
            self.event("g", listened_ms=1, end_reason="skip_prev"),
            self.event("h", listened_ms=25_000, end_reason="select_other"),
        ]
        for minute, reason in enumerate(("skip_next", "select_other", "skip_next", "select_other"), 2):
            events.append(self.event(
                f"skip-{minute}", listened_ms=1, end_reason=reason, ended_at=f"2026-12-08T20:0{minute}:00+08:00",
            ))
        self.assertEqual(self.record(*events)["recorded"], 12)
        row = telemetry.signals(self.conn, self.server)[self.key]
        self.assertEqual(row, {
            "online_plays": 4, "offline_plays": 1, "session_plays": 5, "sessions": 12,
            "total_listened_ms": 455_006, "completion_rate": 0.225,
            "quick_skips": 4, "quick_skip_times": [
                f"2026-12-08T12:0{minute}:00+00:00" for minute in (5, 4, 3)
            ],
            "replays": 2, "seek_backs": 3, "lyrics_views": 1,
            "time_buckets": {"morning": 1, "afternoon": 1, "evening": 1, "late_night": 2},
            "scene_plays": {"coding": 2, "commute": 1}, "last_played": "2026-12-08T12:05:00+00:00",
        })
        self.assertEqual(self.cli("profile"), {
            "sessions": 12, "plays": 5, "offline_plays": 1, "total_listened_ms": 455_006,
            "avg_completion_rate": 0.225, "quick_skips": 4, "replays": 2, "seek_backs": 3,
            "lyrics_views": 1, "time_buckets": row["time_buckets"], "tracks": 1,
            "top_scenes": [{"scene": "coding", "plays": 2}, {"scene": "commute", "plays": 1}],
        })
        self.assertEqual([row["event_id"] for row in self.cli("sessions", "--limit", "2")], ["skip-5", "skip-4"])

    def test_feedback_history_only_records_changes_and_follows_aliases(self):
        self.assertEqual(mixes.feedback_history(self.conn), [])
        self.assertEqual(mixes.feedback_history_counts(self.conn), {})
        mixes.feedback(self.conn, self.key, "like", scene="写代码", enabled=True, note="first")
        mixes.feedback(self.conn, self.key, "like", scene="coding", enabled=True, note="retry")
        mixes.feedback(self.conn, self.key, "dislike", scene="coding")
        mixes.feedback(self.conn, self.key, "like", scene="coding", enabled=False)
        mixes.feedback(self.conn, self.key, "dislike", scene="coding", enabled=False)
        mixes.feedback(self.conn, self.key, "reset", scene="coding")
        mixes.feedback(self.conn, self.key, "skip", scene="coding", days=1)
        mixes.feedback(self.conn, self.key, "reset", scene="coding")
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot()))
        catalog.import_qq(self.conn, qq)
        with self.assertRaises(RuntimeError), db.transaction(self.conn):
            mixes.feedback(self.conn, "qq:mid-a", "like")
            raise RuntimeError("rollback")
        rows = mixes.feedback_history(self.conn, "qq:mid-a")
        self.assertEqual([(row["action"], row["enabled"]) for row in rows], [
            ("reset", False), ("skip", True), ("dislike", False), ("dislike", True), ("like", True),
        ])
        self.assertEqual(rows[-1]["note"], "first")
        self.assertEqual(rows[-1]["scene"], "coding")
        self.assertIsNotNone(rows[1]["expires_at"])
        self.assertEqual(mixes.feedback_history_counts(self.conn), {self.key: 5})
        self.assertEqual(mixes.feedback_history(self.conn, self.key, limit=1), rows[:1])
        self.assertEqual(mixes.feedback_history(self.conn, "nav:unknown"), [])
