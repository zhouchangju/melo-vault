"""Exercise selection from the CLI and a real relay in an isolated catalog."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from melo_vault import catalog, cli, db, mixes, navidrome, relay
from tests import test_relay
from tests.test_catalog import playlist, snapshot, song
from tests.test_real_server import disposable_server

_BINARY = os.environ.get("MELO_TEST_NAVIDROME")
_PASSWORD = "synthetic-selection-password"
_PICK = {"include_current": ["练习"], "limit": 2}
_HISTORY = ["qq:missing-a", "qq:missing-b"]


@unittest.skipUnless(_BINARY, "Set MELO_TEST_NAVIDROME to a Navidrome executable")
class SelectListenTest(unittest.TestCase):
    request = test_relay.RelayTest.request

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.read, _ = self.enterContext(disposable_server(_BINARY, self.home))
        self.fixture = self.home / "selection-fixture.json"
        self.fixture.write_text(json.dumps(snapshot(
            playlists=[playlist("study", count=3), playlist("likes", "喜欢", liked=True, count=2),
                       playlist("other", "其他", count=1)],
            songs=[
                song("missing-a", title="历史甲", lists=["study", "likes"]),
                song("missing-b", title="历史乙", lists=["study", "likes"]),
                song("available", title="Lullaby", artists=["Trial"], album="Record 1", lists=["study"]),
                song("syncable", title="Lullaby", artists=["Trial"], album="Record 2", lists=["other"]),
            ],
        )))
        self.conn = self.enterContext(closing(db.connect(self.home)))
        catalog.import_qq(self.conn, self.fixture)
        navidrome.sync(self.conn, navidrome.Client.from_home(self.home))
        for key in _HISTORY:
            mixes.feedback(self.conn, key, "like")

    def command(self, *args, success=True, output_json=True):
        run = subprocess.run(
            [sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", *args],
            text=True, capture_output=True, timeout=20, check=False,
        )
        self.assertEqual(run.returncode, 0 if success else 1, run.stdout + run.stderr)
        return json.loads(run.stdout) if success and output_json else run.stderr

    def start_relay(self):
        test_relay._private(self.home / "listener.password", _PASSWORD)
        self.server = self.enterContext(relay.RelayServer(self.home, 0))
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=2)
        self.addCleanup(self.server.shutdown)
        status, headers, _ = self.request("POST", "/api/login", data={"password": _PASSWORD})
        self.assertEqual(status, 200)
        return headers["Set-Cookie"].split(";", 1)[0]

    def test_cli_rule_reranks_before_limit_and_preserves_constraints(self):
        mixes.save(self.conn, "练习", _PICK)
        preview = self.command("curate", "练习")
        self.assertEqual(sorted(row["key"] for row in preview["items"]), _HISTORY)
        self.assertEqual(preview["playable_count"], 0)
        playable = self.command("curate", "练习", "--playable")
        self.assertEqual(playable["publication"]["keys"], ["qq:available"])
        self.assertEqual(playable["playable_count"], 1)
        self.assertEqual(playable["publication"]["skipped"], [])
        refreshed = self.command("refresh", "--name", "练习", "--playable")
        self.assertEqual(refreshed["playlists"][0]["publication"]["keys"], ["qq:available"])
        self.assertEqual(self.command("curate", "练习")["playable_count"], 0)
        mixes.save(self.conn, "严格", _PICK | {"liked_only": True})
        self.assertEqual(self.command("curate", "严格", "--playable")["items"], [])

    def test_cli_apply_rechecks_current_feedback_and_preserves_the_order(self):
        plan = self.home / "plan.json"
        plan.write_text(json.dumps({"items": [
            {"key": "qq:syncable", "reason": "先听第二张"},
            {"key": "qq:available", "reason": "再听第一张"},
        ]}))
        command = ("curate", "按顺序", "--selection", str(plan))
        self.assertEqual(self.command(*command)["publication"]["keys"], ["qq:syncable", "qq:available"])
        self.command("feedback", "qq:available", "dislike", output_json=False)
        for flags in ((), ("--apply",)):
            self.assertIn("qq:available", self.command(*command, *flags, success=False))
        self.assertFalse(self.read("getPlaylists").get("playlists", {}).get("playlist"))
        self.command("feedback", "qq:available", "reset")
        self.command("feedback", "qq:syncable", "avoid", "--scene", "学习")
        self.assertIn("qq:syncable", self.command(*command, "--scene", "备考", success=False))
        self.assertEqual(len(self.command(*command, "--scene", "运动")["items"]), 2)
        self.command(*command, "--playable", success=False)
        published = self.command(*command, "--apply")
        self.assertEqual(published["publication"]["keys"], ["qq:syncable", "qq:available"])

    def test_apply_rechecks_feedback_after_loading_the_backend(self):
        key = "qq:available"
        plan = self.home / "plan.json"
        plan.write_text(json.dumps({"items": [{"key": key, "reason": "计划开场曲"}]}))
        load_client = navidrome.Client.from_home

        def load_and_update_feedback(home):
            client = load_client(home)
            mixes.feedback(self.conn, key, "dislike")
            return client

        stderr = io.StringIO()
        with patch.object(navidrome.Client, "from_home", side_effect=load_and_update_feedback), redirect_stderr(stderr):
            status = cli.main(["--home", str(self.home), "curate", "计划", "--selection", str(plan), "--apply"])
        self.assertEqual(status, 1, stderr.getvalue())
        self.assertIn(key, stderr.getvalue())
        self.assertFalse(self.read("getPlaylists").get("playlists", {}).get("playlist"))

    def test_http_save_and_replay_exact_rule_and_reject_conflicts(self):
        token = self.start_relay()

        def post(path, data, expected=200, **options):
            status, _, body = self.request("POST", path, data=data, token=token, **options)
            self.assertEqual(status, expected, body)
            return body

        preview = post("/api/mix", {"text": "从「练习」选两首"})
        self.assertEqual(sorted(row["key"] for row in preview["items"]), _HISTORY)
        self.assertTrue(preview["can_rerank"])
        self.assertEqual(preview["spec"]["include_current"], ["id:study"])
        audible = post("/api/mix", {"spec": preview["spec"], "playable_only": True})
        self.assertEqual(audible["playable_count"], 1)
        self.assertEqual([row["key"] for row in audible["items"]], ["qq:available"])
        rotating = post("/api/mix", {"text": "随便听听"})["spec"]
        self.assertEqual(rotating["mode"], "random")
        self.assertRegex(rotating["seed"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(post("/api/mixes/save", {"name": "轮换", "spec": rotating})["spec"], rotating)
        request = {"name": "可播练习", "spec": audible["spec"]}
        self.assertEqual(post("/api/mixes/save", request)["spec"], audible["spec"])
        post("/api/mixes/save", request | {"spec": preview["spec"]}, expected=409)
        post("/api/mixes/save", request | {"name": "新规则", "spec": {"limit": 0}}, expected=422)
        post("/api/mixes/save", request | {"publish": True}, expected=400)
        post("/api/mixes/save", request, expected=403, headers={"Origin": "https://other.invalid"})
        replay = post("/api/mix", {"name": "可播练习"})
        self.assertEqual(replay["spec"], audible["spec"])
        self.assertEqual(replay["items"], audible["items"])
        self.assertFalse(self.read("getPlaylists").get("playlists", {}).get("playlist"))

    @unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright Chromium")
    def test_browser_reranks_saves_and_refreshes_while_listening(self):
        from playwright.sync_api import expect, sync_playwright

        data = json.loads(self.fixture.read_text())
        data["snapshot_id"] = "updated"
        data["created_at"] = "2026-02-01T00:00:00Z"
        data["playlists"][0]["song_count"] = 4
        data["songs"][-1]["existing_playlists"].append("study")
        self.fixture.write_text(json.dumps(data))
        catalog.import_qq(self.conn, self.fixture)
        client = navidrome.Client.from_home(self.home)
        second = catalog.show(self.conn, "qq:syncable")
        catalog.sync_tracks(self.conn, client.server_key, [{
            "id": second["nav_id"], "title": second["title"], "missing": True,
        }])
        self.start_relay()

        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(
            executable_path=os.environ.get("MELO_CHROMIUM"),
            args=["--mute-audio", "--proxy-server=direct://", "--proxy-bypass-list=*"],
        )
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 360, "height": 780}, locale="zh-CN", is_mobile=True)
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"http://127.0.0.1:{self.server.server_port}/")
        page.fill("#password", _PASSWORD)
        page.click("#login")
        page.get_by_role("textbox", name="用一句话选歌").fill("从「练习」选两首")
        page.get_by_role("button", name="选歌", exact=True).click()
        expect(page.locator("#result-count")).to_contain_text("选出 2 首 · 可播 0 首")
        expect(page.locator("#play-all")).to_be_disabled()
        disabled = page.evaluate("""() => {
            document.querySelector('#rerank').click();
            return document.querySelector('#save-mix').disabled;
        }""")
        self.assertTrue(disabled, "重选中不能保存上一份规则")
        expect(page.locator("#result-count")).to_contain_text("仅从可播曲目选出 1 首 · 可播 1 首")
        expect(page.locator("#save-mix")).to_be_enabled()
        page.get_by_role("button", name="查看原选歌结果").click()
        expect(page.locator("#result-count")).to_contain_text("选出 2 首 · 可播 0 首")
        page.get_by_role("button", name="只从可播曲目重新选").click()
        expect(page.locator("#result-count")).to_contain_text("仅从可播曲目选出 1 首 · 可播 1 首")
        page.click("#save-toggle")
        page.get_by_role("textbox", name="新歌单名称").fill("练习可播")
        page.get_by_role("button", name="保存选歌规则", exact=True).click()
        expect(page.locator("#save-status")).to_contain_text("已保存选歌规则「练习可播」")
        page.click("#save-toggle")
        page.get_by_role("textbox", name="新歌单名称").fill("练习可播")
        page.get_by_role("button", name="保存选歌规则", exact=True).click()
        expect(page.locator("#save-status")).to_contain_text("这个歌单名称已存在")
        page.get_by_role("button", name="播放全部").click()
        page.wait_for_function("""() => {
            const audio = document.querySelector('#audio');
            return !audio.paused && audio.currentTime > 0.1;
        }""")
        before = page.locator("#audio").get_attribute("src")
        page.get_by_role("button", name="同步曲库").click()
        expect(page.locator("#result-count")).to_contain_text("仅从可播曲目选出 2 首 · 可播 2 首")
        expect(page.locator("#queue-list li")).to_have_count(1)
        self.assertEqual(page.locator("#audio").get_attribute("src"), before)
        self.assertFalse(page.locator("#audio").evaluate("(audio) => audio.paused"))
        page.click("#saved")
        page.get_by_role("button", name="练习可播", exact=True).click()
        expect(page.locator("#result-title")).to_have_text("练习可播")
        expect(page.locator("#result-count")).to_contain_text("仅从可播曲目选出 2 首 · 可播 2 首")
        self.assertTrue(page.evaluate("document.body.scrollWidth <= innerWidth"))
        self.assertFalse(errors)
        self.assertFalse(self.read("getPlaylists").get("playlists", {}).get("playlist"))
