import hashlib
import io
import os
import tempfile
import unittest
import wave
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch
from urllib.parse import urlsplit

from melo_vault import catalog, db, navidrome, relay
from tests.test_browser_playback import BrowserFixture, wait_for
from tests.test_relay import Upstream


def tone(level):
    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setparams((1, 1, 24000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes([level]) * 24000 * 60)
    return data.getvalue()


class OfflineUpstream(Upstream):
    content_type = "audio/wav"

    def __init__(self):
        super().__init__()
        self.originals = {"one": tone(128), "two": tone(129), "bad": tone(130)}
        self.block_second = Event()
        self.release_second = Event()

    def stream(self, nav_id, range_header=None):
        if nav_id == "two" and not range_header:
            self.block_second.set()
            self.release_second.wait(1.8)
        raw = self.originals[nav_id]
        headers = {"Content-Type": self.content_type}
        start, end = 0, len(raw) - 1
        if range_header:
            first, last = range_header.removeprefix("bytes=").split("-")
            start = int(first) if first else max(0, len(raw) - int(last))
            end = min(end, int(last)) if last and first else end
            headers["Content-Range"] = f"bytes {start}-{end}/{len(raw)}"
        data = raw[start:end + 1]
        self.streams.append((nav_id, range_header))
        response = io.BytesIO(data)
        response.status = 206 if range_header else 200
        response.headers = {**headers, "Content-Length": str(len(data))}
        return response


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright and Chromium")
class OfflineBrowserTest(BrowserFixture):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.upstream = OfflineUpstream()
        self.unreachable = False
        self.scope = "fictional-profile-a"
        self.writes = []
        (self.home / "navidrome.json").touch(mode=0o600)
        self.enterContext(patch.object(navidrome.Client, "from_home", return_value=self.upstream))
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": "one", "title": "单曲 A", "artist": "歌手", "duration": 60},
                {"id": "two", "title": "单曲 B", "artist": "歌手", "duration": 60},
                {"id": "bad", "title": "校验失败", "artist": "歌手", "duration": 60},
            ])
        route = relay.RelayHandler._route
        fixture = self

        def route_fixture(handler):
            path = urlsplit(handler.path).path
            if fixture.unreachable:
                handler.close_connection = True
                return
            if path == "/api/transport" and handler.command == "POST":
                fixture.writes.append(path)
            if path != "/api/cache-index":
                return route(handler)
            handler.host = handler.headers["Host"].lower()
            if not handler.server.sessions.authorized(handler._token(), handler.host):
                return handler._json({"error": "请先登录"}, 401)
            with closing(db.connect(fixture.home)) as conn:
                rows = handler._home(conn, None)["items"]
            items = []
            for row in rows:
                raw = fixture.upstream.originals[row["nav_id"]]
                checksum = hashlib.sha256(raw).hexdigest() if row["nav_id"] != "bad" else "0" * 64
                items.append(row | {"sha256": checksum, "size": len(raw)})
            handler._json({"scope": fixture.scope, "items": items})

        self.enterContext(patch.object(relay.RelayHandler, "_route", route_fixture))
        self.start_browser()
        self.browser = self.chromium
        if os.environ.get("MELO_TEST_OFFLINE_WEBKIT") == "1":
            self.browser = self.pw.webkit.launch()
            self.addCleanup(self.browser.close)

    def open_sheet(self, page):
        page.click("#device-trigger")
        page.click("#offline-trigger")

    def start_track(self, page, title):
        page.get_by_role("button", name=f"播放 {title}", exact=True).click()
        self.playing(page)

    def test_normal_playback_is_reused_and_cold_offline_playback_stays_local(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13")
        self.open_sheet(page)
        page.check("#offline-enabled")
        expect(page.locator("#offline-summary")).to_have_text("0 首原件 · 0 首已保留 · 0.0 MiB")
        page.click("#offline-close")
        self.start_track(page, "单曲 A")
        self.open_sheet(page)
        expect(page.locator("#offline-download-list li")).to_have_count(1)
        expect(page.locator("#offline-summary")).to_contain_text("0 首已保留")
        requests = len(self.upstream.streams)
        page.click("#offline-song")
        expect(page.locator("#offline-summary")).to_contain_text("1 首已保留")
        self.assertEqual(len(self.upstream.streams), requests)
        raw = self.upstream.originals["one"]
        online_hash = page.evaluate("""async () => {
          const response = await fetch(document.querySelector('#audio').src);
          const digest = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
          return Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('');
        }""")
        self.assertEqual(online_hash, hashlib.sha256(raw).hexdigest())
        self.assertEqual(len(self.upstream.streams), requests)
        page.click("#offline-close")
        before = len(self.writes)
        self.unreachable = True
        page.context.set_offline(True)
        context = page.context
        page.close()
        cold = context.new_page()
        cold.on("pageerror", lambda error: self.errors.append(str(error)))
        cold.goto(self.url)
        expect(cold.locator("#offline-library")).to_be_visible()
        self.assertTrue(cold.evaluate("document.body.scrollWidth <= innerWidth"))
        cold.get_by_role("button", name="播放 单曲 A", exact=True).click()
        self.playing(cold)
        expect(cold.locator("#disc-title")).to_have_text("单曲 A")
        cold.locator("#seek").evaluate("""seek => {
          seek.value = 32000;
          seek.dispatchEvent(new Event('change'));
        }""")
        wait_for(cold, "document.querySelector('#audio').currentTime >= 32")
        ranges = cold.evaluate("""async () => {
          const source = document.querySelector('#audio').src;
          const get = range => fetch(source, { headers: { Range: range } });
          const valid = await get('bytes=1048574-1048578');
          const suffix = await get('bytes=-3');
          const invalid = await get('bytes=99999999-');
          return [
            valid.status, valid.headers.get('Content-Range'), Array.from(new Uint8Array(await valid.arrayBuffer())),
            suffix.status, Array.from(new Uint8Array(await suffix.arrayBuffer())),
            invalid.status, invalid.headers.get('Content-Range'),
          ];
        }""")
        self.assertEqual(ranges, [206, f"bytes 1048574-1048578/{len(raw)}", list(raw[1048574:1048579]),
                                  206, list(raw[-3:]), 416, f"bytes */{len(raw)}"])
        self.assertEqual(len(self.writes), before)
        self.unreachable = False
        context.set_offline(False)
        wait_for(cold, "document.querySelector('#audio').currentTime > 32.6")
        expect(cold.locator("#offline-library")).to_be_visible()
        cold.click("#play")
        expect(cold.locator("#offline-library")).to_be_hidden()
        expect(cold.locator("#selection")).to_be_visible()
        self.assertEqual(len(self.writes), before)
        self.assertTrue(cold.locator("#audio").evaluate("audio => audio.paused"))
        self.assertFalse(self.errors)

    def test_partial_responses_are_not_saved_and_scope_change_clears_originals(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13")
        self.open_sheet(page)
        page.check("#offline-enabled")
        partial = page.evaluate("""async () => {
          const data = await (await fetch('/api/home')).json();
          const track = data.items.find(item => item.nav_id === 'one');
          const url = '/api/audio?' + new URLSearchParams({ key: track.key, nav_id: track.nav_id });
          const res = await fetch(url, { headers: { Range: 'bytes=0-1' } });
          return [res.status, (await res.arrayBuffer()).byteLength];
        }""")
        self.assertEqual(partial, [206, 2])
        page.click("#offline-close")
        self.open_sheet(page)
        expect(page.locator("#offline-summary")).to_contain_text("0 首原件")
        page.click("#offline-all")
        expect(page.locator("#offline-confirm-text")).to_contain_text("3 首原件")
        self.assertEqual(self.upstream.streams, [("one", "bytes=0-1")])
        self.upstream.release_second.set()
        page.click("#offline-confirm-all")
        expect(page.locator("#offline-status")).to_contain_text("部分原件")
        expect(page.locator("#offline-summary")).to_contain_text("2 首已保留")
        self.assertNotIn("校验失败", page.locator("#offline-download-list").text_content())
        good_streams = [entry for entry in self.upstream.streams if entry[1] is None and entry[0] != "bad"]
        page.click("#offline-resume")
        expect(page.locator("#offline-status")).to_contain_text("部分原件")
        expect(page.locator("#offline-resume")).to_be_visible()
        self.assertEqual(good_streams, [entry for entry in self.upstream.streams if entry[1] is None and entry[0] != "bad"])
        self.scope = "fictional-profile-b"
        page.reload()
        self.open_sheet(page)
        expect(page.locator("#offline-summary")).to_contain_text("0 首原件")
        expect(page.locator("#offline-enabled")).not_to_be_checked()
        self.assertFalse(self.errors)

    def test_offline_playlist_advances_at_the_end_of_an_original(self):
        from playwright.sync_api import expect

        page = self.page(self.browser)
        self.upstream.release_second.set()
        self.open_sheet(page)
        page.check("#offline-enabled")
        page.click("#offline-all")
        page.click("#offline-confirm-all")
        expect(page.locator("#offline-summary")).to_contain_text("2 首已保留")
        self.unreachable = True
        page.context.set_offline(True)
        page.reload()
        expect(page.locator("#offline-library")).to_be_visible()
        page.locator("#offline-playlist button").first.click()
        self.playing(page)
        page.locator("#audio").evaluate("a => { a.currentTime = a.duration - 0.15; }")
        expect(page.locator("#offline-playlist li").nth(1)).to_have_attribute("aria-current", "true")
        self.playing(page)
        self.assertFalse(self.errors)

    def test_offline_logout_revokes_session_when_server_returns(self):
        from playwright.sync_api import expect

        page = self.page(self.browser)
        self.open_sheet(page)
        page.check("#offline-enabled")
        page.click("#offline-close")
        self.start_track(page, "单曲 A")
        self.open_sheet(page)
        expect(page.locator("#offline-download-list li")).to_have_count(1)
        self.unreachable = True
        page.context.set_offline(True)
        page.reload()
        expect(page.locator("#offline-library")).to_be_visible()
        page.click("#device-trigger")
        page.click("#logout")
        expect(page.locator("#login-form")).to_be_visible()
        expect(page.locator("#login")).to_be_enabled()
        self.unreachable = False
        page.context.set_offline(False)
        page.reload()
        expect(page.locator("#login-form")).to_be_visible()
        wait_for(page, "async () => (await fetch('/api/home')).status === 401")
        self.assertFalse(self.errors)

    def test_failed_logout_retries_after_relay_recovers_without_reload(self):
        from playwright.sync_api import expect

        page = self.page(self.browser)
        self.unreachable = True
        page.click("#device-trigger")
        page.click("#logout")
        expect(page.locator("#login-form")).to_be_visible()
        expect(page.locator("#login")).to_be_enabled(timeout=13000)
        self.unreachable = False
        wait_for(page, "async () => (await fetch('/api/home')).status === 401")
        self.assertFalse(self.errors)

    def test_expired_session_locks_downloads_until_same_account_reauthenticates(self):
        from playwright.sync_api import expect

        page = self.page(self.browser)
        self.open_sheet(page)
        page.check("#offline-enabled")
        page.click("#offline-close")
        self.start_track(page, "单曲 A")
        self.open_sheet(page)
        expect(page.locator("#offline-download-list li")).to_have_count(1)
        page.click("#offline-song")
        expect(page.locator("#offline-summary")).to_contain_text("1 首已保留")
        page.context.clear_cookies()
        page.reload()
        expect(page.locator("#login-form")).to_be_visible()
        self.unreachable = True
        page.context.set_offline(True)
        page.reload()
        expect(page.locator("#login-form")).to_be_visible()
        expect(page.locator("#offline-library")).to_be_hidden()
        self.unreachable = False
        page.context.set_offline(False)
        page.reload()
        page.fill("#password", self.password)
        page.click("#login")
        self.open_sheet(page)
        expect(page.locator("#offline-summary")).to_contain_text("1 首已保留")
        expect(page.locator("#offline-enabled")).to_be_checked()
        self.assertFalse(self.errors)

    def test_cancel_then_resume_and_explicit_logout(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13")
        self.open_sheet(page)
        page.check("#offline-enabled")
        page.click("#offline-all")
        page.click("#offline-confirm-all")
        self.assertTrue(self.upstream.block_second.wait(4))
        page.click("#offline-cancel")
        expect(page.locator("#offline-status")).to_contain_text("已取消")
        self.upstream.release_second.set()
        page.click("#offline-resume")
        expect(page.locator("#offline-summary")).to_contain_text("2 首已保留")
        page.click("#offline-close")
        if not page.locator("#device-panel").is_visible():
            page.click("#device-trigger")
        page.click("#logout")
        expect(page.locator("#login-form")).to_be_visible()
        wait_for(page, """async () => (await fetch('/api/home')).status === 401""")
        self.unreachable = True
        page.context.set_offline(True)
        page.reload()
        expect(page.locator("#login-form")).to_be_visible()
        expect(page.locator("#offline-library")).to_be_hidden()
        self.assertFalse(self.errors)

    def test_offline_opt_in_and_unpinned_cleanup(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13")
        self.open_sheet(page)
        expect(page.locator("#offline-enabled")).not_to_be_checked()
        page.click("#offline-close")
        self.start_track(page, "单曲 A")
        self.open_sheet(page)
        expect(page.locator("#offline-summary")).to_contain_text("1 首原件")
        self.unreachable = True
        page.context.set_offline(True)
        page.reload()
        expect(page.locator("#login-form")).to_be_visible()
        expect(page.locator("#offline-library")).to_be_hidden()
        self.unreachable = False
        page.context.set_offline(False)
        page.reload()
        self.open_sheet(page)
        expect(page.locator("#offline-summary")).to_contain_text("1 首原件")
        page.click("#offline-trim")
        expect(page.locator("#offline-summary")).to_contain_text("0 首原件")
        self.assertFalse(self.errors)
