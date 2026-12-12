import argparse
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from melo_vault import catalog, db, mixes
from tests.test_catalog import child, playlist, snapshot, song


NOW = datetime(2026, 2, 7, tzinfo=UTC)


class MixTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.conn = db.connect(self.root / "home")
        self.addCleanup(self.conn.close)

    def import_snapshot(self, raw):
        for entry in raw["playlists"]:
            entry["song_count"] = sum(
                entry["playlist_id"] in track["existing_playlists"] for track in raw["songs"]
            )
        path = self.root / "snapshot.json"
        path.write_text(json.dumps(raw, ensure_ascii=False))
        catalog.import_qq(self.conn, path)

    def add_nav(self, *tracks):
        catalog.sync_tracks(self.conn, "test-server", list(tracks))

    def key(self, nav_id):
        return next(row["nav_key"] for row in catalog.tracks(self.conn) if row["nav_id"] == nav_id)

    def results(self, spec, *, now=NOW):
        return mixes.generate(self.conn, spec, now=now)

    def keys(self, spec, *, now=NOW):
        return [row["key"] for row in self.results(spec, now=now)["items"]]

    def seed_history(self):
        self.import_snapshot(snapshot(
            "earlier",
            playlists=[playlist("toefl", "TOEFL进行曲"), playlist("sing", "我能唱的歌"),
                       playlist("liked", "我喜欢", liked=True)],
            songs=[
                song("a", title="甲", lists=("toefl", "sing", "liked")),
                song("b", title="乙", lists=("toefl", "sing", "liked")),
                song("c", title="丙", lists=("toefl", "sing", "liked")),
                song("d", title="丁", lists=("sing", "liked")),
            ],
        ))
        self.import_snapshot(snapshot(
            "latest", when="2026-02-01T00:00:00Z",
            playlists=[playlist("toefl", "TOEFL进行曲"), playlist("omscs", "OMSCS"),
                       playlist("liked", "我喜欢", liked=True)],
            songs=[
                song("a", title="甲", lists=("toefl", "liked")),
                song("b", title="乙", lists=("toefl", "omscs", "liked")),
                song("c", title="丙", lists=("toefl",)),
                song("d", title="丁", lists=("liked",)),
            ],
        ))

    def test_chinese_lists_current_history_latest_likes_and_exclusion(self):
        self.seed_history()
        raw = "从「TOEFL进行曲」挑出我喜欢、但没放进「OMSCS」的歌"
        self.assertEqual(self.keys(mixes.parse(self.conn, raw)), ["qq:a"])
        raw = "从以前的「我能唱的歌」只挑我喜欢的"
        self.assertEqual(set(self.keys(mixes.parse(self.conn, raw))), {"qq:a", "qq:b", "qq:d"})
        raw = "从以前的「我能唱的歌」且在「OMSCS」的歌"
        self.assertEqual(self.keys(mixes.parse(self.conn, raw)), ["qq:b"])
        self.assertEqual(self.keys({
            "include_history": ["我能唱的歌"], "include_current": ["我喜欢"],
            "exclude_history": ["TOEFL进行曲"],
        }), ["qq:d"])

    def test_chinese_study_uses_reference_and_combined_recency(self):
        self.seed_history()
        self.add_nav(child("nav-a", title="甲", played="2026-02-04T00:00:00Z", playCount=9))
        raw = "准备 OMSCS，参考以前备考托福时收藏的歌，避开最近7天听过的"
        result = self.results(mixes.parse(self.conn, raw))
        self.assertEqual(result["spec"]["scene"], "study")
        self.assertEqual(result["spec"]["exclude_recent_days"], 7)
        self.assertNotIn("qq:a", [row["key"] for row in result["items"]])
        self.assertEqual(result["items"][0]["key"], "qq:b")
        self.assertTrue(any("参考历史收藏" in reason for reason in result["items"][0]["reasons"]))
        self.assertTrue(any("缺少播放时间" in warning for warning in result["warnings"]))

    def test_coding_instrumental_minutes_unknown_duration_and_no_acoustic_guess(self):
        self.add_nav(
            child("known", title="有流派", genre="Instrumental", duration=1799, path="/private/song"),
            child("no-length", title="无时长", genre="Instrumental"),
            child("title-only", title="纯音乐", album="纯音乐", duration=1200),
        )
        result = self.results(mixes.parse(self.conn, "来半小时适合写代码的纯音乐"))
        self.assertEqual([row["nav_id"] for row in result["items"]], ["known"])
        self.assertEqual(result["spec"]["scene"], "coding")
        self.assertEqual(result["spec"]["target_minutes"], 30)
        self.assertTrue(any("缺时长" in warning for warning in result["warnings"]))
        self.assertIn("纯音乐依据 · 曲库流派标签", result["items"][0]["reasons"])
        self.assertNotIn("/private/song", json.dumps(result))

    def test_exact_versions_album_genre_artist_and_count(self):
        self.add_nav(
            child("studio", title="重复歌名", album="录音室", genre="Jazz", duration=200),
            child("other", title="重复歌名", album="合辑", genre="Jazz", duration=200),
            child("live", title="重复歌名（现场版）", album="现场", genre="Rock", duration=100),
        )
        raw = "来一首《重复歌名》，专辑「录音室」，歌手「歌手」，流派「爵士」"
        self.assertEqual(self.keys(mixes.parse(self.conn, raw)), [])
        self.assertEqual(self.keys(mixes.parse(self.conn, raw.replace("爵士", "Jazz"))), [self.key("studio")])
        self.assertEqual(
            self.keys(mixes.parse(self.conn, "来一首《重复歌名（现场版）》")), [self.key("live")]
        )
        self.assertEqual(
            self.keys({"titles": ["重复歌名"], "exclude_albums": ["合辑"]}), [self.key("studio")]
        )

    def test_mood_feedback_isolation_reset_and_learning_across_artists(self):
        self.add_nav(
            child("preferred", title="标注曲目", artist="乐队甲", genre="Ambient"),
            child("similar", title="同乐队未标注", artist="乐队甲", genre="Pop"),
            child("other", title="另一乐队", artist="乐队乙", genre="EDM"),
        )
        relax = mixes.parse(self.conn, "来点适合放松的歌")
        workout = mixes.parse(self.conn, "来点适合跑步的歌")
        self.assertEqual(self.keys(relax)[0], self.key("preferred"))
        self.assertEqual(self.keys(workout)[0], self.key("other"))
        preferred, other = self.key("preferred"), self.key("other")
        before = self.keys(workout, now=datetime.now(UTC))
        mixes.feedback(self.conn, preferred, "avoid", scene="放松")
        mixes.feedback(self.conn, other, "fit", scene="放松")
        after = datetime.now(UTC)
        self.assertEqual(self.keys(relax, now=after)[0], other)
        self.assertNotIn(preferred, self.keys(relax, now=after))
        self.assertEqual(self.keys(workout, now=after), before)
        mixes.feedback(self.conn, preferred, "reset", scene="relax")
        mixes.feedback(self.conn, other, "reset", scene="relax")
        self.assertEqual(self.keys(relax, now=datetime.now(UTC))[0], preferred)
        mixes.feedback(self.conn, preferred, "fit", scene="写代码")
        rows = self.results({"scene": "coding", "keys": [self.key("similar"), other]},
                            now=datetime.now(UTC))["items"]
        self.assertEqual(rows[0]["key"], self.key("similar"))
        self.assertTrue(any("共享歌手" in reason for reason in rows[0]["reasons"]))

    def test_alias_annotations_feedback_and_transaction_rollback(self):
        self.add_nav(child("nav-a", duration=150))
        nav = self.key("nav-a")
        mixes.annotate(self.conn, nav, tags=["器乐"], note="合成测试备注")
        mixes.feedback(self.conn, nav, "like")
        self.import_snapshot(snapshot())
        self.add_nav(child("nav-a", duration=150))
        now = datetime.now(UTC)
        result = self.results({"liked_only": True, "instrumental_only": True}, now=now)
        item = result["items"][0]
        self.assertEqual(item["key"], "qq:mid-a")
        self.assertEqual(item["annotations"][0]["track_key"], nav)
        self.assertEqual(item["annotations"][0]["source"], "manual")
        self.assertEqual(item["annotations"][0]["note"], "合成测试备注")
        self.assertIn("手工喜欢", item["reasons"])
        self.conn.execute("BEGIN")
        mixes.feedback(self.conn, "qq:mid-a", "reset")
        self.assertEqual(self.keys({"liked_only": True}, now=now), [])
        self.conn.rollback()
        self.assertEqual(self.keys({"liked_only": True}, now=now), ["qq:mid-a"])

    def test_temporary_feedback_expires_and_other_scenes_remain_visible(self):
        self.add_nav(child())
        key = self.key("nav-a")
        mixes.feedback(self.conn, key, "snooze", scene="learning", days=2)
        now = datetime.now(UTC)
        self.assertEqual(self.keys({"scene": "learning"}, now=now), [])
        self.assertEqual(self.keys({"scene": "workout"}, now=now), [key])
        self.assertEqual(self.keys({"scene": "learning"}, now=now + timedelta(days=3)), [key])
        mixes.feedback(self.conn, key, "skip")
        self.assertIn("按手工跳过反馈暂时降序", self.results({}, now=datetime.now(UTC))["items"][0]["reasons"])
        self.assertNotIn("按手工跳过反馈暂时降序",
                         self.results({}, now=now + timedelta(days=3))["items"][0]["reasons"])

    def test_listening_and_backend_counts_are_not_summed_and_early_stop_fades(self):
        self.add_nav(child("nav-a", playCount=7, played="2026-01-01T00:00:00Z"))
        listening = SimpleNamespace(signals=lambda conn, server: {
            "nav-a": {"last_seen": "2026-02-06T00:00:00Z", "plays": 4, "early_stops": 2}
        })
        with (patch("melo_vault.mixes.find_spec", return_value=object()),
              patch.dict(sys.modules, {"melo_vault.listening": listening}),
              patch("melo_vault.listening", listening, create=True)):
            row = self.results({})["items"][0]
            self.assertIn("已记录播放 7 次", row["reasons"])
            self.assertTrue(any("早停信号" in reason for reason in row["reasons"]))
            self.assertEqual(self.keys({"exclude_recent_days": 3}), [])
            later = self.results({}, now=NOW + timedelta(days=16))["items"][0]
            self.assertFalse(any("早停" in reason for reason in later["reasons"]))

    def test_save_list_and_reload_run_on_live_catalog_with_stable_playlist_identity(self):
        self.seed_history()
        saved = mixes.save(self.conn, "方案", {"include_current": ["TOEFL进行曲"], "liked_only": True})
        self.assertEqual(mixes.names(self.conn), ["方案"])
        self.assertEqual(mixes.load(self.conn, "方案"), saved["spec"])
        self.assertEqual(set(self.keys(saved["spec"])), {"qq:a", "qq:b"})
        self.import_snapshot(snapshot(
            "renamed", when="2026-02-05T00:00:00Z",
            playlists=[playlist("toefl", "考试歌单"), playlist("liked", liked=True)],
            songs=[song("c", title="丙", lists=("toefl", "liked"))],
        ))
        self.assertEqual(self.keys(mixes.load(self.conn, "方案")), ["qq:c"])

    def test_cold_start_and_missing_audio_are_visible_without_writing(self):
        before = self.conn.total_changes
        self.assertEqual(mixes.names(self.conn), [])
        self.assertEqual(self.results({})["warnings"], ["曲库还没有曲目"])
        self.assertEqual(self.conn.total_changes, before)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM sqlite_schema WHERE name LIKE 'mix_%'").fetchone())
        self.import_snapshot(snapshot())
        result = self.results({"scene": "coding"})
        self.assertFalse(result["items"][0]["playable"])
        self.assertIn("场景适配未知", result["items"][0]["reasons"])
        self.assertTrue(any("没有可用音源" in warning for warning in result["warnings"]))
        self.assertEqual(self.keys({"playable_only": True}), [])

    def test_discovery_favorites_and_daily_rotation(self):
        self.add_nav(child("favorite", starred=True, playCount=8, played="2026-01-01T00:00:00Z"))
        self.add_nav(*(child(f"fresh-{index}", artist=f"歌手{index}") for index in range(10)))
        favorite = self.key("favorite")
        self.assertEqual(self.keys({"mode": "favorites"})[0], favorite)
        explicit = {"mode": "discover", "limit": 3, "seed": "持续探索"}
        implicit = {"mode": "discover", "limit": 3}
        self.assertNotIn(favorite, self.keys(explicit))
        self.assertEqual(self.keys(explicit), self.keys(explicit, now=NOW + timedelta(days=1)))
        self.assertNotEqual(self.keys(implicit), self.keys(implicit, now=NOW + timedelta(days=1)))

    def test_revisit_references_history_and_duration_prefers_fitting_tracks(self):
        self.seed_history()
        self.add_nav(
            child("overlong", title="长曲", duration=3000, userRating=5),
            child("short-1", title="短曲甲", duration=900),
            child("short-2", title="短曲乙", duration=900),
        )
        revisit = self.results(mixes.parse(self.conn, "重温旧收藏"))
        self.assertTrue(revisit["items"][0]["key"].startswith("qq:"))
        self.assertIn("重温历史 QQ 收藏", revisit["items"][0]["reasons"])
        timed = self.results({"target_minutes": 30, "playable_only": True})
        self.assertEqual({row["nav_id"] for row in timed["items"]}, {"short-1", "short-2"})
        self.assertEqual(timed["warnings"], [])

    def test_artist_diversity_dampens_repetition(self):
        self.add_nav(
            child("top", artist="重复", userRating=5),
            child("next", artist="重复", userRating=4),
            child("different", artist="不同", userRating=4),
        )
        rows = self.results({"limit": 2})["items"]
        self.assertEqual([row["nav_id"] for row in rows], ["top", "different"])

    def test_unknown_hard_constraints_invalid_types_and_ambiguous_lists(self):
        self.import_snapshot(snapshot(playlists=[playlist("list-a"), playlist("another")]))
        for bad in ({"bad": True}, {"limit": True}, {"liked_only": 1}, {"include_history": "练习"},
                    {"target_minutes": float("nan")}, {"target_minutes": True},
                    {"scene": []}, {"genres": [False]}, {"exclude_recent_days": -1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.results(bad)
        for raw in ("适合写代码，必须没有鼓", "纯音乐且不含钢琴", "半小时或两分钟", "从「练习」或「另一张」", "只参考以前的「练习」"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                mixes.parse(self.conn, raw)
        with self.assertRaisesRegex(ValueError, "重名"):
            self.results({"include_current": ["练习"]})
        self.assertEqual(self.keys({"include_current": ["id:list-a"]}), ["qq:mid-a"])

    def test_cli_registered_handlers_render_and_reject_invalid_json(self):
        parser = argparse.ArgumentParser()
        mixes.register(parser.add_subparsers(required=True))

        def invoke(*argv):
            args = parser.parse_args(argv)
            return args, args.handler(args, self.conn)

        self.add_nav(child("example", title="合成曲名", genre="Instrumental"))
        args, result = invoke("mix", "推荐一首纯音乐", "--save", "曲库方案", "--playable")
        self.assertIn("合成曲名", args.renderer(result))
        self.assertEqual(result["saved"], "曲库方案")
        self.assertEqual(invoke("mixes", "list")[1], ["曲库方案"])
        self.assertTrue(invoke("mixes", "show", "曲库方案")[1]["instrumental_only"])
        self.assertEqual(invoke("mixes", "run", "曲库方案")[1], invoke("mix", "--name", "曲库方案")[1])
        key = self.key("example")
        self.assertTrue(invoke("annotate", key, "--tag", "编程")[1]["ok"])
        self.assertTrue(invoke("feedback", key, "fit", "--scene", "coding")[1]["ok"])
        rule = self.root / "mix.json"
        rule.write_text('{"limit": 1, "limit": 2}')
        with self.assertRaises(ValueError):
            invoke("mix", "--spec", str(rule))
        rule.write_text('{"limit": 1, "instrumental_only": true}')
        self.assertEqual(invoke("mix", "--spec", str(rule))[1]["items"][0]["key"], key)
