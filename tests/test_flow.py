import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from melo_vault import catalog, cli, db, listening, mixes, navidrome
from tests.test_catalog import ACCOUNT, playlist, snapshot
from tests.test_catalog import song as qq_song
from tests.test_nav_connector import SyntheticNav, song


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.conn = self.enterContext(closing(db.connect(self.home)))
        self.client = SyntheticNav()
        self.make_client = self.enterContext(patch.object(navidrome.Client, "from_home", return_value=self.client))
        self.signals = {}
        self.ingest_calls = []

        def ingest(conn, home, server_key, username):
            self.assertFalse(conn.in_transaction)
            self.assertEqual((home, server_key, username), (self.home, "local_music", "listener"))
            self.ingest_calls.append((server_key, username))
            self.signals[server_key] = {
                "b": {"plays": 5, "last_seen": "2026-02-01T00:00:00+00:00", "early_stops": 1},
            }
            return {"path": "/private/listening-file", "token": "synthetic-credential"}

        self.enterContext(patch.object(listening, "ingest", ingest))
        self.enterContext(patch.object(listening, "signals", lambda conn, key: self.signals.get(key, {})))

    def cli(self, *args, code=0, as_json=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        prefix = ["--home", str(self.home)] + (["--json"] if as_json else [])
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli.main([*prefix, *map(str, args)])
        self.assertEqual(status, code, msg=stderr.getvalue())
        output = stdout.getvalue() + stderr.getvalue()
        for hidden in (str(self.home), "/private/", "synthetic-credential", "nav_id", ACCOUNT):
            self.assertNotIn(hidden, output)
        return json.loads(output) if as_json and status == 0 else output

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def make_catalog(self):
        for name, when, display in (
            ("old", "2026-01-01T00:00:00Z", "旧托福"),
            ("new", "2026-02-01T00:00:00Z", "旧托福改名"),
        ):
            self.write(f"qq/{name}/snapshot.json", snapshot(
                name, when=when, playlists=[playlist("study", display, count=3)],
                songs=[qq_song(mid, title=title, lists=("study",))
                       for mid, title in (("mid-a", "甲"), ("mid-b", "乙"), ("mid-missing", "仅有 QQ 记录"))],
            ))
        self.client.songs = {
            "a": song("a", title="甲", artist="歌手", album="专辑", duration=50, path="/private/a.flac"),
            "b": song("b", title="乙", artist="歌手", album="专辑", duration=80, path="/private/b.flac",
                      playCount=3, userRating=4),
        }
        return self.root / "qq"

    def select(self, *picks):
        return self.write("selection.json", {
            "items": [{"key": key, "reason": reason} for key, reason in picks],
        })

    def test_historical_refresh_context_ordered_ai_publication_and_feedback(self):
        qq = self.make_catalog()
        first = self.cli("refresh", "--qq-dir", qq)
        self.assertEqual(first["status"], "complete")
        self.assertEqual(first["stages"]["qq"], {"state": "complete", "imported": 2, "unchanged": 0})
        self.assertEqual(first["stages"]["navidrome"]["auto_linked"], 2)
        self.assertEqual(first["stages"]["listening"]["state"], "complete")
        self.assertFalse(self.client.writes)

        self.cli("feedback", "qq:mid-b", "fit", "--scene", "备考", "--note", "/private/notes.txt")
        mixes.annotate(self.conn, "qq:mid-b", tags=["器乐"], scene="备考", note="synthetic-credential")
        spec = self.write("study.json", {"include_history": ["旧托福"], "scene": "备考", "limit": 10})
        self.make_client.reset_mock()
        batch = self.cli("context", "--spec", spec, "--limit", "1")
        self.assertIn("本地曲库选曲上下文", self.cli("context", "--limit", "1", as_json=False))
        self.assertEqual((batch["scene"], batch["total"], batch["next_offset"]), ("study", 3, 1))
        self.assertEqual(batch["items"][0]["key"], "qq:mid-b")
        item = batch["items"][0]
        self.assertEqual(item["artists"], ["歌手"])
        self.assertEqual(item["tags"], ["器乐"])
        self.assertEqual(item["play_count"], 5)
        self.assertEqual(item["early_stops"], 1)
        self.assertEqual(item["last_played"], "2026-02-01T00:00:00+00:00")
        self.assertEqual(item["rating"], 4)
        self.assertEqual(len(item["memberships"]), 1)
        self.assertEqual(item["memberships"][0]["names"], ["旧托福", "旧托福改名"])
        self.assertEqual(item["feedback"][0]["action"], "fit")
        following = self.cli("context", "--spec", spec, "--offset", batch["next_offset"])
        self.assertEqual(len(following["items"]), 2)
        self.assertIsNone(following["next_offset"])

        ordered = self.select(("qq:mid-a", "历史归属符合，放在开头"), ("qq:mid-b", "有备考适配反馈"),
                              ("qq:mid-missing", "保留历史收藏候选"))
        preview = self.cli("curate", "AI 备考", "--selection", ordered)
        self.assertEqual(preview["publication"]["state"], "local_preview")
        self.assertEqual(preview["playable_count"], 2)
        self.assertEqual(preview["publication"]["skipped"], [{"key": "qq:mid-missing", "reason": "missing"}])
        self.assertEqual(self.cli("history", "AI 备考")["history"], [])
        self.make_client.assert_not_called()

        scans = self.client.searches.copy()
        applied = self.cli("curate", "AI 备考", "--selection", ordered, "--apply")
        result = applied["publication"]
        self.assertEqual((result["state"], result["keys"]), ("verified", ["qq:mid-a", "qq:mid-b"]))
        self.assertEqual(self.client.searches, scans)
        remote = self.client.playlists[result["playlist_id"]]
        self.assertEqual([entry["id"] for entry in remote["entry"]], ["a", "b"])
        self.assertFalse(remote.get("public", False))
        self.assertEqual(len(self.client.writes), 1)

        explanation = self.cli("explain", "AI 备考", "--revision", applied["revision"])
        self.assertEqual(explanation["publication"]["keys"], result["keys"])
        self.assertEqual(explanation["items"][1]["reasons"], ["有备考适配反馈"])
        retry = self.cli("curate", "AI 备考", "--selection", ordered, "--apply")
        self.assertEqual(retry["revision"], applied["revision"])
        self.assertEqual(len(self.cli("history", "AI 备考")["history"]), 1)
        self.assertEqual(len(self.client.writes), 1)

        text = self.cli("explain", "AI 备考", as_json=False)
        self.assertIn("有备考适配反馈", text)
        self.cli("feedback", "qq:mid-a", "avoid", "--scene", "备考")
        revised = self.cli("context", "--spec", spec)
        self.assertNotIn("qq:mid-a", {row["key"] for row in revised["items"]})
        evidence = self.cli("context", "--scene", "备考")
        first_track = next(row for row in evidence["items"] if row["key"] == "qq:mid-a")
        self.assertEqual(first_track["feedback"][0]["action"], "avoid")
        revised_path = self.select(("qq:mid-b", "有备考适配反馈，调整到开头"))
        update = self.cli("curate", "AI 备考", "--selection", revised_path, "--apply")
        self.assertEqual(update["publication"]["playlist_id"], result["playlist_id"])
        self.assertNotEqual(update["revision"], applied["revision"])
        self.assertEqual([entry["id"] for entry in remote["entry"]], ["b"])
        self.assertEqual(self.cli("explain", "AI 备考")["publication"]["keys"], ["qq:mid-b"])

    def test_refresh_scopes_publication_and_preserves_manual_and_empty_playlists(self):
        qq = self.make_catalog()
        self.cli("refresh", "--qq-dir", qq)
        mixes.save(self.conn, "固定规则", {"include_history": ["旧托福"], "playable_only": True})
        mixes.save(self.conn, "另一规则", {"keys": ["qq:mid-a"]})
        dry = self.cli("refresh", "--qq-dir", qq, "--name", "固定规则")
        self.assertEqual(dry["stages"]["qq"], {"state": "complete", "imported": 0, "unchanged": 2})
        self.assertEqual(dry["playlists"][0]["publication"]["state"], "preview")
        self.assertFalse(self.client.writes)
        first = self.cli("refresh", "--name", "固定规则", "--apply")["playlists"][0]
        self.assertEqual({row["name"] for row in self.client.playlists.values()}, {"固定规则"})
        second = self.cli("refresh", "--name", "固定规则", "--apply")["playlists"][0]
        self.assertEqual(second["revision"], first["revision"])
        self.assertEqual(len(self.client.writes), 1)

        remote = self.client.playlists[first["publication"]["playlist_id"]]
        remote["entry"].reverse()
        edited = self.cli("refresh", "--all", "--apply")
        self.assertEqual(edited["status"], "partial")
        outcomes = {row["name"]: row["publication"] for row in edited["playlists"]}
        self.assertIn("手工修改", outcomes["固定规则"]["error"])
        self.assertEqual(outcomes["另一规则"]["state"], "verified")
        self.assertEqual(len(self.client.writes), 2)

        before = [row["id"] for row in remote["entry"]]
        self.client.songs.clear()
        missing = self.cli("refresh", "--name", "固定规则", "--apply")
        self.assertEqual(missing["stages"]["navidrome"]["marked_missing"], 2)
        self.assertEqual(missing["playlists"][0]["publication"]["state"], "no_playable")
        self.assertEqual([row["id"] for row in remote["entry"]], before)
        self.assertEqual(len(self.client.writes), 2)
        self.assertEqual(len(self.cli("history", "固定规则")["history"]), 1)
        self.assertEqual(len(self.ingest_calls), 6)
        self.assertIn("指定", self.cli("refresh", "--apply", code=1))

    def test_selection_rejects_foreign_key_duplicates_injected_fields_and_invalid_json(self):
        qq = self.make_catalog()
        self.cli("refresh", "--qq-dir", qq)
        nav_alias = next(row["nav_key"] for row in catalog.tracks(self.conn) if row["key"] == "qq:mid-a")
        for row in (
            {"items": [{"key": "qq:unknown", "reason": "x"}]},
            {"items": [{"key": "qq:mid-a", "reason": "x", "nav_id": "b"}]},
            {"items": [{"key": "qq:mid-a", "reason": "x"}, {"key": nav_alias, "reason": "y"}]},
            {"items": [{"key": "qq:mid-a", "reason": " "}]},
            {"items": []},
        ):
            with self.subTest(row=row):
                self.cli("curate", "测试", "--selection", self.write("bad.json", row), "--apply", code=1)
        malformed = self.root / "bad.json"
        malformed.write_text('{"items":[{"key":"qq:mid-a","key":"qq:mid-b","reason":"x"}]}')
        self.cli("curate", "测试", "--selection", malformed, "--apply", code=1)
        self.assertFalse(self.client.writes)
        self.assertEqual(self.cli("history", "测试")["history"], [])

    def test_rule_sources_and_missing_audio(self):
        qq = self.make_catalog()
        self.cli("refresh", "--qq-dir", qq)
        mixes.save(self.conn, "规则", {"keys": ["qq:mid-a"]})
        self.make_client.reset_mock()
        saved = self.cli("curate", "规则")
        self.assertEqual(saved["publication"]["keys"], ["qq:mid-a"])
        text = self.cli("curate", "询问", "--text", "从以前的「旧托福」选歌")
        self.assertEqual(text["source"], "text")
        self.assertEqual(text["playable_count"], 2)
        self.assertEqual(text["publication"]["skipped"], [{"key": "qq:mid-missing", "reason": "missing"}])
        spec = self.write("spec.json", {"keys": ["qq:mid-missing"]})
        silent = self.cli("curate", "缺音源", "--spec", spec, "--apply")
        self.assertEqual(silent["publication"]["state"], "no_playable")
        self.assertEqual(silent["playable_count"], 0)
        self.make_client.assert_not_called()
        self.assertFalse(self.client.writes)

    def test_failed_ingest_preserves_local_sync_and_disables_publish(self):
        qq = self.make_catalog()
        self.cli("refresh", "--qq-dir", qq)
        mixes.save(self.conn, "规则", {"keys": ["qq:mid-a"]})
        with patch.object(listening, "ingest", side_effect=ValueError("合成监听库无法读取")):
            result = self.cli("refresh", "--name", "规则", "--apply")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["stages"]["navidrome"]["state"], "complete")
        self.assertEqual(result["stages"]["listening"]["state"], "failed")
        self.assertEqual(result["playlists"][0]["publication"]["state"], "local_preview")
        self.assertFalse(self.client.writes)

    def test_failed_configuration_still_reports_validated_local_preview(self):
        qq = self.make_catalog()
        self.cli("refresh", "--qq-dir", qq)
        path = self.select(("qq:mid-a", "保留历史收藏"))
        self.make_client.side_effect = navidrome.NavidromeError("无法读取私有 Navidrome 配置或口令")
        result = self.cli("curate", "本地候选", "--selection", path, "--apply")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["items"][0]["key"], "qq:mid-a")
        self.assertEqual(result["publication"]["state"], "failed")
        self.assertFalse(self.client.writes)

    def test_uncertain_receive_and_reconciliation_records_one_verified_history(self):
        qq = self.make_catalog()
        self.cli("refresh", "--qq-dir", qq)
        path = self.select(("qq:mid-a", "第一"), ("qq:mid-b", "第二"))
        self.client.mode = "lost_read"
        result = self.cli("curate", "中断", "--selection", path, "--apply")
        self.assertEqual(result["publication"]["state"], "failed")
        self.assertIn("不确定", result["publication"]["error"])
        self.assertEqual(self.cli("history", "中断")["history"], [])
        self.client.mode = None
        result = self.cli("curate", "中断", "--selection", path, "--apply")
        self.assertEqual(result["publication"]["state"], "verified")
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(len(self.cli("history", "中断")["history"]), 1)


if __name__ == "__main__":
    unittest.main()
