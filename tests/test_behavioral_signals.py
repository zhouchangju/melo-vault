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
from tests.test_catalog import child, snapshot, song

NOW = datetime(2026, 3, 10, 23, tzinfo=UTC)


class BehavioralSignalsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())) / "home"
        self.conn = self.enterContext(closing(db.connect(self.home)))
        self.server = "synthetic"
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
        entry = collections.create(self.conn, name, **kwargs)
        collections.add_track(self.conn, entry["collection_id"], self.a, note="/private/collection-note")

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
        mixes.feedback(self.conn, self.a, "like", note="/private/feedback-note")
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[song("linked", title="甲")]), ensure_ascii=False))
        catalog.import_qq(self.conn, qq)
        mixes.feedback(self.conn, "qq:linked", "fit", scene="写代码")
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
