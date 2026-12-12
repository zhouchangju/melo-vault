"""Optional real browser handoff test. No personal accounts or listening history."""

import json
import os
import secrets
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from threading import Thread

from melo_vault import catalog, db, mixes, navidrome, relay
from tests.test_catalog import playlist, snapshot, song
from tests.test_real_server import disposable_server


def wait_for(page, expression):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        if page.evaluate(expression):
            return
        page.wait_for_timeout(100)
    raise AssertionError(f"Browser state did not converge: {expression}")


@unittest.skipUnless(
    os.environ.get("MELO_TEST_BROWSER") == "1" and os.environ.get("MELO_TEST_NAVIDROME"),
    "Requires Playwright, Chromium, WebKit and a local Navidrome executable",
)
class BrowserPlaybackTest(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(disposable_server(os.environ["MELO_TEST_NAVIDROME"], self.home))
        self.password = secrets.token_urlsafe(24)
        secret = self.home / "listener.password"
        secret.touch(mode=0o600)
        secret.write_text(self.password)
        fixture = self.home / "test.json"
        fixture.write_text(json.dumps(snapshot(
            playlists=[playlist("study", name="备考")],
            songs=[song("qqDemo", title="历史收藏", lists=["study"])],
        )))
        with closing(db.connect(self.home)) as conn:
            catalog.import_qq(conn, fixture)
            navidrome.sync(conn, navidrome.Client.from_home(self.home))
            mixes.save(conn, "复习", {"include_history": ["备考"]})
        server = self.enterContext(relay.RelayServer(self.home, 0))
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

    def page(self, browser, device=None):
        opts = dict(self.pw.devices[device]) if device else {"viewport": {"width": 1280, "height": 850}}
        opts.pop("default_browser_type", None)
        context = browser.new_context(**opts, locale="zh-CN", service_workers="allow")
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("request", lambda req: self.assertTrue(req.url.startswith(self.url), "unexpected external request"))
        page.goto(self.url)
        page.fill("#password", self.password)
        page.click("#login")
        wait_for(page, "document.querySelectorAll('#results li.result').length === 3")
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
        desktop.select_option("#saved", label="复习")
        desktop.click("#open-saved")
        links = desktop.locator("#results a")
        self.assertEqual(links.first.get_attribute("href"), "https://i2.y.qq.com/a/song/qqDemo")
        self.assertTrue(desktop.is_disabled("#play-all"))
        desktop.click("#catalog")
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
        desktop.click("#logout")
        desktop.locator("#login-form").wait_for(state="visible")
        self.assertEqual(self.errors, [])

    def test_last_song_finishes_and_is_counted_once(self):
        page = self.page(self.chromium)
        page.locator("[data-play-key]").last.click()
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
