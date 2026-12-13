import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from melo_vault import catalog, db, mixes
from tests.test_catalog import child, playlist, snapshot, song

NOW = datetime(2026, 2, 7, tzinfo=UTC)


class MixLanguageTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "qq.json"
        self.conn = db.connect(Path(scratch.name) / "home")
        self.addCleanup(self.conn.close)
        self.import_snapshot(snapshot("old", playlists=[
            playlist("prep", "TOEFL进行曲"), playlist("sing", "我能唱的歌"),
            playlist("archived", "周杰伦"), playlist("ielts", "IELTS练习"),
        ], songs=[
            song("recent", title="近期曲", lists=("prep",)),
            song("archive", title="历史曲", lists=("sing", "archived", "ielts")),
        ]))
        self.import_snapshot(snapshot("new", when="2026-02-01T00:00:00Z", playlists=[
            playlist("prep", "TOEFL进行曲"), playlist("liked", "我喜欢", liked=True),
        ], songs=[
            song("recent", title="近期曲", lists=("prep",)),
            song("artist", title="歌手曲", artists=["周杰伦"], lists=("liked", "prep")),
            song("offline", title="缺音源", lists=("liked",)),
        ]))
        catalog.sync_tracks(self.conn, "synthetic", [
            child("recent", title="近期曲", played="2026-02-05T00:00:00Z", playCount=4),
            child("sad", title="伤感曲"),
            child("work", title="工作曲", genre="Ambient"),
            child("sing-genre", title="只有流派", genre="唱歌"),
            *(child(f"extra-{index}", title=f"普通曲{index}", artist=f"其他乐手{index}")
              for index in range(24)),
        ])
        self.annotate("sad", "忧伤")

    def import_snapshot(self, raw):
        for entry in raw["playlists"]:
            entry["song_count"] = sum(
                entry["playlist_id"] in track["existing_playlists"] for track in raw["songs"]
            )
        self.path.write_text(json.dumps(raw, ensure_ascii=False))
        catalog.import_qq(self.conn, self.path)

    def key(self, nav_id):
        return next(row["key"] for row in catalog.tracks(self.conn) if row["nav_id"] == nav_id)

    def annotate(self, nav_id, tag):
        with patch.object(mixes, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            mixes.annotate(self.conn, self.key(nav_id), tags=[tag])

    def result(self, text):
        return mixes.generate(self.conn, mixes.parse(self.conn, text), now=NOW)

    def test_study_reference_and_default_recency(self):
        result = self.result("帮我选一些适合准备 OMSCS 的歌，参考以前托福备考时的收藏，尽量避开最近听过的。")
        self.assertEqual(result["spec"]["scene"], "study")
        self.assertEqual(result["spec"]["prefer_history"], ["id:prep"])
        self.assertEqual(result["spec"]["exclude_recent_days"], 7)
        self.assertNotIn("qq:recent", {item["key"] for item in result["items"]})
        self.assertTrue(any("参考历史收藏" in reason for reason in result["items"][0]["reasons"]))
        other = self.result("适合复习的歌，参考以前 IELTS 备考时的收藏")
        self.assertEqual(other["spec"]["prefer_history"], ["id:ielts"])

    def test_casual_commute_phrase_keeps_the_scene_and_other_conditions(self):
        casual = self.result("通勤时听点轻松的，来五首，不要伤感")
        explicit = self.result("通勤，轻一点，来五首，不要伤感")
        self.assertEqual(casual["spec"], explicit["spec"])
        self.assertEqual(len(casual["items"]), 5)

    def test_singing_uses_collection_evidence(self):
        result = self.result("给我一些我自己可以唱的歌")
        self.assertEqual(result["spec"]["scene"], "singing")
        reasons = {item["key"]: item["reasons"] for item in result["items"]}
        self.assertIn("QQ 歌单名称线索 · 我能唱的歌", reasons["qq:archive"])
        genre_only = next(item for item in self.result("唱歌，三十首")["items"] if item["nav_id"] == "sing-genre")
        self.assertIn("场景适配未知", genre_only["reasons"])
        self.annotate("sing-genre", "可跟唱")
        annotated = next(item for item in self.result("唱歌，三十首")["items"] if item["nav_id"] == "sing-genre")
        self.assertIn("手工跟唱标签", annotated["reasons"])

    def test_artist_words_and_retired_playlist_are_distinct(self):
        for request in (
            "周杰伦的歌", "帮我找一首周杰伦的歌", "推荐两首周杰伦的歌，适合下班路上听",
            "播放周杰伦的歌但不要伤感",
        ):
            with self.subTest(request=request):
                result = self.result(request)
                self.assertEqual(result["spec"]["artists"], ["周杰伦"])
                self.assertEqual([item["key"] for item in result["items"]], ["qq:artist"])
        self.assertEqual(self.result("帮我找一首周杰伦的歌")["spec"]["limit"], 1)
        self.assertEqual(self.result("从以前的「周杰伦」选歌")["items"][0]["key"], "qq:archive")

    def test_likes_and_available_audio(self):
        self.assertEqual(
            {item["key"] for item in self.result("播放我喜欢的歌")["items"]},
            {"qq:artist", "qq:offline"},
        )
        result = self.result("只听能播放的歌")
        self.assertTrue(result["items"])
        self.assertTrue(result["spec"]["playable_only"])
        self.assertTrue(all(item["playable"] for item in result["items"]))

    def test_recency_and_old_collections(self):
        for request, days in (
            ("最近一个月没听过的老歌", 30),
            ("避开最近两周内播放过的歌，重温老歌", 14),
            ("过去半年没听过的老歌", 180),
        ):
            with self.subTest(request=request):
                result = self.result(request)
                self.assertEqual(result["spec"]["mode"], "old")
                self.assertEqual(result["spec"]["exclude_recent_days"], days)
                self.assertNotIn("qq:recent", {item["key"] for item in result["items"]})

    def test_work_open_request_and_commute_exclusion(self):
        work = self.result("给我一份适合工作时听的歌单")
        self.assertEqual(work["spec"]["scene"], "focus")
        ambient = next(item for item in work["items"] if item["nav_id"] == "work")
        self.assertTrue(any("场景有一定关联" in reason for reason in ambient["reasons"]))
        self.assertTrue(self.result("今天想听点什么")["items"])
        commute = self.result("给我来几首适合下班路上听的，不要伤感")
        self.assertEqual(commute["spec"]["scene"], "commute")
        self.assertEqual(commute["spec"]["limit"], 5)
        self.assertIn("伤感", commute["spec"]["exclude_labels"])
        self.assertNotIn(self.key("sad"), {item["key"] for item in commute["items"]})
        self.assertIn(self.key("sad"), {item["key"] for item in self.result("三十首")["items"]})
        self.assertNotIn(self.key("sad"), {
            item["key"] for item in self.result("三十首，别太伤感")["items"]
        })

    def test_concise_relax_requests(self):
        catalog.sync_tracks(self.conn, "synthetic", [
            child("instrumental", title="器乐曲", genre="Instrumental"),
        ])
        for request, limit, instrumental, exclude_sad in (
            ("来点轻松的歌", 20, False, False),
            ("来点放松的歌", 20, False, False),
            ("我想听放松的纯音乐", 20, True, False),
            ("来点轻松的歌，不要伤感", 20, False, True),
            ("来几首轻松的歌", 5, False, False),
            ("来三首轻松的歌曲", 3, False, False),
            ("想听点轻松的", 20, False, False),
            ("放点轻松的音乐", 20, False, False),
        ):
            with self.subTest(request=request):
                result = self.result(request)
                self.assertEqual(result["spec"]["scene"], "relax")
                self.assertEqual(result["spec"]["limit"], limit)
                self.assertEqual(result["spec"]["instrumental_only"], instrumental)
                self.assertEqual(result["spec"]["exclude_labels"], (
                    ["伤感", "忧伤", "难过", "sad"] if exclude_sad else []
                ))
                nav_ids = [item["nav_id"] for item in result["items"]]
                if instrumental:
                    self.assertEqual(nav_ids, ["instrumental"])
                else:
                    self.assertEqual(len(nav_ids), limit)
                if exclude_sad:
                    self.assertNotIn("sad", nav_ids)

    def test_relax_requests_preserve_quotes_and_reject_unsupported_conditions(self):
        catalog.sync_tracks(self.conn, "synthetic", [
            child("quoted", title="来点轻松的歌", artist="合成歌手"),
            child("ambiguous", title="合成歌手", artist="另一位歌手"),
        ])
        result = self.result("《来点轻松的歌》")
        self.assertEqual(result["spec"]["scene"], "")
        self.assertEqual([item["nav_id"] for item in result["items"]], ["quoted"])
        result = self.result("来点轻松的歌，歌手「合成歌手」")
        self.assertEqual(result["spec"]["scene"], "relax")
        self.assertEqual([item["nav_id"] for item in result["items"]], ["quoted"])
        with self.assertRaisesRegex(ValueError, "多个同名类型"):
            self.result("来点轻松的歌，合成歌手")
        for request in (
            "不要来点轻松的歌",
            "来点轻松的歌，不要纯音乐",
            "来点轻松的歌，不要伤感和纯音乐",
            "来点轻松的歌，必须没有鼓",
            "来点轻松的歌手",
            "来零首轻松的歌",
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                self.result(request)

    def test_constraints_are_composed_or_reported(self):
        for request in (
            "听我喜欢的歌，但不要我喜欢的歌",
            "给我一份适合工作时听的歌单，不要纯音乐",
            "来几首适合通勤的歌，必须没有鼓",
            "适合伤感的歌，不要伤感",
            "随便来几首，但只能伤感",
            "不要给我来几首",
            "不要伤感 和纯音乐",
            "不要歌手「周杰伦」和歌手「其他乐手1」",
            "从「TOEFL进行曲」选歌，但排除「TOEFL进行曲」",
            "排除最近零天听过的歌",
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                mixes.parse(self.conn, request)
        with self.assertRaisesRegex(ValueError, "发行年份.*歌单"):
            mixes.parse(self.conn, "找一些 2000 年前后的华语歌曲，适合晚上开车，旋律熟悉，别太伤感")
        self.annotate("work", "华语")
        self.annotate("sad", "华语")
        result = self.result("找一些华语歌曲，适合晚上开车，别太伤感")
        self.assertEqual(result["spec"]["labels"], ["华语"])
        self.assertEqual(result["spec"]["scene"], "night_drive")
        self.assertEqual([item["nav_id"] for item in result["items"]], ["work"])
        self.assertIn("伤感", result["spec"]["exclude_labels"])

    def test_fresh_rotation_and_saved_seed(self):
        first = self.result("换一批")
        second = self.result("换一批")
        self.assertNotEqual(first["spec"]["seed"], second["spec"]["seed"])
        self.assertNotEqual([row["key"] for row in first["items"]], [row["key"] for row in second["items"]])
        mixes.save(self.conn, "同一批", first["spec"])
        saved = mixes.load(self.conn, "同一批")
        self.assertEqual(first, mixes.generate(self.conn, saved, now=NOW))
