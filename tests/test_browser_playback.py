"""Optional real browser handoff test. No personal accounts or listening history."""

import io
import json
import os
import secrets
import tempfile
import time
import unittest
import wave
from contextlib import closing
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from melo_vault import catalog, db, mixes, navidrome, relay
from tests.test_catalog import playlist, snapshot, song
from tests.test_real_server import disposable_server
from tests.test_relay import Upstream


def wait_for(page, expression):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        if page.evaluate(expression):
            return
        page.wait_for_timeout(100)
    raise AssertionError(f"Browser state did not converge: {expression}")


class BrowserFixture(unittest.TestCase):
    def start_browser(self):
        from playwright.sync_api import sync_playwright

        self.password = secrets.token_urlsafe(24)
        secret = self.home / "listener.password"
        secret.touch(mode=0o600)
        secret.write_text(self.password)
        server = self.enterContext(relay.RelayServer(self.home, 0))
        self.reports = self.enterContext(patch.object(server.client, "call", wraps=server.client.call))
        self.url = f"http://127.0.0.1:{server.server_port}/"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=3)
        self.addCleanup(server.shutdown)
        self.pw = self.enterContext(sync_playwright())
        self.errors = []
        self.chromium = self.pw.chromium.launch(
            executable_path=os.environ.get("MELO_CHROMIUM"),
            args=["--mute-audio", "--proxy-server=direct://", "--proxy-bypass-list=*"],
        )
        self.addCleanup(self.chromium.close)

    def page(self, browser, device=None, *, tracks=3, service_workers="allow"):
        opts = dict(self.pw.devices[device]) if device else {"viewport": {"width": 1280, "height": 850}}
        opts.pop("default_browser_type", None)
        context = browser.new_context(**opts, locale="zh-CN", service_workers=service_workers)
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("request", lambda req: self.assertTrue(
            req.url.startswith((self.url, "blob:" + self.url)), "unexpected external request"))
        page.goto(self.url)
        page.fill("#password", self.password)
        page.click("#login")
        wait_for(page, f"document.querySelectorAll('#results li.result').length === {tracks}")
        self.assertTrue(page.evaluate("document.body.scrollWidth <= innerWidth"))
        return page

    def playing(self, page):
        try:
            wait_for(page, """() => {
              const audio = document.getElementById('audio');
              return audio.currentTime > 0.15 && !audio.paused && !audio.muted;
            }""")
        except AssertionError as error:
            self.fail(f"Playback failed: {page.locator('#player-status').text_content()} {self.errors} {error}")


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright and Chromium")
class BrowserReconnectTest(BrowserFixture):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.upstream = Upstream()
        audio = io.BytesIO()
        with wave.open(audio, "wb") as stream:
            stream.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
            stream.writeframes(b"\x80" * (8000 * 100))
        self.upstream.audio = audio.getvalue()
        self.upstream.content_type = "audio/wav"
        (self.home / "navidrome.json").touch(mode=0o600)
        self.enterContext(patch.object(navidrome.Client, "from_home", return_value=self.upstream))
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": "offline-track", "title": "离线接力测试", "duration": 100},
            ])
        self.start_browser()

    def saved_state(self, page):
        return page.request.get(self.url + "api/state").json()

    def seek(self, page, ms):
        page.eval_on_selector("#seek", """(seek, ms) => {
            seek.value = ms;
            seek.dispatchEvent(new Event('change'));
        }""", ms)

    def disconnect_with_paused_progress(self, page):
        page.click("#play-all")
        self.playing(page)
        wait_for(page, """() => {
            const audio = document.querySelector('#audio');
            return audio.buffered.length && audio.buffered.end(0) >= 90;
        }""")
        self.seek(page, 55000)
        wait_for(page, """async () => {
            const state = await (await fetch('/api/state')).json();
            return state.playing && state.position_ms >= 55000;
        }""")
        page.context.set_offline(True)
        with page.expect_event("requestfailed", predicate=lambda request: request.url.endswith("/api/transport")):
            page.click("#play")
        with page.expect_event("requestfailed", predicate=lambda request: request.url.endswith("/api/transport")):
            self.seek(page, 84000)
        self.assertTrue(page.eval_on_selector("#audio", "audio => audio.paused && audio.currentTime === 84"))
        saved = self.saved_state(page)
        self.assertTrue(saved["playing"])
        self.assertLess(saved["position_ms"], 60000)
        return saved

    def test_reconnect_saves_latest_paused_seek(self):
        page = self.page(self.chromium, tracks=1)
        before = self.disconnect_with_paused_progress(page)
        page.context.set_offline(False)
        wait_for(page, """async () => {
            const state = await (await fetch('/api/state')).json();
            return !state.playing && state.position_ms === 84000;
        }""")
        after = self.saved_state(page)
        self.assertEqual((after["owner"], after["epoch"]), (before["owner"], before["epoch"]))
        self.assertTrue(page.eval_on_selector("#audio", "audio => audio.paused"))
        self.assertEqual(self.errors, [])

    def test_reconnect_discards_progress_after_transfer(self):
        page = self.page(self.chromium, tracks=1)
        target = self.page(self.chromium, tracks=1)
        before = self.disconnect_with_paused_progress(page)
        target.locator("#claim").click()
        self.playing(target)
        page.context.set_offline(False)
        page.locator("#player-status").get_by_text("播放已切换到另一台设备。").wait_for()
        after = self.saved_state(target)
        self.assertEqual(after["epoch"], before["epoch"] + 1)
        self.assertNotEqual(after["owner"], before["owner"])
        self.assertTrue(after["playing"])
        self.assertLess(after["position_ms"], 65000)
        self.assertEqual(self.errors, [])

    def test_reporting_warning_keeps_audio_playing(self):
        self.reports.side_effect = OSError("synthetic report error")
        page = self.page(self.chromium, tracks=1)
        page.click("#play-all")
        page.get_by_text("接力状态已保存，音乐服务的播放记录上报失败。", exact=True).wait_for()
        self.playing(page)
        self.assertTrue(self.saved_state(page)["playing"])
        self.assertEqual(self.errors, [])


