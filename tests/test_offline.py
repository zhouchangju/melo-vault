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


def tone(level, seconds=60):
    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setparams((1, 1, 24000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes([level]) * round(24000 * seconds))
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

    def drop_audio(self, prefix_size, *drops, reject_range=False):
        stream = self.upstream.stream
        remaining = iter(drops)

        def interrupted(nav_id, range_header=None):
            response = stream(nav_id, range_header)
            if nav_id != "one":
                return response
            if range_header and not range_header.endswith("-"):
                if reject_range:
                    response.status = 416
                    response.headers["Content-Range"] = f"bytes */{len(self.upstream.originals[nav_id])}"
                return response
            drop = next(remaining, None)
            if drop is None:
                return response
            response.truncate(prefix_size)
            read = response.read

            def read_then_drop(size):
                data = read(size)
                if not data:
                    drop.wait(8)
                return data

            response.read = read_then_drop
            return response

        self.enterContext(patch.object(self.upstream, "stream", interrupted))
        for drop in drops:
            self.addCleanup(drop.set)

    def test_worker_resumes_truncated_stream_and_caches_verified_original(self):
        from playwright.sync_api import expect

        raw = self.upstream.originals["one"] = tone(128, seconds=12)
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": "one", "title": "单曲 A", "artist": "歌手", "duration": 12},
                {"id": "two", "title": "单曲 B", "missing": True},
                {"id": "bad", "title": "校验失败", "missing": True},
            ])
        drop = Event()
        self.drop_audio(240_044, drop)
        page = self.page(self.chromium, tracks=1)
        self.open_sheet(page)
        page.check("#offline-enabled")
        page.click("#offline-close")
        wait_for(page, "Boolean(navigator.serviceWorker.controller)")
        self.start_track(page, "单曲 A")
        page.locator("#audio").evaluate("audio => { audio.playbackRate = 3; }")
        drop.set()

        wait_for(page, "document.querySelector('#audio').ended")
        expect(page.locator("#player-status")).to_be_hidden()
        expect(page.locator("#now-title")).to_have_text("单曲 A")
        self.open_sheet(page)
        expect(page.locator("#offline-download-list li")).to_have_count(1)
        ranges = [header for nav_id, header in self.upstream.streams if nav_id == "one"]
        self.assertEqual(len(ranges), 2, ranges)
        self.assertIn(ranges[0], (None, "bytes=0-"))
        self.assertRegex(ranges[1], rf"^bytes=[1-9][0-9]*-{len(raw) - 1}$")
        digest = page.evaluate("""async () => {
          const response = await fetch(document.querySelector('#audio').src);
          const bytes = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
          return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, '0')).join('');
        }""")
        self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        self.assertEqual([header for nav_id, header in self.upstream.streams if nav_id == "one"], ranges)
        self.assertFalse(self.errors)

    def test_player_retries_network_error_once_and_keeps_progress(self):
        from playwright.sync_api import expect

        first_drop, second_drop = Event(), Event()
        self.drop_audio(240_044, first_drop, second_drop, reject_range=True)
        page = self.page(self.chromium)
        wait_for(page, "Boolean(navigator.serviceWorker.controller)")
        page.evaluate("""() => {
          window.audioLoads = 0;
          window.audioErrors = [];
          window.audioSeeks = [];
          const audio = document.querySelector('#audio');
          audio.addEventListener('loadedmetadata', () => audioLoads++);
          audio.addEventListener('seeked', () => audioSeeks.push(audio.currentTime));
          window.addEventListener('error', ({target}) => {
            if (target !== audio) return;
            audioErrors.push({code: audio.error.code, position: audio.currentTime});
            Object.defineProperties(audio, {
              readyState: {configurable: true, value: 0},
              currentTime: {configurable: true, value: 0},
            });
            audio.addEventListener('error', () => {
              delete audio.readyState;
              delete audio.currentTime;
            }, {once: true});
          }, true);
        }""")
        self.start_track(page, "单曲 A")
        wait_for(page, "document.querySelector('#audio').currentTime >= 1.25")
        first_drop.set()
        wait_for(page, """() => {
          const audio = document.querySelector('#audio');
          return audioLoads === 2 && !audio.paused && !audio.muted && audio.currentTime >= 1.25;
        }""")
        seek, failed_at = page.evaluate("[audioSeeks[0], audioErrors[0].position]")
        self.assertGreaterEqual(seek, max(1.0, failed_at - 0.75))
        expect(page.locator("#player-status")).to_be_hidden()
        wait_for(page, "document.querySelector('#audio').currentTime >= audioSeeks[0] + 1")
        second_drop.set()

        expect(page.locator("#player-status")).to_have_text("这首歌暂时播不出来。可以点播放重试，或切到下一首。")
        expect(page.locator("#now-title")).to_have_text("单曲 A")
        wait_for(page, """Number(document.querySelector('#seek').value) >=
                          Math.max(1750, (audioErrors[1].position - 0.75) * 1000)""")
        wait_for(page, """async () => {
          const state = await (await fetch('/api/state')).json();
          return !state.playing && state.position_ms >= Math.max(1750, (audioErrors[1].position - 0.75) * 1000);
        }""")
        self.assertEqual(page.evaluate("audioErrors.map(error => error.code)"), [2, 2])
        self.assertEqual(page.evaluate("audioLoads"), 2)
        self.assertEqual(sum(nav_id == "one" and (not header or header.endswith("-"))
                             for nav_id, header in self.upstream.streams), 2)
        self.assertFalse(self.errors)

    def early_end(self, page, duration="0", position="0"):
        page.locator("#audio").evaluate(f"""a => {{
          a.pause();
          for (const [key, value] of Object.entries({{ended: true, duration: {duration}, currentTime: {position}}})) {{
            Object.defineProperty(a, key, {{configurable: true, value}});
            a.addEventListener('loadstart', () => delete a[key], {{once: true}});
          }}
          a.dispatchEvent(new Event('ended'));
          a.dispatchEvent(new Event('ended'));
        }}""")

    def test_telemetry_retries_transient_batches_and_drops_only_permanent_rejections(self):
        page = self.page(self.chromium, "Desktop Chrome", service_workers="block")
        status = 429
        batches = []
        accepted = {}

        def respond(route):
            events = route.request.post_data_json["events"]
            batches.append([event["track_key"] for event in events])
            if status:
                route.fulfill(status=status, json={"error": "Retry later"})
            elif len(events) > 2:
                route.fulfill(status=413, json={"error": "Split this batch"})
            elif any(event["track_key"] == "qq:poison" for event in events):
                route.fulfill(status=400, json={"error": "Invalid session"})
            elif any(event["track_key"] == "qq:poison-422" for event in events):
                route.fulfill(status=422, json={"error": "Invalid session"})
            else:
                accepted.update((event["track_key"], event) for event in events)
                route.fulfill(json={"recorded": len(events), "duplicate": 0, "skipped": 0})

        page.route("**/api/telemetry", respond)
        page.evaluate("""async () => {
          const telemetry = window.meloTelemetry;
          const options = { signedIn: false, scope: "regression", requestFn: request };
          await telemetry.flush(options);
          const start = (key) => telemetry.start({ trackKey: "qq:" + key, scope: options.scope });
          start("abandoned");
          await telemetry.finish("select_other");
          start("quick");
          telemetry.setPlaying(true);
          await telemetry.finish("select_other");
          for (const key of ["poison", "poison-422", "good"]) {
            start(key);
            await telemetry.finish("completed");
          }
        }""")
        flush = """() => window.meloTelemetry.flush({
          signedIn: true, scope: "regression", requestFn: request,
        })"""
        self.assertEqual(page.evaluate(flush), 0)
        self.assertEqual(len(batches), 1)
        self.assertCountEqual(batches[0], ["qq:quick", "qq:poison", "qq:poison-422", "qq:good"])
        status = None
        self.assertEqual(page.evaluate(flush), 2)
        self.assertEqual(set(accepted), {"qq:quick", "qq:good"})
        self.assertEqual(accepted["qq:quick"]["end_reason"], "select_other")
        self.assertLess(accepted["qq:quick"]["listened_ms"], 1000)
        self.assertIn(["qq:poison"], batches)
        self.assertIn(["qq:poison-422"], batches)
        calls = len(batches)
        self.assertEqual(page.evaluate(flush), 0)
        self.assertEqual(len(batches), calls)

    def test_end_before_first_sound_and_blocked_autoplay_reuse_one_blob_without_worker(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13", service_workers="block")
        page.evaluate("""() => {
          const a = document.querySelector('#audio');
          const play = a.play.bind(a);
          window.calls = [];
          window.tapping = false;
          document.querySelector('#play').addEventListener('click', () => {
            window.tapping = true;
          }, true);
          document.addEventListener('click', () => window.tapping = false);
          a.play = () => {
            if (!a.hasAttribute('src')) return play();
            calls.push([a.src, a.muted, tapping]);
            if (!a.src.startsWith('blob:')) {
              a.addEventListener('loadedmetadata', () => {
                Object.defineProperty(a, 'ended', {configurable: true, value: true});
                a.addEventListener('loadstart', () => delete a.ended, {once: true});
                a.dispatchEvent(new Event('ended'));
              }, {once: true});
              return new Promise(() => {});
            }
            if (calls.length < 4) return Promise.reject(new DOMException('', 'NotAllowedError'));
            return play();
          };
        }""")
        requests = []
        page.on("request", lambda req: requests.append(urlsplit(req.url).path)
                if req.resource_type == "fetch" else None)
        page.get_by_role("button", name="播放 单曲 A", exact=True).click()
        for _ in range(2):
            expect(page.locator("#player-status")).to_contain_text("点播放")
            page.click("#play")
        self.playing(page)
        calls = page.evaluate("calls")
        self.assertEqual(len(calls), 4)
        self.assertTrue(calls[1][0].startswith("blob:"))
        self.assertEqual([row[0] for row in calls[1:]], [calls[1][0]] * 3)
        self.assertFalse(any(row[1] for row in calls))
        self.assertEqual([row[2] for row in calls[1:]], [False, True, True])
        for path in ("/api/cache-index", "/api/audio", "/api/lyrics"):
            self.assertEqual(requests.count(path), 1, requests)
        expect(page.locator("#now-title")).to_have_text("单曲 A")
        expect(page.locator("#player-status")).to_be_hidden()
        self.assertFalse(self.errors)

    def test_cancel_while_download_is_making_progress(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13", service_workers="block")
        self.start_track(page, "单曲 A")
        page.evaluate("""() => {
          const normal = window.fetch;
          window.fetch = async (url, options) => {
            const response = await normal(url, options);
            if (!url.startsWith('/api/audio?')) return response;
            const bytes = new Uint8Array(await response.arrayBuffer());
            window.signal = options.signal;
            return new Response(new ReadableStream({
              start(controller) {
                const half = bytes.length / 2;
                controller.enqueue(bytes.slice(0, half));
                window.releaseAudio = () => {
                  controller.enqueue(bytes.slice(half));
                  controller.close();
                };
              }
            }), {headers: response.headers});
          };
        }""")
        self.early_end(page)
        expect(page.locator("#player-status")).to_contain_text("50%")
        expect(page.locator("#play")).to_have_attribute("aria-label", "取消准备")
        page.click("#play")
        self.assertTrue(page.evaluate("window.signal.aborted"))
        page.evaluate("window.releaseAudio()")
        expect(page.locator("#player-status")).to_contain_text("已取消")
        self.assertTrue(page.locator("#audio").evaluate("a => a.paused && !a.hasAttribute('src')"))
        self.assertFalse(self.errors)

    def test_hiding_page_or_logging_out_cancels_pending_blob_start(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13")
        page.evaluate("""() => {
          const a = document.querySelector('#audio');
          const play = a.play.bind(a);
          a.play = () => {
            if (!a.src.startsWith('blob:')) return play();
            return new Promise(resolve => window.releaseStart = resolve);
          };
        }""")
        self.start_track(page, "单曲 A")
        for hide in (True, False):
            self.early_end(page)
            wait_for(page, "!!window.releaseStart")
            if hide:
                page.evaluate("window.dispatchEvent(new Event('pagehide'))")
                page.evaluate("window.dispatchEvent(new Event('pageshow'))")
            else:
                page.click("#device-trigger")
                page.click("#logout")
                expect(page.locator("#login-form")).to_be_visible()
            page.evaluate("() => { window.releaseStart(); delete window.releaseStart; }")
            self.assertTrue(page.locator("#audio").evaluate("a => a.paused && !a.hasAttribute('src')"))
            if hide:
                page.click("#play")
                self.playing(page)
        self.assertFalse(self.errors)

    def test_handoff_discards_late_decoded_audio(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13", service_workers="block")
        self.start_track(page, "单曲 A")
        page.evaluate("""() => {
          window.iphonePlaybackBlob = async (bytes, mime, duration, signal) => {
            window.verified = [bytes.length, mime, duration];
            window.decodeSignal = signal;
            await new Promise(resolve => window.releaseDecode = resolve);
            return new Blob([bytes], {type: mime});
          };
        }""")
        self.early_end(page)
        wait_for(page, "!!window.releaseDecode")
        self.assertEqual(page.evaluate("verified"), [len(self.upstream.originals["one"]), "audio/wav", 60])
        other = self.page(self.browser)
        other.click("#claim")
        self.playing(other)
        expect(page.locator("#claim")).to_be_visible()
        self.assertTrue(page.evaluate("window.decodeSignal.aborted"))
        page.evaluate("window.releaseDecode()")
        self.assertTrue(page.locator("#audio").evaluate("a => a.paused && !a.hasAttribute('src')"))
        self.assertFalse(self.errors)

    def test_expired_session_during_original_fetch_returns_to_login(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13")
        self.start_track(page, "单曲 A")
        page.evaluate("""() => {
          const normal = window.fetch;
          window.fetch = (url, options) => url.startsWith('/api/audio?')
            ? Promise.resolve(new Response(null, {status: 401})) : normal(url, options);
        }""")
        self.early_end(page)
        expect(page.locator("#login-form")).to_be_visible()
        expect(page.locator("#login-status")).to_contain_text("重新登录")
        self.assertTrue(page.locator("#audio").evaluate("a => a.paused && !a.hasAttribute('src')"))
        self.assertFalse(self.errors)

    def test_false_end_retries_only_the_verified_original_once(self):
        from playwright.sync_api import expect

        page = self.page(self.browser, "iPhone 13")
        self.upstream.release_second.set()
        updates = []
        page.on("request", lambda req: updates.append(req.post_data_json)
                if req.url.endswith("/api/transport") else None)
        page.click("#play-all")
        self.playing(page)
        title = page.inner_text("#now-title")
        self.assertFalse(page.locator("#audio").evaluate("a => a.src.startsWith('blob:')"))
        self.early_end(page)
        self.playing(page)
        expect(page.locator("#now-title")).to_have_text(title)
        expect(page.locator("#player-status")).to_be_hidden()
        self.assertTrue(page.locator("#audio").evaluate("a => a.src.startsWith('blob:')"))
        page.click("#play")
        page.click("#play")
        self.playing(page)
        self.early_end(page, "0.078", "0.078")
        expect(page.locator("#player-status")).to_contain_text("下一首")
        expect(page.locator("#now-title")).to_have_text(title)
        self.assertFalse(any(update.get("ended") or update.get("index") for update in updates))
        self.assertFalse(page.locator("#audio").evaluate("a => a.hasAttribute('src')"))
        page.click("#next")
        self.playing(page)
        expect(page.locator("#now-title")).not_to_have_text(title)
        self.assertFalse(self.errors)

    def test_recovery_keeps_progress_and_rejects_an_unknown_short_prefix(self):
        from playwright.sync_api import expect

        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": "two", "title": "无时长", "duration": None},
            ])
        self.upstream.release_second.set()
        page = self.page(self.browser, "iPhone 13")
        self.start_track(page, "单曲 A")
        self.early_end(page, "30", "30")
        self.playing(page)
        wait_for(page, "document.querySelector('#audio').currentTime > 30.1 && !document.querySelector('#audio').paused")
        self.start_track(page, "无时长")
        self.early_end(page, "0.078", "0.078")
        self.playing(page)
        self.assertTrue(page.locator("#audio").evaluate("a => a.src.startsWith('blob:')"))
        expect(page.locator("#now-title")).to_have_text("无时长")
        page.click("#repeat")
        page.click("#repeat")
        self.early_end(page, "0.078", "0.078")
        expect(page.locator("#player-status")).to_contain_text("仍提前结束")
        self.assertTrue(page.locator("#audio").evaluate("a => a.paused && !a.hasAttribute('src')"))
        self.assertFalse(self.errors)

    def test_media_session_tap_can_play_the_ready_original_while_hidden(self):
        from playwright.sync_api import expect

        page = self.page(self.browser)
        page.add_init_script("""(() => {
          const session = navigator.mediaSession;
          session.setActionHandler = (action, handler) => {
            if (action === 'play') window.remotePlayButton = handler;
          };
        })()""")
        page.reload()
        expect(page.locator("#play-all")).to_be_visible()
        self.start_track(page, "单曲 A")
        page.locator("#audio").evaluate("""a => {
          const play = a.play.bind(a);
          a.play = () => {
            a.play = play;
            return Promise.reject(new DOMException('', 'NotAllowedError'));
          };
        }""")
        self.early_end(page)
        expect(page.locator("#player-status")).to_contain_text("点播放")
        page.evaluate("""() => {
          Object.defineProperty(document, "hidden", {configurable: true, value: true});
          document.dispatchEvent(new Event("visibilitychange"));
          window.remotePlayButton();
        }""")
        self.playing(page)
        self.assertTrue(page.locator("#audio").evaluate("a => a.src.startsWith('blob:')"))
        self.assertFalse(self.errors)

    def test_resuming_beyond_a_truncated_stream_retries_at_shared_position(self):
        page = self.page(self.browser, "iPhone 13")
        self.start_track(page, "单曲 A")
        page.click("#play")
        page.locator("#seek").evaluate("""seek => {
          seek.value = 30000;
          seek.dispatchEvent(new Event('change'));
        }""")
        wait_for(page, """async () => (await (await fetch('/api/state')).json()).position_ms === 30000""")
        normal = self.upstream.stream

        def truncated(nav_id, range_header=None):
            if range_header:
                with patch.dict(self.upstream.originals, {"one": tone(128, 0.078)}):
                    return normal(nav_id, range_header)
            return normal(nav_id)

        with patch.object(self.upstream, "stream", truncated):
            other = self.page(self.browser, "iPhone 13")
            other.click("#claim")
            self.playing(other)
            self.assertTrue(other.locator("#audio").evaluate("a => a.src.startsWith('blob:')"))
            wait_for(other, "document.querySelector('#audio').currentTime > 30.1 && !document.querySelector('#audio').paused")
        self.assertFalse(self.errors)

    def test_short_and_unknown_length_songs_finish_once_but_manual_seek_does_not(self):
        from playwright.sync_api import expect

        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": "two", "title": "短曲", "duration": 0.5},
                {"id": "one", "title": "无时长", "duration": None},
                {"id": "bad", "title": "长曲", "duration": 60},
            ])
        self.upstream.release_second.set()
        self.upstream.originals.update(two=tone(129, 0.5), one=tone(128, 0.5))
        page = self.page(self.browser)
        updates = []
        page.on("request", lambda req: updates.append(req.post_data_json)
                if req.url.endswith("/api/transport") else None)
        page.click("#play-all")
        expect(page.locator("#now-title")).to_have_text("长曲")
        self.playing(page)
        page.locator("#audio").evaluate("a => a.dispatchEvent(new Event('ended'))")
        page.locator("#seek").evaluate("""seek => {
          seek.value = seek.max;
          seek.dispatchEvent(new Event('change'));
        }""")
        wait_for(page, "document.querySelector('#audio').ended")
        expect(page.locator('#play[aria-label="播放"]')).to_be_enabled()
        self.assertEqual([u["index"] for u in updates if u.get("ended")], [0, 1])
        expect(page.locator("#player-status")).to_be_hidden()
        self.assertFalse(self.errors)

    def test_changing_song_cancels_recovery_after_shuffle(self):
        from playwright.sync_api import expect

        page = self.page(self.browser)
        page.click("#play-all")
        self.playing(page)
        title = page.inner_text("#now-title")
        page.evaluate("""() => {
          const normal = window.fetch;
          window.fetch = async (url, options) => {
            if (url === '/api/transport' && JSON.parse(options.body).action === 'reorder') {
              await new Promise(resolve => window.releaseShuffle = resolve);
            }
            if (url === '/api/cache-index') {
              window.recoverySignal = options.signal;
              return new Promise((_, reject) =>
                options.signal.addEventListener('abort', () => reject(options.signal.reason)));
            }
            return normal(url, options);
          };
        }""")

        page.click("#shuffle")
        wait_for(page, "!!window.releaseShuffle")
        self.early_end(page, "0.078", "0.078")
        page.evaluate("window.releaseShuffle()")
        expect(page.locator("#player-status")).to_contain_text("正在校验")
        expect(page.locator("#play")).to_be_enabled()
        expect(page.locator("#now-title")).to_have_text(title)
        page.click("#next")
        self.playing(page)
        self.assertTrue(page.evaluate("window.recoverySignal.aborted"))
        expect(page.locator("#now-title")).not_to_have_text(title)
        expect(page.locator("#player-status")).to_be_hidden()
        self.assertFalse(self.errors)

    def test_bad_original_after_false_end_cannot_repeat_or_advance(self):
        from playwright.sync_api import expect

        page = self.page(self.browser)
        self.start_track(page, "校验失败")
        page.click("#repeat")
        page.click("#repeat")
        self.early_end(page, "Infinity", "NaN")
        expect(page.locator("#player-status")).to_contain_text("下一首")
        expect(page.locator("#now-title")).to_have_text("校验失败")
        self.assertTrue(page.locator("#audio").evaluate("a => a.paused && !a.hasAttribute('src')"))
        self.assertFalse(self.errors)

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
        page.locator("#audio").evaluate("""a => a.addEventListener('playing', event =>
          event.stopImmediatePropagation(), {capture: true, once: true})""")
        page.locator("#offline-playlist button").first.click()
        self.playing(page)
        before = len(self.writes)
        self.early_end(page, "60", "0.1")
        self.playing(page)
        expect(page.locator("#offline-playlist li").first).to_have_attribute("aria-current", "true")
        self.assertTrue(page.locator("#audio").evaluate("a => a.src.startsWith('blob:')"))
        page.locator("#audio").evaluate("a => { a.currentTime = a.duration - 0.15; }")
        expect(page.locator("#offline-playlist li").nth(1)).to_have_attribute("aria-current", "true")
        self.playing(page)
        self.assertEqual(len(self.writes), before)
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
