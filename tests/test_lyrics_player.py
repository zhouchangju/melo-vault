import hashlib
import io
import json
import os
import tempfile
import unittest
import wave
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from melo_vault import catalog, db, navidrome, relay
from tests.test_browser_playback import BrowserFixture, wait_for
from tests.test_relay import Upstream


def timed_lyrics():
    return {
        "recording": "fixture-1",
        "kind": "word",
        "lines": [
            {
                "start": 1000, "end": 4500, "text": "云开，灯亮",
                "translation": "Clouds part, lamps glow",
                "words": [{"start": 1000, "end": 2000, "text": "云开"},
                          {"start": 2500, "end": 4500, "text": "灯亮"}],
            },
            *({"start": start, "end": start + 3000, "text": f"合成歌词 {index}"}
              for index, start in enumerate(range(7000, 85000, 4000), 1)),
        ],
    }


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright")
class LyricsPlayerTest(BrowserFixture):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        upstream = Upstream()
        data = io.BytesIO()
        with wave.open(data, "wb") as stream:
            stream.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
            stream.writeframes(b"\x80" * (8000 * 90))
        upstream.audio, upstream.content_type = data.getvalue(), "audio/wav"
        self.checksum = hashlib.sha256(upstream.audio).hexdigest()
        self.audio_size = len(upstream.audio)
        (self.home / "navidrome.json").touch(mode=0o600)
        self.enterContext(patch.object(navidrome.Client, "from_home", return_value=upstream))
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, upstream.server_key, [
                {"id": "a", "title": "云幕", "artist": "合成歌手", "album": "测试专辑", "duration": 90},
                {"id": "b", "title": "纸灯", "artist": "另一位歌手", "duration": 90},
            ])
        self.start_browser()

    def phone(self):
        opts = dict(self.pw.devices["iPhone 14"])
        opts.pop("default_browser_type")
        return opts

    def player(self, browser, device=None, *, reduced_motion="no-preference", responses=None):
        opts = self.phone() if device else {"viewport": {"width": 1280, "height": 850}}
        context = browser.new_context(**opts, service_workers="block", reduced_motion=reduced_motion)
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        seen = []
        responses = responses or {
            "a": timed_lyrics(),
            "b": {"recording": "fixture-2", "kind": "plain", "lines": [{"start": None, "text": "纸灯照在桌上"}]},
        }

        def lyrics(route):
            params = parse_qsl(urlsplit(route.request.url).query)
            seen.append(params)
            result = responses.get(dict(params)["nav_id"])
            if result is None:
                route.fulfill(status=503, json={})
            else:
                route.fulfill(json=result)

        page.route("**/api/lyrics?*", lyrics)
        page.goto(self.url)
        page.fill("#password", self.password)
        page.click("#login")
        wait_for(page, "document.querySelectorAll('#results li.result').length === 2")
        return page, seen

    @staticmethod
    def seek(page, ms):
        page.locator("#seek").evaluate("""(seek, ms) => {
            seek.value = ms;
            seek.dispatchEvent(new Event('change'));
        }""", ms)

    @staticmethod
    def metadata(page, title, artist, album=""):
        page.wait_for_function("""([title, artist, album]) => {
            const data = navigator.mediaSession.metadata;
            return data?.title === title && data.artist === artist && data.album === album;
        }""", arg=[title, artist, album])

    @staticmethod
    def open_settings(page):
        page.click("#device-trigger")
        if page.locator("#lyrics-settings").get_attribute("open") is None:
            page.locator("#lyrics-settings summary").click()

    def test_timed_lyrics_and_car_session_in_chromium_and_phone_webkit(self):
        from playwright.sync_api import expect

        webkit = self.pw.webkit.launch()
        self.addCleanup(webkit.close)
        for browser, device in ((self.chromium, None), (webkit, "iPhone 14")):
            with self.subTest(browser=browser.browser_type.name):
                page, seen = self.player(browser, device)
                expect(page.locator("#lyrics-open-disc")).to_be_hidden()
                self.assertEqual(seen, [])
                page.get_by_role("button", name="播放 云幕", exact=True).click()
                self.playing(page)
                self.metadata(page, "云幕", "合成歌手", "测试专辑")
                self.seek(page, 2800)
                expect(page.locator("#lyrics-preview-text")).to_have_text("云开，灯亮")
                self.assertEqual([key for key, value in seen[0]], ["key", "nav_id"])
                self.assertEqual(seen[0][1][1], "a")

                self.open_settings(page)
                expect(page.locator("#lyrics-car")).not_to_be_checked()
                page.check("#lyrics-car")
                self.metadata(page, "云开，灯亮", "云幕")
                page.select_option("#lyrics-car-style", "line")
                self.metadata(page, "云开，灯亮", "")
                page.click("#device-trigger")
                page.locator("#lyrics-open-disc").click()
                expect(page.locator("#lyrics-sheet")).to_be_visible()
                expect(page.locator("#lyrics-sheet #transport")).to_be_visible()
                expect(page.locator("#lyrics-sheet #seek")).to_be_visible()
                expect(page.locator("#lyrics-sheet .disc-rotor")).to_have_css("animation-play-state", "running")
                expect(page.locator("#audio")).to_have_count(1)
                self.assertTrue(page.evaluate("document.querySelector('#lyrics-sheet').scrollWidth === innerWidth"))
                self.seek(page, 2850)
                line = page.locator('.lyric-line[aria-current="true"]')
                expect(line).to_contain_text("Clouds part, lamps glow")
                self.assertEqual(line.locator(".lyric-text").text_content(), "云开，灯亮")
                self.assertEqual(line.locator(".lyric-word").first.evaluate(
                    "word => word.style.getPropertyValue('--word-progress')"), "100.00%")
                progress, lift = line.locator(".lyric-word").last.evaluate("""word => [
                    parseFloat(word.style.getPropertyValue('--word-progress')),
                    parseFloat(word.style.getPropertyValue('--word-lift'))
                ]""")
                self.assertTrue(0 < progress < 100)
                self.assertLess(lift, 0)
                page.click("#play")
                self.metadata(page, "云幕", "合成歌手", "测试专辑")
                expect(page.locator("#lyrics-sheet .disc-rotor")).to_have_css("animation-play-state", "paused")
                self.seek(page, 5400)
                expect(line).to_have_count(0)
                page.click("#play")
                self.playing(page)
                self.metadata(page, "云幕", "合成歌手", "测试专辑")
                self.seek(page, 7100)
                expect(line).to_contain_text("合成歌词 1")
                self.metadata(page, "合成歌词 1", "")
                if device:
                    page.click("#lyrics-close")
                else:
                    page.keyboard.press("Escape")
                expect(page.locator("#lyrics-sheet")).to_be_hidden()
                expect(page.locator("#playback #transport")).to_be_visible()
                expect(page.locator("#lyrics-open-disc")).to_be_focused()
                self.open_settings(page)
                page.uncheck("#lyrics-car")
                self.metadata(page, "云幕", "合成歌手", "测试专辑")
                page.click("#logout")
                wait_for(page, "navigator.mediaSession.metadata === null")
                expect(page.locator("#lyrics-open-disc")).to_be_hidden()
                self.assertFalse(self.errors)
                page.context.close()

    def test_scroll_seek_translation_and_recording_calibration(self):
        from playwright.sync_api import expect

        page, _ = self.player(self.chromium, reduced_motion="reduce")
        page.get_by_role("button", name="播放 云幕", exact=True).click()
        self.playing(page)
        self.seek(page, 2700)
        self.open_settings(page)
        page.uncheck("#lyrics-words")
        page.select_option("#lyrics-translation", "off")
        page.fill("#lyrics-offset", "500")
        page.locator("#lyrics-offset").press("Tab")
        page.click("#device-trigger")
        page.click("#lyrics-open-line")
        expect(page.locator("#lyrics-sheet .disc-rotor")).to_have_css("animation-name", "none")
        expect(page.locator(".lyric-word")).to_have_count(0)
        expect(page.locator(".lyric-translation")).to_have_count(0)
        scroll = page.locator("#lyrics-scroll")
        scroll.focus()
        page.keyboard.press("PageDown")
        expect(page.locator("#lyrics-follow")).to_be_visible()
        page.click("#play")
        self.seek(page, 20000)
        page.click("#lyrics-follow")
        expect(page.locator("#lyrics-follow")).to_be_hidden()
        active = page.locator('.lyric-line[aria-current="true"]')
        expect(active).to_have_text("合成歌词 4")
        wait_for(page, """() => {
            const viewport = document.querySelector('#lyrics-scroll').getBoundingClientRect();
            const row = document.querySelector('.lyric-line[aria-current="true"]')?.getBoundingClientRect();
            if (!row) return false;
            return Math.abs((row.y + row.height / 2) - (viewport.y + viewport.height / 2)) < 3;
        }""")
        page.get_by_role("button", name="合成歌词 4", exact=True).click()
        wait_for(page, "document.querySelector('#audio').currentTime === 19.5")

        page.click("#prev")
        wait_for(page, "document.querySelector('#audio').currentTime < 1")
        page.click("#prev")
        expect(page.locator("#lyrics-song")).to_have_text("纸灯")
        expect(page.locator(".lyric-line")).to_have_text("纸灯照在桌上")
        expect(page.locator("button.lyric-line")).to_have_count(0)
        page.click("#lyrics-close")
        self.open_settings(page)
        expect(page.locator("#lyrics-offset")).to_be_disabled()
        page.click("#device-trigger")
        page.get_by_role("button", name="播放 云幕", exact=True).click()
        self.playing(page)
        self.open_settings(page)
        expect(page.locator("#lyrics-offset")).to_have_value("500")
        page.click("#lyrics-reset-offset")
        expect(page.locator("#lyrics-offset")).to_have_value("0")
        page.reload()
        page.click("#claim")
        self.playing(page)
        self.open_settings(page)
        expect(page.locator("#lyrics-offset")).to_have_value("0")
        expect(page.locator("#lyrics-words")).not_to_be_checked()
        expect(page.locator("#lyrics-translation")).to_have_value("off")
        self.assertFalse(self.errors)

    def test_late_response_and_device_takeover(self):
        from playwright.sync_api import expect

        no_lyrics = {"recording": "fixture-2", "kind": "none", "lines": []}
        page, _ = self.player(self.chromium, responses={"a": timed_lyrics(), "b": no_lyrics})
        page.evaluate("""(payload) => {
            const fetchNormally = window.fetch;
            window.fetch = (url, options) => {
                if (typeof url === 'string' && url.startsWith('/api/lyrics?') && url.endsWith('nav_id=a')) {
                    return new Promise(resolve => {
                        window.releaseLyrics = () => resolve(new Response(JSON.stringify(payload)));
                    });
                }
                return fetchNormally(url, options);
            };
        }""", timed_lyrics())
        page.get_by_role("button", name="播放 云幕", exact=True).click()
        self.playing(page)
        wait_for(page, "typeof window.releaseLyrics === 'function'")
        page.get_by_role("button", name="播放 纸灯", exact=True).click()
        self.playing(page)
        page.click("#lyrics-open-line")
        expect(page.locator("#lyrics-status")).to_have_text("暂无歌词")
        page.evaluate("window.releaseLyrics()")
        expect(page.locator("#lyrics-song")).to_have_text("纸灯")
        expect(page.locator(".lyric-line")).to_have_count(0)
        self.metadata(page, "纸灯", "另一位歌手")
        page.click("#lyrics-close")

        page.get_by_role("button", name="播放 云幕", exact=True).click()
        self.playing(page)
        page.evaluate("window.releaseLyrics()")
        self.seek(page, 1500)
        self.open_settings(page)
        page.check("#lyrics-car")
        self.metadata(page, "云开，灯亮", "云幕")
        page.click("#device-trigger")
        page.click("#lyrics-open-line")

        other, seen = self.player(self.chromium, responses={"a": timed_lyrics(), "b": no_lyrics})
        expect(other.locator("#claim")).to_be_visible()
        self.assertEqual(seen, [])
        other.click("#claim")
        self.playing(other)
        expect(page.locator("#lyrics-sheet")).to_be_hidden()
        expect(page.locator("#lyrics-open-disc")).to_be_hidden()
        wait_for(page, "navigator.mediaSession.metadata === null")
        self.assertFalse(self.errors)

    def test_failed_lyrics_keep_normal_track_metadata(self):
        from playwright.sync_api import expect

        page, _ = self.player(self.chromium, responses={"a": None})
        self.open_settings(page)
        page.check("#lyrics-car")
        page.click("#device-trigger")
        page.get_by_role("button", name="播放 云幕", exact=True).click()
        self.playing(page)
        page.click("#lyrics-open-disc")
        expect(page.locator("#lyrics-status")).to_have_text("歌词暂时无法读取")
        self.metadata(page, "云幕", "合成歌手", "测试专辑")
        self.assertFalse(self.errors)

    def test_offline_lyrics_use_the_pinned_recording(self):
        from playwright.sync_api import expect

        route = relay.RelayHandler._route
        worker = (relay._WEB / "sw.js").read_text(encoding="utf-8")
        if '"/lyrics.js"' not in worker:
            worker += '\nshellPaths.push("/lyrics.js");\n'
        payload = {
            "recording": "fixture-1", "kind": "line",
            "lines": [{"start": 1500, "end": 4500, "text": "本机保存的合成歌词"}],
        }
        worker = f"""
            self.addEventListener("fetch", (event) => {{
                const url = new URL(event.request.url);
                if (!url.pathname.startsWith("/.melo-lyrics/")) return;
                event.stopImmediatePropagation();
                event.respondWith((async () => {{
                    const binding = await bindingFor(event.clientId, "offline");
                    if (!binding || url.pathname !== "/.melo-lyrics/{self.checksum}") {{
                        return new Response(null, {{ status: 404 }});
                    }}
                    return Response.json({json.dumps(payload)});
                }})());
            }});
        """ + worker

        def fixture_route(handler):
            path = urlsplit(handler.path).path
            if path == "/sw.js":
                return handler._send(200, worker.encode(), "text/javascript; charset=utf-8", {})
            if path != "/api/cache-index":
                return route(handler)
            handler.host = handler.headers["Host"].lower()
            if not handler.server.sessions.authorized(handler._token(), handler.host):
                return handler._json({}, 401)
            with closing(db.connect(self.home)) as conn:
                item = next(item for item in handler._home(conn, None)["items"] if item["nav_id"] == "a")
            handler._json({
                "scope": "fixture-lyrics", "items": [item | {"sha256": self.checksum, "size": self.audio_size}],
            })

        self.enterContext(patch.object(relay.RelayHandler, "_route", fixture_route))
        page = self.page(self.chromium, "Pixel 7", tracks=2)
        page.click("#device-trigger")
        page.click("#offline-trigger")
        page.check("#offline-enabled")
        page.click("#offline-close")
        page.get_by_role("button", name="播放 云幕", exact=True).click()
        self.playing(page)
        page.click("#device-trigger")
        page.click("#offline-trigger")
        page.click("#offline-song")
        expect(page.locator("#offline-summary")).to_contain_text("1 首已保留")
        page.click("#offline-close")
        context = page.context
        context.set_offline(True)
        page.close()
        cold = context.new_page()
        cold.on("pageerror", lambda error: self.errors.append(str(error)))
        requests = []
        cold.on("request", lambda request: requests.append(urlsplit(request.url).path))
        cold.goto(self.url)
        expect(cold.locator("#offline-library")).to_be_visible()
        cold.get_by_role("button", name="播放 云幕", exact=True).click()
        self.playing(cold)
        self.seek(cold, 1650)
        expect(cold.locator("#lyrics-preview-text")).to_have_text("本机保存的合成歌词")
        cold.click("#lyrics-open-line")
        expect(cold.locator('.lyric-line[aria-current="true"]')).to_have_text("本机保存的合成歌词")
        self.assertIn("/.melo-lyrics/" + self.checksum, requests)
        self.assertNotIn("/api/lyrics", requests)
        self.assertFalse(self.errors)
