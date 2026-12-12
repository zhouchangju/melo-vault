import argparse
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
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

    def test_historical_fallback_reused_names_and_saved_rules(self):
        self.import_snapshot(snapshot("early", playlists=[
            playlist("archived", "旧日练习"), playlist("old", "合唱备选"), playlist("year", "1999"),
            playlist("new", "原名"),
        ], songs=[
            song("one", lists=("archived", "old", "year")), song("two", lists=("archived",)),
        ]))
        self.import_snapshot(snapshot("latest", when="2026-02-02T00:00:00Z", playlists=[
            playlist("new", "合唱备选"), playlist("except", "新计划"), playlist("liked", liked=True),
        ], songs=[
            song("one", lists=("liked",)), song("two", lists=("liked", "except")),
            song("three", lists=("liked", "new")),
        ]))
        result = self.results(mixes.parse(self.conn, "从「旧日练习」挑出我喜欢、但没放进「新计划」的歌"))
        self.assertEqual([item["key"] for item in result["items"]], ["qq:one"])
        self.assertEqual(result["spec"]["include_history"], ["id:archived"])
        self.assertEqual(result["spec"]["include_current"], [])
        self.assertIn("历史歌单归属 · 旧日练习", result["items"][0]["reasons"])
        self.assertEqual(self.keys(mixes.parse(self.conn, "从当前的「旧日练习」挑我喜欢的")), [])
        self.assertEqual(self.keys({"include_current": ["旧日练习"]}), [])
        self.assertEqual(
            set(self.keys({"include_history": ["旧日练习"], "exclude_current": ["旧日练习"]})),
            {"qq:one", "qq:two"},
        )
        self.assertEqual(self.keys(mixes.parse(self.conn, "从「合唱备选」挑我喜欢的")), ["qq:three"])
        self.assertEqual(self.keys(mixes.parse(self.conn, "从以前的「1999」只挑我喜欢的")), ["qq:one"])
        history = mixes.parse(self.conn, "从以前的「合唱备选」只挑我喜欢的")
        self.assertEqual(self.keys(history), ["qq:one"])
        self.assertEqual(self.keys({"include_history": ["id:new"]}), ["qq:three"])
        mixes.save(self.conn, "历史方案", history)
        self.import_snapshot(snapshot("renamed", when="2026-02-04T00:00:00Z", playlists=[
            playlist("new", "合唱现用"), playlist("liked", liked=True),
        ], songs=[song("one", lists=("liked",)), song("four", lists=("new", "liked"))]))
        self.assertEqual(self.keys(mixes.load(self.conn, "历史方案")), ["qq:one"])

    def test_empty_current_playlist_does_not_fall_back_to_history(self):
        self.import_snapshot(snapshot())
        self.import_snapshot(snapshot("empty", when="2026-02-04T00:00:00Z", songs=[]))
        result = self.results(mixes.parse(self.conn, "从「练习」选歌"))
        self.assertEqual(result["items"], [])
        self.assertEqual(result["spec"]["include_current"], ["id:list-a"])

    def test_historical_collision_needs_an_id_but_current_name_is_unique(self):
        self.import_snapshot(snapshot("early", playlists=[playlist("old"), playlist("new")], songs=[
            song("one", lists=("old",)), song("two", lists=("new",)),
        ]))
        self.import_snapshot(snapshot("latest", when="2026-02-02T00:00:00Z",
                                      playlists=[playlist("new")], songs=[song("two", lists=("new",))]))
        with self.assertRaises(ValueError):
            mixes.parse(self.conn, "从以前的「练习」选歌")
        self.assertEqual(self.keys(mixes.parse(self.conn, "从当前的「练习」选歌")), ["qq:two"])
        self.assertEqual(self.keys(mixes.parse(self.conn, "从以前的「id:old」选歌")), ["qq:one"])

    def test_casual_requests_use_exact_catalog_entities_and_keep_small_limits(self):
        self.import_snapshot(snapshot(playlists=[playlist("list-a", "收集册")]))
        self.add_nav(
            child("one", title="深蓝", artist="合成乐手"),
            child("two", title="微光", artist="合成乐手"),
            child("title", title="一首旧收藏里的歌"),
            child("prefix", title="来不及的告白"),
            *(child(f"extra-{index}", title=f"额外曲目{index}") for index in range(8)),
        )
        for raw, count in (("随便来几首", 5), ("来几首经典老歌", 5), ("我想听一首合成乐手", 1)):
            with self.subTest(raw=raw):
                self.assertEqual(len(self.keys(mixes.parse(self.conn, raw))), count)
        self.assertEqual(set(self.keys(mixes.parse(self.conn, "合成乐手"))), {self.key("one"), self.key("two")})
        self.assertEqual(self.keys(mixes.parse(self.conn, "深蓝")), [self.key("one")])
        self.assertEqual(self.keys(mixes.parse(self.conn, "一首旧收藏里的歌")), [self.key("title")])
        self.assertEqual(self.keys(mixes.parse(self.conn, "来不及的告白")), [self.key("prefix")])
        self.assertEqual(self.keys(mixes.parse(self.conn, "收集册")), ["qq:mid-a"])
        drive = mixes.parse(self.conn, "给我来一些适合晚上开车的歌")
        self.assertEqual(drive["scene"], "night_drive")
        for raw in ("不要合成乐手", "我想听一首合成乐手但不要鼓", "别随便来几首", "今晚开车的歌，但必须无鼓"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                mixes.parse(self.conn, raw)

    def test_artist_request_only_prefers_artist_over_retired_playlist(self):
        self.import_snapshot(snapshot("early", playlists=[playlist("gone", "虚构乐手")],
                                      songs=[song("playlist-song", lists=("gone",))]))
        self.import_snapshot(snapshot("middle", when="2026-02-02T00:00:00Z", playlists=[playlist("active")], songs=[
            song("artist-song", artists=["虚构乐手"], lists=("active",)),
        ]))
        self.assertEqual(self.keys(mixes.parse(self.conn, "我想听一首虚构乐手的歌")), ["qq:artist-song"])
        self.assertEqual(self.keys(mixes.parse(self.conn, "推荐虚构乐手的歌")), ["qq:artist-song"])
        self.assertEqual(self.keys(mixes.parse(self.conn, "从「虚构乐手」的歌单里选三首")), ["qq:playlist-song"])
        self.assertEqual(mixes.parse(self.conn, "从「虚构乐手」的歌单里选三首")["limit"], 3)
        with self.assertRaisesRegex(ValueError, "同名类型"):
            mixes.parse(self.conn, "虚构乐手")
        self.import_snapshot(snapshot("latest", when="2026-02-03T00:00:00Z",
                                      playlists=[playlist("returned", "虚构乐手")], songs=[]))
        with self.assertRaisesRegex(ValueError, "同名类型"):
            mixes.parse(self.conn, "我想听一首虚构乐手的歌")
        self.assertEqual(self.keys(mixes.parse(self.conn, "歌手「虚构乐手」")), ["qq:artist-song"])

    def test_casual_modes_and_soft_commute_preference(self):
        self.add_nav(child("loud", title="舞曲", genre="EDM"), child("soft", title="氛围曲", genre="Ambient"))
        old = mixes.parse(self.conn, "看看经典老歌")
        random = mixes.parse(self.conn, "随便听听")
        commute = self.results(mixes.parse(self.conn, "下班路上听，轻一点"))
        self.assertEqual(old["mode"], "old")
        self.assertEqual(random["mode"], "random")
        self.assertEqual(commute["spec"]["scene"], "commute")
        self.assertTrue(commute["spec"]["prefer_steady"])
        self.assertEqual([item["nav_id"] for item in commute["items"]], ["soft", "loud"])
        self.assertTrue(any("平稳偏好" in reason for reason in commute["items"][0]["reasons"]))
        for raw in ("下班路上听，轻一点但不要鼓", "看看经典老歌，避开钢琴", "随便听听但只能粤语"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                mixes.parse(self.conn, raw)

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

    def test_history_only_supports_soft_scene_and_voice_reasons(self):
        self.import_snapshot(snapshot("early", playlists=[playlist("ambient", "器乐与氛围")],
                                      songs=[song(lists=("ambient",))]))
        self.import_snapshot(snapshot("latest", when="2026-02-02T00:00:00Z", playlists=[], songs=[]))
        self.add_nav(
            child("unknown", title="未知曲目"),
            child("file", title="看起来像器乐", path="/private/纯音乐.mp3"),
        )
        result = self.results({"scene": "coding", "prefer_less_vocals": True})
        item = result["items"][0]
        self.assertEqual(item["key"], "qq:mid-a")
        self.assertTrue(any("器乐与氛围" in reason and "线索" in reason for reason in item["reasons"]))
        self.assertTrue(any("人声信息未知" in warning for warning in result["warnings"]))
        self.assertEqual(self.keys({"instrumental_only": True}), [])
        self.assertTrue(all("人声信息未知" in item["reasons"] for item in result["items"][1:]))

    def test_timed_coding_sequence_and_json_use_voice_and_energy_evidence(self):
        self.add_nav(
            *(child(f"bright-{index}", title=f"亮曲 {index}", artist=f"甲 {index}", duration=240, genre="EDM")
              for index in range(15)),
            *(child(f"steady-{index}", title=f"缓曲 {index}", artist=f"乙 {index}", duration=240, genre="Ambient")
              for index in range(15)),
            child("voice", title="已标注为人声", duration=240, userRating=5),
            child("missing-time", title="时长未知", genre="Ambient"),
        )
        mixes.annotate(self.conn, self.key("voice"), tags=["人声"], scene="coding")
        for index in range(15):
            mixes.annotate(self.conn, self.key(f"bright-{index}"), tags=["少人声"], scene="coding")
            mixes.feedback(self.conn, self.key(f"steady-{index}"), "fit", scene="less_vocals")
        now = datetime.now(UTC)
        raw = "给我生成一个两小时的编程歌单，尽量少人声，前半段提神，后半段平稳"
        spec = mixes.parse(self.conn, raw)
        alternate = {"scene": "coding", "target_minutes": 120, "prefer_less_vocals": True,
                     "energy_sequence": ["energizing", "steady"]}
        result = self.results(spec, now=now)
        self.assertEqual(result, self.results(alternate, now=now))
        self.assertEqual(sum(row["duration"] for row in result["items"]), 7200)
        self.assertTrue(all(row["nav_id"].startswith("bright-") for row in result["items"][:15]))
        self.assertTrue(all(row["nav_id"].startswith("steady-") for row in result["items"][15:]))
        self.assertTrue(any("前半段" in reason for reason in result["items"][0]["reasons"]))
        self.assertTrue(any("后半段" in reason for reason in result["items"][-1]["reasons"]))
        self.assertTrue(any("缺时长" in warning for warning in result["warnings"]))
        self.assertEqual(self.keys({"instrumental_only": True}, now=now), [])

    def test_timed_coding_reports_insufficient_or_unknown_evidence(self):
        self.add_nav(child("unknown", duration=200), child("missing"))
        result = self.results({
            "scene": "coding", "target_minutes": 120, "prefer_less_vocals": True,
            "energy_sequence": ["energizing", "steady"], "limit": 1,
        })
        self.assertEqual([row["nav_id"] for row in result["items"]], ["unknown"])
        for hint in ("人声信息未知", "前半段", "后半段", "缺时长", "目标 120"):
            self.assertTrue(any(hint in warning for warning in result["warnings"]), hint)
        for raw in ("两小时编程歌单，必须少人声", "两小时编程歌单，前半段提神，后半段不能有鼓"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                mixes.parse(self.conn, raw)
        with self.assertRaises(ValueError):
            self.results({"energy_sequence": ["energizing", "steady"]})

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

    def test_scene_note_is_not_a_positive_rating(self):
        self.add_nav(child("track", title="配乐", artist="乐队"))
        key = self.key("track")
        spec = {"scene": "study"}
        before = self.results(spec)["items"][0]
        mixes.annotate(self.conn, key, scene="study", note="非常不适合，一听就分心")
        current = self.results(spec, now=datetime.now(UTC))["items"][0]
        self.assertEqual(current["annotations"][0]["note"], "非常不适合，一听就分心")
        self.assertEqual(current["score"], before["score"])
        self.assertNotIn("手工场景标注", current["reasons"])

    def test_preference_reasons_require_other_eligible_recordings(self):
        self.add_nav(
            child("preferred", title="收藏曲目", artist="合成乐队", starred=True),
            child("related", title="同乐队曲目", artist="合成乐队"),
        )
        preferred, related = self.key("preferred"), self.key("related")
        reasons = {row["key"]: row["reasons"] for row in self.results({})["items"]}
        self.assertFalse(any("共享歌手" in reason for reason in reasons[preferred]))
        self.assertTrue(any("共享歌手" in reason for reason in reasons[related]))
        mixes.feedback(self.conn, preferred, "dislike", scene="coding")
        mixes.annotate(self.conn, preferred, tags=["器乐"], scene="coding")
        now = datetime.now(UTC)
        rows = self.results({"scene": "coding"}, now=now)["items"]
        self.assertEqual([row["key"] for row in rows], [related])
        self.assertFalse(any("共享歌手" in reason for reason in rows[0]["reasons"]))
        other_scene = {row["key"]: row for row in self.results({"scene": "study"}, now=now)["items"]}
        self.assertEqual(other_scene[preferred]["annotations"], [])
        self.assertTrue(any("共享歌手" in reason for reason in other_scene[related]["reasons"]))

    def test_annotation_correction_is_reversible_and_keeps_note_and_alias(self):
        self.add_nav(child("nav-a"))
        alias = self.key("nav-a")
        mixes.annotate(self.conn, alias, tags=["器乐"], note="原始备注")
        recorded = datetime.now(UTC)
        self.import_snapshot(snapshot())
        self.add_nav(child("nav-a"))
        key = "qq:mid-a"
        entries = mixes.annotations(self.conn, key)
        annotation_id = entries[0]["annotation_id"]
        mixes.set_annotation_enabled(self.conn, key, annotation_id, enabled=False)
        self.assertEqual(self.keys({"instrumental_only": True}, now=datetime.now(UTC)), [])
        self.assertEqual(self.keys({"instrumental_only": True}, now=recorded), [key])
        entry = mixes.annotations(self.conn, key)[0]
        self.assertEqual((entry["enabled"], entry["track_key"], entry["note"]), (False, alias, "原始备注"))
        mixes.set_annotation_enabled(self.conn, alias, annotation_id, enabled=True)
        self.assertEqual(self.keys({"instrumental_only": True}, now=datetime.now(UTC)), [key])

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
        signals = {
            "nav-a": {"last_seen": "2026-02-06T00:00:00Z", "plays": 4, "early_stops": 2,
                      "early_stop_times": ["2026-02-06T00:00:00Z", "2026-02-04T00:00:00Z"]}
        }
        with patch("melo_vault.listening.signals", return_value=signals):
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
        annotation_id = str(invoke("annotate", key, "--tag", "编程")[1]["annotation_ids"][0])
        self.assertTrue(invoke("annotations", key)[1][0]["enabled"])
        self.assertFalse(invoke("annotate", key, "--disable", annotation_id)[1]["enabled"])
        self.assertTrue(invoke("annotate", key, "--enable", annotation_id)[1]["enabled"])
        self.assertTrue(invoke("feedback", key, "fit", "--scene", "coding")[1]["ok"])
        rule = self.root / "mix.json"
        rule.write_text('{"limit": 1, "limit": 2}')
        with self.assertRaises(ValueError):
            invoke("mix", "--spec", str(rule))
        rule.write_text('{"limit": 1, "instrumental_only": true}')
        self.assertEqual(invoke("mix", "--spec", str(rule))[1]["items"][0]["key"], key)
