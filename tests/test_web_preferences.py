"""Browser tests for selection and feedback with disposable catalog data."""

import json
import os
import secrets
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Thread

from melo_vault import catalog, db, mixes, navidrome, relay
from tests.test_catalog import playlist, snapshot, song
from tests.test_real_server import disposable_server


@unittest.skipUnless(
    os.environ.get("MELO_TEST_BROWSER") == "1" and os.environ.get("MELO_TEST_NAVIDROME"),
    "Requires Playwright, Chromium and a local Navidrome executable",
)
class BrowserPreferencesTest(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(disposable_server(os.environ["MELO_TEST_NAVIDROME"], home))
        password = secrets.token_urlsafe(24)
        secret = home / "listener.password"
        secret.touch(mode=0o600)
        secret.write_text(password)
        fixture = home / "test.json"
        fixture.write_text(json.dumps(snapshot(
            playlists=[playlist("practice", count=3)],
            songs=[
                song("one", title="Lullaby", artists=["Trial"], album="Record 1", lists=["practice"]),
                song("two", title="Lullaby", artists=["Trial"], album="Record 2", lists=["practice"]),
                song("missing", title="Missing audio", lists=["practice"]),
            ],
        )))
        with closing(db.connect(home)) as conn:
            catalog.import_qq(conn, fixture)
            navidrome.sync(conn, navidrome.Client.from_home(home))
            mixes.save(conn, "练习原版", {
                "include_current": ["id:practice"], "scene": "coding", "limit": 2,
                "target_minutes": 1, "playable_only": True,
            })
        server = self.enterContext(relay.RelayServer(home, 0))
        self.origin = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=3)
        self.addCleanup(server.shutdown)
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(
            executable_path=os.environ.get("MELO_CHROMIUM"),
            args=["--proxy-server=direct://", "--proxy-bypass-list=*"],
        )
        self.addCleanup(browser.close)
        self.page = browser.new_page(locale="zh-CN")
        self.page.set_default_timeout(5000)
        self.page.goto(self.origin)
        self.page.fill("#password", password)
        self.page.click("#login")
        self.page.locator("#results [data-key]").first.wait_for()

    def api(self, path, data=None):
        request = self.page.request
        url = self.origin + path
        response = request.get(url) if data is None else request.post(
            url, data=data, headers={"Origin": self.origin},
        )
        self.assertTrue(response.ok, response.text())
        return response.json()

    def select(self, selector):
        from playwright.sync_api import expect

        with self.page.expect_response(lambda response: response.url.endswith("/api/mix")) as received:
            self.page.click(selector)
        self.assertTrue(received.value.ok, received.value.text())
        expect(self.page.locator("#save-toggle")).to_be_visible()
        expect(self.page.locator("#save-mix")).to_be_enabled()
        return received.value.json()

    def text_preview(self, phrase):
        self.page.fill("#request", phrase)
        return self.select("#generate")

    def visible_keys(self):
        return self.page.locator("#results .result").evaluate_all("rows => rows.map(row => row.dataset.key)")

    def test_follow_up_keeps_text_conditions_after_playable_rerank(self):
        self.api("/api/feedback", {"key": "qq:missing", "action": "like"})
        initial = self.text_preview("从「练习」选两首适合写代码的歌")
        self.assertEqual(initial["spec"]["include_current"], ["id:practice"])
        self.assertEqual(initial["scene"], "coding")
        self.assertEqual(initial["spec"]["limit"], 2)
        self.assertTrue(initial["can_rerank"])
        reranked = self.select("#rerank")
        self.assertTrue(reranked["spec"]["playable_only"])
        refreshed = self.text_preview("换一批")
        self.assertTrue(refreshed["spec"]["seed"])
        self.assertNotEqual(refreshed["spec"]["seed"], reranked["spec"]["seed"])
        self.assertEqual(refreshed["spec"], reranked["spec"] | {
            "seed": refreshed["spec"]["seed"], "mode": "random",
        })
        self.assertEqual(set(self.visible_keys()), {"qq:one", "qq:two"})
        restored = self.select("#rerank")
        self.assertEqual(restored["spec"], initial["spec"])

    def test_follow_up_saves_replays_and_preserves_original_rule_and_queue(self):
        standalone = self.text_preview("换一批")
        self.assertEqual(standalone["spec"]["mode"], "random")
        self.assertTrue(standalone["spec"]["seed"])
        self.page.click("#saved")
        original = self.select('#saved-list [data-name="练习原版"]')
        self.assertEqual(original["spec"]["target_minutes"], 1)
        first = self.api("/api/transport", {
            "action": "load", "device": "test", "label": "测试设备", "epoch": 0,
            "keys": ["qq:one"], "index": 0, "position_ms": 0,
            "playing": False, "repeat": "off", "shuffle": False,
        })

        refreshed = self.text_preview("换一批")
        self.assertEqual(refreshed["spec"], original["spec"] | {
            "seed": refreshed["spec"]["seed"], "mode": "random",
        })
        next_preview = self.text_preview("换一批")
        self.assertNotEqual(next_preview["spec"]["seed"], refreshed["spec"]["seed"])
        self.page.click("#save-toggle")
        self.page.fill("#mix-name", "练习换一批")
        self.page.click("#save-mix")
        self.page.get_by_text("已保存选歌规则「练习换一批」", exact=True).wait_for()
        self.page.click("#saved")
        replayed = self.select('#saved-list [data-name="练习换一批"]')
        self.assertEqual(replayed["spec"], next_preview["spec"])
        self.assertEqual(replayed["items"], next_preview["items"])
        self.assertEqual(self.api("/api/mix", {"name": "练习原版"})["spec"], original["spec"])
        self.assertEqual(self.api("/api/state"), first)

    def test_scene_and_global_feedback_have_separate_effects_and_resets(self):
        self.text_preview("从「练习」选三首适合写代码的歌")
        row = self.page.locator('#results [data-key="qq:missing"]')
        row.locator("summary").click()

        def apply(label, confirmation="已记录"):
            with self.page.expect_response(lambda response: response.url.endswith("/api/feedback")) as received:
                row.get_by_role("button", name=label, exact=True).click()
            self.assertTrue(received.value.ok, received.value.text())
            row.get_by_text(confirmation, exact=True).wait_for()
            return received.value.request.post_data_json

        def matches(scene, **spec):
            result = self.api("/api/mix", {"spec": {"keys": ["qq:missing"], "scene": scene} | spec})
            return [item["key"] for item in result["items"]]

        apply("适合这个场景")
        apply("全局喜欢")
        self.assertEqual(matches("sleep", liked_only=True), ["qq:missing"])
        apply("不适合这个场景")
        self.assertEqual(matches("coding"), [])
        self.assertEqual(matches("sleep"), ["qq:missing"])
        apply("全局不喜欢")
        self.assertEqual(matches("sleep"), [])
        apply("清除全局偏好", "已清除偏好")
        self.assertEqual(matches("coding"), [])
        self.assertEqual(matches("sleep"), ["qq:missing"])
        self.assertEqual(matches("sleep", liked_only=True), [])
        self.assertEqual(row.locator('[data-action="reset"]').inner_text(), "清除当前场景偏好")
        apply("清除当前场景偏好", "已清除偏好")
        self.assertEqual(matches("coding"), ["qq:missing"])
        snooze = apply("当前场景暂时少听（14 天）")
        self.assertEqual((snooze["scene"], snooze["days"]), ("coding", 14))
        self.assertEqual(matches("coding"), [])
        self.assertEqual(matches("sleep"), ["qq:missing"])
        self.text_preview("从「练习」选三首")
        row.locator("summary").click()
        snooze = apply("全局暂时少听（14 天）")
        self.assertEqual((snooze["scene"], snooze["days"]), ("", 14))
        self.assertEqual(matches("sleep"), [])
