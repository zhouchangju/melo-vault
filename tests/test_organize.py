import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path

from melo_vault import catalog, db, mixes, organize
from tests.test_catalog import child, playlist, snapshot, song


class OrganizeTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.home = self.root / "home"
        self.conn = db.connect(self.home)
        self.addCleanup(self.conn.close)
        self.music = self.root / "music"
        self.music.mkdir()

    def cli(self, *args, works=True):
        result = subprocess.run(
            [sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", *map(str, args)],
            capture_output=True, text=True, timeout=40, check=False,
        )
        if not works:
            self.assertNotEqual(result.returncode, 0, result)
            return result
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def add_nav(self, *items):
        catalog.sync_tracks(self.conn, "synthetic", list(items))
        return {row["nav_id"]: row["nav_key"] for row in catalog.tracks(self.conn)}

    def snapshot(self, name, date, names):
        path = self.root / "snapshot.json"
        path.write_text(json.dumps(snapshot(
            name, when=date, playlists=[
                playlist(identity, label, liked=identity == "flagged") for identity, label in names
            ],
            songs=[song(lists=tuple(identity for identity, _ in names))],
        )), encoding="utf-8")
        catalog.import_qq(self.conn, path)

    def ideas(self, key, tag, reason, confidence=0.9):
        path = self.root / "suggestions.json"
        path.write_text(json.dumps({"items": [{"key": key, "labels": [
            {"tag": tag, "confidence": confidence, "reason": reason},
        ]}]}), encoding="utf-8")
        return path

    def audio(self, relative, levels):
        path = self.music / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        samples = array("h")
        for level in levels:
            samples.extend(array("h", [level] * 12 + [-level] * 12) * 10_000)
        if sys.byteorder == "big":
            samples.byteswap()
        with wave.open(str(path), "wb") as handle:
            handle.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
            handle.writeframes(samples.tobytes())
        return path

    def test_linked_playlist_provenance_and_groups(self):
        self.snapshot("earlier", "2026-01-01T00:00:00Z", [
            ("rename", "AI·粤语"), ("style", "摇滚"), ("era", "90年代"),
        ])
        self.snapshot("latest", "2026-02-01T00:00:00Z", [
            ("rename", "广东歌"), ("duplicate", "粤语"), ("activity", "AI·粤语/运动"),
            ("ignored", "AI·待分类/流行"), ("like", "我喜欢"), ("flagged", "日语"),
        ])
        keys = self.add_nav(child("nav-a", genre="Jazz; Ambient"), child("blank", title="未归类"))
        mixes.annotate(self.conn, keys["nav-a"], tags=["现场收藏"])
        result = self.cli("classify", "--tag", "粤语", "--limit", "1")
        self.assertEqual((result["total"], result["classified"], result["unclassified"]), (2, 1, 1))
        self.assertEqual(result["groups"]["language"], {"粤语": 1})
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["items"][0]["key"], "qq:mid-a")
        labels = {(row["source"], row["tag"]): row for row in result["items"][0]["labels"]}
        self.assertEqual(set(labels), {
            ("playlist_current", "粤语"), ("playlist_history", "粤语"), ("playlist_current", "运动"),
            ("playlist_history", "摇滚"), ("playlist_history", "1990年代"),
            ("genre", "Jazz"), ("genre", "Ambient"), ("manual", "现场收藏"),
        })
        self.assertEqual(labels["playlist_current", "粤语"]["playlists"], ["AI·粤语/运动", "广东歌", "粤语"])
        self.assertEqual(self.cli("classify", "--unclassified")["items"][0]["key"], keys["blank"])
        self.assertEqual(self.cli("classify", "--limit", "1")["next_offset"], 1)

    def test_compound_playlists_report_collection_evidence_and_skip_noise(self):
        self.snapshot("earlier", "2026-01-01T00:00:00Z", [("a", "AI·华语流行与抒情")])
        self.snapshot("latest", "2026-02-01T00:00:00Z", [
            ("a", "AI·华语流行与抒情"), ("b", "华语经典和怀旧"), ("c", "国风与古韵"),
            ("d", "欧美流行"), ("e", "电子舞曲与动感"), ("f", "器乐与氛围"),
            ("g", "摇滚与力量"), ("h", "日韩与动漫"), ("i", "民谣与轻声"),
            ("j", "影视原声·古风·游戏"), ("k", "1999年精选"), ("l", "1990年代"),
            ("noise", "TODO·爵士"), ("draft", "TODO: 备忘·爵士"), ("date", "2026-01-30"),
            ("substring", "不是说唱和古典"), ("calendar", "1999年11月12日"),
            ("number", "2000"), ("unknown", "流行实验室"), ("flagged", "韩语"),
        ])
        result = self.cli("classify")
        self.assertEqual({group: set(tags) for group, tags in result["groups"].items()}, {
            "region": {"华语", "欧美", "日韩"},
            "style": {"流行", "抒情", "国风", "古韵", "舞曲", "器乐", "氛围", "摇滚",
                      "民谣", "影视原声", "古风"},
            "mood": {"怀旧", "动感", "力量", "轻声"},
            "theme": {"经典", "动漫", "游戏"},
            "era": {"1999年", "1990年代"},
        })
        evidence = result["items"][0]["labels"]
        self.assertEqual(
            [(row["source"], row["playlists"]) for row in evidence if row["tag"] == "流行"],
            [("playlist_current", ["AI·华语流行与抒情", "欧美流行"]),
             ("playlist_history", ["AI·华语流行与抒情"])],
        )

    def test_cli_saves_and_runs_live_classification_rules(self):
        self.snapshot("early", "2026-01-01T00:00:00Z", [("a", "器乐与氛围")])
        nav_key = self.add_nav(child("other", title="未归类"))["other"]
        spec = self.cli("mix", "分类「器乐」", "--save", "器乐收藏")["spec"]
        self.assertEqual(spec["labels"], ["器乐"])
        self.assertEqual([row["key"] for row in self.cli("mixes", "run", "器乐收藏")["items"]], ["qq:mid-a"])
        self.assertEqual(self.cli("mix", "标签「器乐」")["items"], [])
        self.assertEqual(self.cli("mix", "纯音乐")["items"], [])
        self.cli("suggestions", "import", self.ideas(nav_key, "器乐", "已有收藏主题"), "--apply")
        self.assertEqual({row["key"] for row in self.cli("mixes", "run", "器乐收藏")["items"]},
                         {"qq:mid-a", nav_key})
        filtered = self.cli("mix", "分类「器乐」，排除分类「氛围」")
        self.assertEqual(filtered["spec"]["exclude_labels"], ["氛围"])
        self.assertEqual([row["key"] for row in filtered["items"]], [nav_key])

    def test_prelink_suggestion_update_dismissal_and_soft_ranking(self):
        nav_key = self.add_nav(child("nav-a"))["nav-a"]
        path = self.ideas(nav_key, "通勤", "候选活动")
        self.assertEqual(self.cli("suggestions", "import", path)["changed"], 1)
        self.assertFalse(organize.suggestions(self.conn))
        self.assertEqual(self.cli("suggestions", "import", path, "--apply")["changed"], 1)

        self.snapshot("learned", "2026-02-01T00:00:00Z", [("unknown", "其他")])
        self.ideas("qq:mid-a", "通勤", "更正后的建议")
        self.assertEqual(self.cli("suggestions", "import", path, "--apply")["changed"], 1)
        self.assertEqual(self.cli("suggestions", "import", path, "--apply")["unchanged"], 1)
        item = self.cli("context")["items"][0]
        self.assertEqual(item["tags"], [])
        self.assertEqual(item["classification"], [
            {"tag": "通勤", "group": "suggestion", "source": "ai",
             "confidence": 0.75, "reason": "更正后的建议"},
        ])
        ranked = mixes.generate(self.conn, {"scene": "commute"})["items"][0]
        self.assertEqual(ranked["annotations"], [])
        self.assertTrue(any("AI 建议" in reason for reason in ranked["reasons"]))
        self.assertEqual(mixes.generate(self.conn, {"tags": ["通勤"]})["items"], [])

        mixes.annotate(self.conn, "qq:mid-a", tags=["通勤"])
        self.assertTrue(self.cli("suggestions", "dismiss", nav_key, "通勤")["changed"])
        self.assertFalse(self.cli("suggestions", "dismiss", "qq:mid-a", "通勤")["changed"])
        self.assertEqual(self.cli("suggestions", "import", path, "--apply")["dismissed"], 1)
        item = self.cli("context")["items"][0]
        self.assertEqual(item["tags"], ["通勤"])
        self.assertEqual([row["source"] for row in item["classification"]], ["manual"])
        catalog.set_match(self.conn, "unlink", "mid-a", nav_key)
        self.assertEqual(self.cli("classify", "--key", nav_key)["items"][0]["labels"], [])

    def test_import_validates_alias_duplicates_and_rolls_back(self):
        self.snapshot("latest", "2026-02-01T00:00:00Z", [("collection", "粤语")])
        nav_key = self.add_nav(child("nav-a"))["nav-a"]
        path = self.ideas("qq:mid-a", "新建议", "理由")
        payload = json.loads(path.read_text())
        payload["items"].append(payload["items"][0] | {"key": nav_key})
        path.write_text(json.dumps(payload))
        self.cli("suggestions", "import", path, "--apply", works=False)
        self.assertFalse(organize.suggestions(self.conn))
        self.ideas(nav_key, "新建议", "理由", confidence=True)
        self.cli("suggestions", "import", path, works=False)
        path.write_text('{"items":[],"items":[]}')
        self.cli("suggestions", "import", path, works=False)
        self.ideas("qq:missing", "新建议", "理由")
        self.cli("suggestions", "import", path, "--apply", works=False)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    def test_analyze_real_audio_matches_suffix_resumes_and_refreshes(self):
        tone = self.audio("album/test.wav", (1_000, 8_000))
        original = tone.read_bytes()
        key = self.add_nav(child("nav-a", path="/navidrome/music/album/test.wav", duration=20))["nav-a"]
        first = self.cli("analyze", "--music-dir", self.music, "--key", key)["items"][0]
        self.assertEqual(first["status"], "analyzed", first)
        metrics = first["metrics"]
        self.assertEqual(metrics["seconds"], 20)
        self.assertAlmostEqual(metrics["section_spread_db"], 18.06, places=1)
        self.assertLess(metrics["rms_dbfs"], metrics["peak_dbfs"])
        self.assertEqual(tone.read_bytes(), original)
        self.assertEqual(self.cli("analyze", "--music-dir", self.music)["items"][0]["status"], "unchanged")
        item = self.cli("classify", "--key", key)["items"][0]
        self.assertEqual(item["audio"], metrics)
        self.assertEqual([row["tag"] for row in item["labels"]], ["音量起伏"])
        self.assertEqual(self.cli("context")["items"][0]["audio"], metrics)
        self.audio("album/test.wav", (8_000, 8_000))
        second = self.cli("analyze", "--music-dir", self.music)["items"][0]
        self.assertEqual(second["status"], "analyzed")
        self.assertEqual(second["metrics"]["section_spread_db"], 0)
        plan = mixes.generate(self.conn, {"target_minutes": 1, "energy_sequence": ["steady", "energizing"]})
        self.assertTrue(any("本地音频片段音量平稳" in reason for reason in plan["items"][0]["reasons"]))
        self.add_nav(child("nav-a", path="new.wav"))
        self.assertIsNone(self.cli("classify", "--key", key)["items"][0]["audio"])

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    def test_same_filename_in_wrong_album_does_not_supply_metrics(self):
        source = self.audio("album-a/01.wav", (2_000,))
        keys = self.add_nav(
            child("good", path="album-a/01.wav", title="first"),
            child("lost", path="album-b/01.wav", title="second"),
        )
        items = {row["key"]: row for row in self.cli("analyze", "--music-dir", self.music)["items"]}
        self.assertEqual(items[keys["good"]]["status"], "analyzed")
        self.assertEqual(items[keys["lost"]]["status"], "unavailable")
        source.unlink()
        self.cli("analyze", "--music-dir", self.music)
        self.assertTrue(all(row["audio"] is None for row in self.cli("context")["items"]))

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    def test_path_conflicts_traversal_and_symlink_escape(self):
        outside = self.root / "outside.wav"
        self.audio("initial.wav", (1_000,)).rename(outside)
        self.audio("a/duplicate.wav", (1_000,))
        self.audio("b/duplicate.wav", (1_000,))
        (self.music / "playlist.m3u").write_text(f"#EXTM3U\n{outside}\n")
        (self.music / "escape.wav").symlink_to(outside)
        (self.music / "escape-dir").symlink_to(self.root, target_is_directory=True)
        specs = [
            ("exact", "a/duplicate.wav"), ("ambiguous", "missing/duplicate.wav"),
            ("traversal", "../outside.wav"), ("symlink", "escape.wav"),
            ("directory", "escape-dir/outside.wav"), ("missing", "no.wav"),
            ("playlist", "playlist.m3u"),
        ]
        keys = self.add_nav(*(child(nav_id, path=path, title=nav_id) for nav_id, path in specs))
        items = {item["key"]: item for item in self.cli("analyze", "--music-dir", self.music)["items"]}
        self.assertEqual(items[keys["exact"]]["status"], "analyzed")
        self.assertEqual(items[keys["ambiguous"]]["reason"], "本地文件匹配不唯一")
        self.assertEqual(items[keys["traversal"]]["reason"], "曲库路径不安全")
        for key in ("ambiguous", "traversal", "symlink", "directory", "missing"):
            self.assertEqual(items[keys[key]]["status"], "unavailable")
            self.assertNotIn("metrics", items[keys[key]])
        self.assertEqual(items[keys["playlist"]]["status"], "failed")
