import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from melo_vault import catalog, db, mixes, navidrome
from tests.test_catalog import child, playlist, snapshot, song
from tests.test_nav_connector import SyntheticNav

REQUEST = "找一些 2000 年前后的华语歌曲，适合晚上开车，旋律熟悉，别太伤感"


class EraFilteringTest(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = scratch / "home"
        self.fixture = scratch / "qq.json"
        self.conn = self.enterContext(closing(db.connect(self.home)))
        self.client = SyntheticNav()
        self.client.songs = {}

    def import_qq(self):
        fixture = snapshot(
            when="2000-01-01T00:00:00Z",
            playlists=[playlist("list-a", "2000年代", count=2), playlist("lang", "华语歌曲")],
            songs=[
                song(title="熟悉", lists=["list-a"]),
                song("untagged", title="2000年", lists=["list-a", "lang"]),
            ],
        )
        self.fixture.write_text(json.dumps(fixture, ensure_ascii=False), encoding="utf-8")
        catalog.import_qq(self.conn, self.fixture)

    def sync(self, *rows):
        self.client.songs = {row["id"]: {"type": "music"} | row for row in rows}
        navidrome.sync(self.conn, self.client)

    def by_id(self):
        return {row["nav_id"]: row for row in catalog.tracks(self.conn) if row["nav_id"]}

    def cli(self, *args):
        run = subprocess.run(
            [sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", *args],
            text=True, capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_night_drive_request_context_and_saved_rules(self):
        self.import_qq()
        self.sync(
            child("early", title="年代下限", year=1998, genre="华语"),
            child("familiar", title="熟悉", year=2002, genre="华语", playCount=8),
            child("sad", title="排除伤感", year=2000, genre="华语/忧伤"),
            child("outside", title="不在年代", year=2003, genre="华语"),
            child("other", title="其他分类", year=2000, genre="Jazz"),
        )

        result = self.cli("mix", REQUEST, "--save", "夜驾")
        self.assertEqual([row["nav_id"] for row in result["items"]], ["familiar", "early"])
        self.assertEqual([row["year"] for row in result["items"]], [2002, 1998])
        first = result["items"][0]
        self.assertEqual(first["key"], "qq:mid-a")
        self.assertIn("匹配发行年份 · Navidrome 曲目标签 2002", first["reasons"])
        self.assertIn("熟悉度线索 · 已记录播放 8 次", first["reasons"])
        spec = result["spec"]
        self.assertEqual((spec["year_from"], spec["year_to"], spec["scene"]), (1998, 2002, "night_drive"))
        self.assertTrue(spec["prefer_familiar"])
        self.assertTrue(any("1 首" in warning and "发行年份" in warning for warning in result["warnings"]))
        self.assertTrue(any("无法直接判断旋律熟悉度" in warning for warning in result["warnings"]))
        self.assertEqual(self.cli("mixes", "show", "夜驾"), spec)
        self.assertEqual(self.cli("mixes", "run", "夜驾")["items"], result["items"])

        self.fixture.write_text(json.dumps(spec), encoding="utf-8")
        context = self.cli("context", "--spec", str(self.fixture))
        self.assertEqual([(row["key"], row["year"]) for row in context["items"]],
                         [(row["key"], row["year"]) for row in result["items"]])
        self.assertEqual(context["items"][0]["reasons"], first["reasons"])

    def test_era_forms_one_sided_rules_and_quotes(self):
        self.import_qq()
        self.sync(*(child(str(year), title=f"样本{year}", year=year)
                    for year in (1989, 1990, 1999, 2000, 2001, 2002, 2003, 2009, 2010)))
        cases = {
            "找 2000 年的歌": {2000},
            "2000年": {2000},
            "找1999年到2002年的歌": {1999, 2000, 2001, 2002},
            "找 2000 年前后的歌": {1999, 2000, 2001, 2002},
            "90年代": {1990, 1999},
            "2000年代": {2000, 2001, 2002, 2003, 2009},
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                result = mixes.generate(self.conn, mixes.parse(self.conn, query))
                self.assertEqual({row["year"] for row in result["items"]}, expected)
        for spec, expected in (({"year_to": 1990}, {1989, 1990}), ({"year_from": 2009}, {2009, 2010})):
            with self.subTest(spec=spec):
                self.assertEqual({row["year"] for row in mixes.generate(self.conn, spec)["items"]}, expected)
        for query, field in (("《2000年》", "titles"), ("从「2000年代」选歌", "include_current")):
            spec = mixes.parse(self.conn, query)
            self.assertTrue(spec[field])
            self.assertIsNone(spec["year_from"])
        spec = mixes.parse(self.conn, "最近一年没听过的 90 年代歌曲")
        self.assertEqual((spec["exclude_recent_days"], spec["year_from"]), (365, 1990))
        with self.assertRaises(ValueError):
            mixes.parse(self.conn, "找2000年的歌，必须没有鼓")

    def test_no_years_and_invalid_values(self):
        self.import_qq()
        invalid_years = (None, True, 0, -2000, "2000", 2000.0, 10000)
        self.sync(*(child(f"invalid-{i}", title=f"无年份{i}", year=year)
                    for i, year in enumerate(invalid_years)))
        self.assertTrue(all(row["year"] is None for row in catalog.tracks(self.conn)))
        with self.assertRaisesRegex(ValueError, "发行年份.*歌单"):
            mixes.parse(self.conn, REQUEST)
        with self.assertRaisesRegex(ValueError, "发行年份.*歌单"):
            mixes.generate(self.conn, {"year_to": 2000})
        for year in invalid_years[1:]:
            with self.subTest(year=year), self.assertRaisesRegex(ValueError, "year_from"):
                mixes.generate(self.conn, {"year_from": year})
        with self.assertRaisesRegex(ValueError, "year_from"):
            mixes.parse(self.conn, "找2002年到1999年的歌")

    def test_year_follows_recording_and_reloads_without_schema_upgrade(self):
        self.import_qq()
        self.assertIsNone(catalog.show(self.conn, "qq:mid-a")["year"])
        original = child("old", title="熟悉", year=1999)
        self.sync(original)
        key = catalog.show(self.conn, "qq:mid-a")["nav_key"]
        replacement = original | {"id": "new", "year": 2001}
        self.sync(replacement)
        self.assertEqual((self.by_id()["new"]["nav_key"], self.by_id()["new"]["year"]), (key, 2001))
        self.sync(replacement | {"year": 2002})
        with closing(db.connect(self.home)) as reopened:
            self.assertEqual(catalog.show(reopened, key)["year"], 2002)
            self.assertEqual(reopened.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)

        def update(row):
            catalog.sync_tracks(self.conn, self.client.server_key, [row])
            return catalog.show(self.conn, key)["year"]

        self.assertEqual(update({"id": "new", "title": "熟悉"}), 2002)
        self.assertEqual(update({"id": "new", "title": "熟悉", "missing": True}), 2002)
        self.assertIsNone(update({"id": "new", "title": "熟悉", "album": "其他专辑"}))
        self.sync(replacement)
        changed = {field: value for field, value in replacement.items() if field != "year"}
        self.sync(changed)
        self.assertIsNone(self.by_id()["new"]["year"])
        self.sync(replacement)
        self.sync(changed | {"id": "old"})
        self.assertEqual((self.by_id()["old"]["nav_key"], self.by_id()["old"]["year"]), (key, None))

    def test_reused_id_cannot_replace_the_old_year(self):
        original = child("id", title="第一首", year=1999)
        recycled = child("id", title="Unrelated", artist="Other", year=2025)
        self.sync(original)
        key = self.by_id()["id"]["nav_key"]
        self.sync(recycled)
        retired = catalog.show(self.conn, key)
        self.assertEqual((retired["year"], retired["nav_id"], retired["missing"]), (1999, None, True))
        self.sync(recycled, original | {"id": "replacement"}, recycled | {"id": "fresh"})
        rows = self.by_id()
        self.assertEqual((rows["replacement"]["nav_key"], rows["replacement"]["year"]), (key, 1999))
        self.assertEqual(rows["fresh"]["year"], 2025)
        self.assertNotIn("id", rows)
