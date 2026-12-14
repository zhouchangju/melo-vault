"""Behavioral evidence in mix ranking, classification, and curation context."""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from melo_vault import catalog, collections, db, listening, mixes, organize, telemetry
from melo_vault.nav_transport import configured_account
from tests.test_catalog import child, snapshot, song

NOW = datetime(2026, 3, 10, 23, tzinfo=UTC)


class BehavioralSignalsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())) / "home"
        self.conn = self.enterContext(closing(db.connect(self.home)))
        config = self.home / "navidrome.json"
        config.touch(mode=0o600)
        config.write_text(json.dumps({
            "url": "http://127.0.0.1:1", "username": "test", "password_file": "unused",
        }))
        self.server = configured_account(self.home).server_key
        catalog.sync_tracks(self.conn, self.server, [
            child("nav-a", title="甲", duration=100, playCount=4, path="/private/fixture-a.flac"),
            child("nav-b", title="乙", artist="另一位歌手", duration=100),
        ])
        self.tracks = {row["nav_id"]: row for row in catalog.tracks(self.conn)}
        self.a = self.tracks["nav-a"]["key"]
        self.b = self.tracks["nav-b"]["key"]

    def event(self, event_id, *, key=None, ended_at=NOW - timedelta(days=1), **fields):
        return {
            "event_id": event_id, "track_key": key or self.a,
            "started_at": (ended_at - timedelta(minutes=2)).isoformat(), "ended_at": ended_at.isoformat(),
            "listened_ms": 100_000, "duration_ms": 100_000, "end_reason": "completed", "source": "catalog",
        } | fields

    def record(self, *events):
        self.assertEqual(telemetry.record_batch(self.conn, self.server, events)["recorded"], len(events))

    def mix(self, **spec):
        return mixes.generate(self.conn, spec, now=NOW)

    def rows(self, **spec):
        return {row["key"]: row for row in self.mix(**spec)["items"]}

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", *args],
            capture_output=True, text=True, check=True, timeout=30,
        )
        return result.stdout

    def add_collection(self, name, **kwargs):
        entry = collections.create(self.conn, name, server_key=self.server, **kwargs)
        collections.add_track(
            self.conn, entry["collection_id"], self.a, note="/private/collection-note", server_key=self.server,
        )

    def test_online_counts_take_maximum_and_add_offline(self):
        self.record(*(self.event(f"online-{i}") for i in range(3)),
                    self.event("offline", offline=True, source="offline"))
        plugin = {"nav-a": {"plays": 5, "last_seen": (NOW - timedelta(days=2)).isoformat()}}
        with patch.object(listening, "signals", return_value=plugin):
            row = self.rows()[self.a]
            self.assertIn("已记录播放 6 次", row["reasons"])
            self.assertEqual(self.mix(exclude_recent_days=1)["items"][0]["key"], self.b)
        self.assertIn("已记录播放 5 次", self.rows()[self.a]["reasons"])
        self.record(self.event("online-4"), self.event("online-5"))
        self.assertIn("已记录播放 6 次", self.rows()[self.a]["reasons"])

    def test_engagement_is_damped_in_discovery(self):
        self.record(self.event("complete-1"))
        balance_before = self.rows()[self.a]
        self.assertFalse(any("收听投入度高" in reason for reason in balance_before["reasons"]))
        self.record(self.event("complete-2"))
        self.assertAlmostEqual(self.rows()[self.a]["score"] - balance_before["score"], 0.45)
        control = {mode: self.rows(mode=mode, seed="fixed")[self.a]["score"] for mode in ("balanced", "discover")}
        self.record(self.event("engaged-1", repeat_count=1, seek_back_count=1, lyrics_opened=True),
                    self.event("engaged-2", lyrics_opened=True))
        for mode, increment in (("balanced", 0.95), ("discover", 0.2375)):
            with self.subTest(mode=mode):
                actual = self.rows(mode=mode, seed="fixed")[self.a]
                self.assertTrue(any("收听投入度高" in reason for reason in actual["reasons"]))
                self.assertAlmostEqual(actual["score"] - control[mode], increment, delta=0.001)

    def test_quick_skips_decay_and_pauses_are_neutral(self):
        self.record(self.event("skip", end_reason="skip_next", listened_ms=5_000),
                    self.event("pause", key=self.b, end_reason="pause_exit", listened_ms=5_000))
        reason = "近期主动快速切歌，暂时降低推荐"
        rows = self.rows()
        self.assertIn(reason, rows[self.a]["reasons"])
        self.assertNotIn(reason, rows[self.b]["reasons"])
        self.assertAlmostEqual(rows[self.b]["score"] - rows[self.a]["score"], 13 / 18 - 0.4, delta=0.001)
        later = mixes.generate(self.conn, {}, now=NOW + timedelta(days=7))
        rows = {row["key"]: row for row in later["items"]}
        self.assertAlmostEqual(rows[self.b]["score"] - rows[self.a]["score"], 6 / 18 - 0.4, delta=0.001)
        later = mixes.generate(self.conn, {}, now=NOW + timedelta(days=13))
        self.assertTrue(all(reason not in row["reasons"] for row in later["items"]))

    def test_scene_affinity_uses_two_plays_and_respects_avoid(self):
        self.record(self.event("scene-a", scene="写代码"), self.event("scene-b", key=self.b, scene="coding"))
        self.assertTrue(any("没有该场景" in warning for warning in self.mix(scene="写代码")["warnings"]))
        self.record(self.event("scene-a2", scene="coding"))
        mix = self.mix(scene="写代码")
        self.assertEqual(mix["items"][0]["key"], self.a)
        self.assertIn("曾在该场景有效收听 2 次", mix["items"][0]["reasons"])
        self.assertFalse(any("没有该场景" in warning for warning in mix["warnings"]))
        mixes.feedback(self.conn, self.a, "avoid", scene="写代码")
        self.assertEqual([row["key"] for row in mixes.generate(self.conn, {"scene": "写代码"})["items"]], [self.b])

    def test_explicit_time_zone_controls_time_of_day_affinity(self):
        self.record(*(self.event(f"night-{i}", local_hour=23) for i in range(3)),
                    *(self.event(f"morning-{i}", key=self.b, local_hour=7) for i in range(3)))
        rows = self.rows()
        self.assertIn("常在当前时段收听（深夜）", rows[self.a]["reasons"])
        self.assertNotIn("常在当前时段收听（深夜）", rows[self.b]["reasons"])
        self.assertAlmostEqual(rows[self.a]["score"] - rows[self.b]["score"], 0.7)
        morning = NOW.astimezone(timezone(timedelta(hours=8)))
        rows = {row["key"]: row for row in mixes.generate(self.conn, {}, now=morning)["items"]}
        self.assertIn("常在当前时段收听（上午）", rows[self.b]["reasons"])
        self.assertAlmostEqual(rows[self.b]["score"] - rows[self.a]["score"], 0.5)
        self.assertTrue(all("常在当前时段" not in reason
                            for row in self.mix(mode="random")["items"] for reason in row["reasons"]))

    def test_context_exports_only_behavior_summary_collection_names_and_counts(self):
        self.record(self.event("private-event", nav_id="nav-a", device="synthetic-credential",
                               scene="写代码", local_hour=23, offline=True, source="offline",
                               repeat_count=1, seek_back_count=2, lyrics_opened=True))
        self.add_collection("粤语", description="/private/collection-description")
        mixes.feedback(self.conn, self.a, "like", note="/private/feedback-note", server_key=self.server)
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[song("linked", title="甲")]), ensure_ascii=False))
        catalog.import_qq(self.conn, qq)
        mixes.feedback(self.conn, "qq:linked", "fit", scene="写代码", server_key=self.server)
        raw = self.cli("context", "--scene", "写代码")
        for private in ('"path"', "/private/", "nav_id", "nav-a", "synthetic-credential", "private-event", "col_"):
            self.assertNotIn(private, raw)
        rows = {row["key"]: row for row in json.loads(raw)["items"]}
        self.assertEqual(rows["qq:linked"]["play_count"], 5)
        self.assertEqual(rows["qq:linked"]["collections"], ["粤语"])
        self.assertEqual(rows["qq:linked"]["feedback_history_count"], 2)
        self.assertEqual(rows["qq:linked"]["behavior"], {
            "sessions": 1, "online_plays": 0, "offline_plays": 1, "total_listened_ms": 100_000,
            "completion_rate": 1.0, "quick_skips": 0, "replays": 1, "seek_backs": 2, "lyrics_views": 1,
            "time_buckets": {"late_night": 1}, "scene_plays": {"coding": 1},
        })
        self.assertIsNone(rows[self.b]["behavior"])
        self.assertEqual(rows[self.b]["collections"], [])
        self.assertEqual(rows[self.b]["feedback_history_count"], 0)

    def test_classification_and_scene_use_collection_labels(self):
        names = ("写代码", "粤语", "粤语歌", "待分类/运动")
        direct = organize.labels(self.tracks["nav-a"], [], {}, user_collections=names)
        self.assertEqual([(row["tag"], row["source"], row["confidence"], row["evidence"]) for row in direct],
                         [("写代码", "collection", 0.92, "写代码"), ("粤语", "collection", 0.92, "粤语")])
        for name in names:
            self.add_collection(name)
        classified = json.loads(self.cli("classify", "--tag", "粤语"))
        self.assertEqual(classified["groups"], {"activity": {"写代码": 1}, "language": {"粤语": 1}})
        self.assertEqual(classified["items"][0]["labels"], direct)
        self.assertEqual(self.mix(labels=["粤语"])["items"][0]["key"], self.a)
        self.assertIn("个人收藏集分类 · 写代码，可能适合", self.rows(scene="写代码")[self.a]["reasons"])

    def test_qq_only_telemetry_follows_active_account_in_mixes_and_context(self):
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[song("unlinked", title="No local recording")])))
        catalog.import_qq(self.conn, qq)
        key = "qq:unlinked"
        track, = [row for row in catalog.tracks(self.conn) if row["key"] == key]
        self.assertIsNone(track["server_key"])
        self.record(self.event("qq-only", key=key))
        spec = {"exclude_recent_days": 2}
        self.assertEqual(mixes.generate(self.conn, spec, tracks=[track], now=NOW)["items"], [])
        self.assertEqual(telemetry.record_batch(
            self.conn, "other", [self.event("foreign", key=key, listened_ms=0, end_reason="select_other")],
        )["recorded"], 1)
        for server_key, expected in ((self.server, []), ("other", [key]), (None, [key])):
            with self.subTest(server_key=server_key):
                result = mixes.generate(self.conn, spec, tracks=[track], now=NOW, server_key=server_key)
                self.assertEqual([item["key"] for item in result["items"]], expected)
        rows = {row["key"]: row for row in json.loads(self.cli("context"))["items"]}
        self.assertEqual(rows[key]["play_count"], 1)
        self.assertEqual(rows[key]["behavior"]["sessions"], 1)
        self.assertEqual(rows[key]["behavior"]["quick_skips"], 0)

    def test_collection_labels_for_shared_qq_tracks_follow_account(self):
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[song("unlinked", title="No local recording")])))
        catalog.import_qq(self.conn, qq)
        key = "qq:unlinked"
        collections.create(self.conn, "粤语", server_key="other")
        collections.add_track(self.conn, "粤语", key, server_key="other")
        self.assertEqual(mixes.generate(self.conn, {"labels": ["粤语"]}, server_key=self.server)["items"], [])
        self.assertEqual([row["key"] for row in mixes.generate(
            self.conn, {"labels": ["粤语"]}, server_key="other",
        )["items"]], [key])
        self.assertEqual(json.loads(self.cli("classify", "--tag", "粤语"))["items"], [])