@unittest.skipUnless(
    os.environ.get("MELO_TEST_BROWSER") == "1" and os.environ.get("MELO_TEST_NAVIDROME"),
    "Requires Playwright, Chromium, WebKit and a local Navidrome executable",
)
class BrowserPlaybackTest(BrowserFixture):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(disposable_server(os.environ["MELO_TEST_NAVIDROME"], self.home))
        fixture = self.home / "test.json"
        fixture.write_text(json.dumps(snapshot(
            playlists=[playlist("study", name="备考")],
            songs=[song("qqDemo", title="历史收藏", lists=["study"])],
        )))
        with closing(db.connect(self.home)) as conn:
            catalog.import_qq(conn, fixture)
            navidrome.sync(conn, navidrome.Client.from_home(self.home))
            mixes.save(conn, "复习", {"include_history": ["备考"]})
        self.start_browser()

    def transfer(self, source, target):
        before = source.evaluate("document.querySelector('#audio').currentTime")
        title = source.inner_text("#now-title")
        last_displayed = target.inner_text("#now-title")
        target.click("#claim")
        try:
            self.playing(target)
        except AssertionError as error:
            audio = target.evaluate("""() => {
                const a = document.querySelector('#audio');
                return [a.paused, a.muted, a.currentTime, a.error?.code || 0,
                        document.querySelector('#now-title').textContent, a.currentSrc.split('?')[1]];
            }""")
            self.fail(f"Before claim: {last_displayed}, source: {title}, after claim: {audio}. {error}")
        self.assertEqual(target.inner_text("#now-title"), title)
        position = target.evaluate("document.querySelector('#audio').currentTime")
        self.assertGreaterEqual(position, before - 3.3)
        self.assertLessEqual(position, before + 3.3)
        wait_for(source, "document.querySelector('#audio').paused")
        self.assertEqual(target.locator("#queue-list li").count(), 3)

    def test_mac_ios_android_and_back(self):
        webkit = self.pw.webkit.launch()
        self.addCleanup(webkit.close)
        desktop = self.page(self.chromium)
        iphone = self.page(webkit, "iPhone 14")
        android = self.page(self.chromium, "Pixel 7")
        desktop.click("#saved")
        desktop.get_by_role("button", name="复习", exact=True).click()
        links = desktop.locator("#results a")
        self.assertEqual(links.first.get_attribute("href"), "https://i2.y.qq.com/a/song/qqDemo")
        self.assertTrue(desktop.is_disabled("#play-all"))
        desktop.click("#restore-catalog")
        desktop.click("#play-all")
        self.playing(desktop)
        desktop.evaluate("""() => {
            const seek = document.getElementById('seek');
            seek.value = '4100';
            seek.dispatchEvent(new Event('change'));
        }""")
        wait_for(desktop, "document.querySelector('#audio').currentTime > 4")
        wait_for(desktop, "async () => (await (await fetch('/api/state')).json()).position_ms >= 4000")
        self.transfer(desktop, iphone)
        iphone.click("#next")
        wait_for(iphone, "document.querySelector('#queue-list li:nth-child(2)').hasAttribute('aria-current')")
        self.playing(iphone)
        self.transfer(iphone, android)
        android.click("#play")
        wait_for(android, "document.querySelector('#audio').paused")
        android.click("#play")
        self.playing(android)
        self.transfer(android, desktop)
        desktop.click("#play")
        wait_for(desktop, "document.querySelector('#audio').paused")
        desktop.fill("#request", "来一首适合写代码的歌")
        desktop.click("#generate")
        wait_for(desktop, "document.querySelectorAll('#results .result').length === 1")
        desktop.locator("#results summary").first.click()
        desktop.locator('[data-action="fit"]').first.click()
        desktop.get_by_text("已记录", exact=True).wait_for(state="visible")
        desktop.locator('[data-action="reset"]').first.click()
        desktop.get_by_text("已清除偏好", exact=True).wait_for(state="visible")
        desktop.click("#device-trigger")
        desktop.click("#logout")
        desktop.locator("#login-form").wait_for(state="visible")
        self.assertEqual(self.errors, [])

    def test_last_song_finishes_and_is_counted_once(self):
        page = self.page(self.chromium)
        page.locator("#results [data-play-key]").last.click()
        self.playing(page)
        page.evaluate("""() => {
            const seek = document.getElementById('seek');
            seek.value = '11200';
            seek.dispatchEvent(new Event('change'));
        }""")
        wait_for(page, "document.querySelector('#audio').ended")
        wait_for(page, "async () => !(await (await fetch('/api/state')).json()).playing")
        client = navidrome.Client.from_home(self.home)
        self.assertEqual(navidrome.now_playing(client)["count"], 0)
        rows = client.call("search3", query="")["searchResult3"]["song"]
        self.assertEqual(sum(row.get("playCount", 0) for row in rows), 1)
        self.assertEqual(self.errors, [])

    def test_same_tab_sign_in_requires_claim_and_saves_new_progress(self):
        page = self.page(self.chromium)
        page.click("#play-all")
        self.playing(page)
        original = page.request.get(self.url + "api/state").json()
        page.click("#device-trigger")
        page.click("#logout")
        page.locator("#login-form").wait_for(state="visible")
        page.fill("#password", self.password)
        page.click("#login")
        page.locator("#claim").wait_for(state="visible")
        self.assertTrue(page.evaluate("document.querySelector('#audio').paused"))
        page.click("#claim")
        self.playing(page)
        claimed = page.request.get(self.url + "api/state").json()
        self.assertNotEqual(original["owner"], claimed["owner"])
        self.assertEqual(claimed["epoch"], original["epoch"] + 1)
        page.click("#play")
        wait_for(page, "async () => !(await (await fetch('/api/state')).json()).playing")
        self.assertEqual(self.errors, [])

    def test_shuffle_reorders_remaining_tracks_without_restarting(self):
        page = self.page(self.chromium)
        page.evaluate("""() => {
            const random = crypto.getRandomValues.bind(crypto);
            crypto.getRandomValues = (array) => array instanceof Uint32Array ? array.fill(0) : random(array);
        }""")
        with page.expect_response(lambda response: response.url.endswith("/api/transport")
                                  and response.request.post_data_json.get("action") == "update"
                                  and response.request.post_data_json["playing"]) as started:
            page.click("#play-all")
        self.assertEqual(started.value.status, 200)
        self.playing(page)
        original = page.request.get(self.url + "api/state").json()
        page.click("#shuffle")
        page.locator('#shuffle[aria-pressed="true"]').wait_for()
        shuffled = page.request.get(self.url + "api/state").json()
        self.assertEqual(shuffled["items"], [original["items"][0], *reversed(original["items"][1:])])
        page.click("#queue-panel")
        self.assertEqual(page.locator("#queue-list .track-title").all_text_contents(), [
            item["title"] for item in shuffled["items"]
        ])
        self.assertEqual(page.locator("#queue-list .track-meta").all_text_contents(), [
            "、".join(item["artists"]) for item in shuffled["items"]
        ])
        page.click("#shuffle")
        page.locator('#shuffle[aria-pressed="false"]').wait_for()
        restored = page.request.get(self.url + "api/state").json()
        self.assertEqual(restored["items"], original["items"])
        self.assertEqual(restored["epoch"], original["epoch"])
        self.assertEqual(page.locator("#queue-list .track-title").all_text_contents(), [
            item["title"] for item in original["items"]
        ])
        page.click("#shuffle")
        page.locator('#shuffle[aria-pressed="true"]').wait_for()
        before_end = [call.kwargs["state"] for call in self.reports.call_args_list if call.args == ("reportPlayback",)]
        self.assertEqual([state for state in before_end if state in ("starting", "stopped")], ["starting"])
        self.assertEqual(shuffled["epoch"], original["epoch"])
        self.assertFalse(page.evaluate("document.querySelector('#audio').paused"))

        page.eval_on_selector("#audio", "audio => { audio.currentTime = audio.duration - 0.2; }")
        wait_for(page, """async () => (await (await fetch('/api/state')).json()).index === 1""")
        self.playing(page)
        events = [(call.kwargs["state"], call.kwargs["mediaId"]) for call in self.reports.call_args_list
                  if call.args == ("reportPlayback",) and call.kwargs["state"] in ("starting", "stopped")]
        self.assertEqual(events, [
            ("starting", original["items"][0]["nav_id"]), ("stopped", original["items"][0]["nav_id"]),
            ("starting", shuffled["items"][1]["nav_id"]),
        ])
        self.assertEqual(self.errors, [])

    def test_natural_end_during_shuffle_is_saved_before_advance(self):
        page = self.page(self.chromium)
        page.click("#play-all")
        self.playing(page)
        original = page.request.get(self.url + "api/state").json()
        ending_position = round(page.eval_on_selector("#audio", "audio => audio.duration") * 1000)
        updates = []

        def hold_reorder(route):
            data = route.request.post_data_json
            if data["action"] == "reorder":
                page.eval_on_selector("#audio", "audio => { audio.currentTime = audio.duration - 0.2; }")
                wait_for(page, "document.querySelector('#audio').ended")
            if data["action"] == "update":
                updates.append(data)
            route.continue_()

        page.route("**/api/transport", hold_reorder)
        page.click("#shuffle")
        wait_for(page, """async () => (await (await fetch('/api/state')).json()).index === 1""")
        finished = next(update for update in updates if update.get("ended"))
        advance = next(update for update in updates if update["index"] == 1)
        self.assertEqual((finished["epoch"], finished["index"], finished["position_ms"], finished["playing"]),
                         (original["epoch"], 0, ending_position, False))
        self.assertLess(finished["seq"], advance["seq"])
        self.assertEqual(self.errors, [])
