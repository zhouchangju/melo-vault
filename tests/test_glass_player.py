import io
import json
import os
import tempfile
import unittest
import wave
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import patch

from melo_vault import catalog, collections, db, mixes, navidrome
from tests.test_browser_playback import BrowserFixture, wait_for
from tests.test_catalog import snapshot, song
from tests.test_relay import Upstream


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright and Chromium")
class GlassPlayerTest(BrowserFixture):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        client = Upstream()
        self.client = client
        data = io.BytesIO()
        with wave.open(data, "wb") as stream:
            stream.setparams((1, 1, 8000, 0, "NONE", "not compressed"))
            stream.writeframes(b"\x80" * (8000 * 90))
        client.audio, client.content_type = data.getvalue(), "audio/wav"
        (self.home / "navidrome.json").touch(mode=0o600)
        self.enterContext(patch.object(navidrome.Client, "from_home", return_value=client))
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, client.server_key, [
                {"id": "0", "title": "夜空中最亮的星", "artist": "逃跑计划", "duration": 90},
                {"id": "1", "title": "Ocean waves 海上 👩🏽‍🚀 " + "潮汐" * 30,
                 "artist": "MIX 与 海岸", "album": "水面", "duration": 90},
            ] + [
                {"id": str(index), "title": "午后" + str(index) + "很长的歌名" * 8,
                 "artist": "漫长而温柔的夏夜" * 7, "album": "合辑", "duration": 90}
                for index in range(2, 100)
            ])
            mixes.save(conn, "通勤", {"limit": 3})
        self.start_browser()

    @contextmanager
    def hold_audio(self):
        started, release = Event(), Event()
        stream = self.client.stream

        def delayed(*args, **kwargs):
            started.set()
            release.wait(10)
            return stream(*args, **kwargs)

        with patch.object(self.client, "stream", delayed):
            try:
                yield started
            finally:
                release.set()

    def test_large_collection_plays_all_and_loads_a_shuffled_window_for_a_late_track(self):
        from playwright.sync_api import expect

        server_key = self.client.server_key
        with closing(db.connect(self.home)) as conn, db.transaction(conn):
            catalog.sync_tracks(conn, server_key, [
                {"id": str(index), "title": f"Collection track {index:03}", "duration": 90}
                for index in range(100, 505)
            ])
            folder = collections.create(conn, "Large collection", server_key=server_key)
            tracks = sorted(catalog.tracks(conn, server_key=server_key), key=lambda track: int(track["nav_id"]))
            conn.executemany("INSERT INTO user_collection_item VALUES (?, ?, ?, '')", (
                (folder["collection_id"], track["key"], f"2026-12-08T12:{index // 60:02}:{index % 60:02}Z")
                for index, track in enumerate(tracks)
            ))

        page = self.page(self.chromium, "Desktop Chrome", tracks=100, service_workers="block")
        page.click("#mine")
        page.locator('#mine-tabs [data-view="collections"]').click()
        page.get_by_role("button", name="Large collection 505 首").click()
        expect(page.locator("#mine-tracks .result")).to_have_count(505)

        def load(play):
            with page.expect_response(lambda response: response.url.endswith("/api/transport")
                                      and response.request.post_data_json.get("action") == "load") as response:
                play()
            self.assertEqual(response.value.status, 200, response.value.text())
            payload = response.value.request.post_data_json
            self.assertEqual(len(payload["keys"]), 500)
            return payload

        first = load(lambda: page.click("#play-all"))
        self.assertEqual(first["keys"][first["index"]], tracks[0]["key"])
        self.playing(page)
        page.click("#shuffle")
        expect(page.locator("#shuffle")).to_have_attribute("aria-pressed", "true")
        last = load(page.get_by_role("button", name="播放 Collection track 504").click)
        self.assertEqual(last["keys"][last["index"]], tracks[-1]["key"])
        self.assertEqual(last["source_order"], [track["key"] for track in tracks[-500:]])
        expect(page.locator("#disc-title")).to_have_text("Collection track 504")

    def test_record_follows_local_audio_and_engraves_the_displayed_track(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, "Desktop Chrome", tracks=100)
        page.emulate_media(reduced_motion="no-preference")
        rotor = page.locator(".disc-rotor")
        engraving = page.locator("#disc-title")
        art = page.locator("#disc-art")
        star = page.locator("#results .song").filter(has_text="夜空中最亮的星")
        wave = page.locator("#results .song").filter(has_text="Ocean waves")
        transform = "node => getComputedStyle(node).transform"
        settled_transform = """node => new Promise(resolve => {
          requestAnimationFrame(() => requestAnimationFrame(() => resolve(getComputedStyle(node).transform)));
        })"""
        rotation_time = "node => node.getAnimations()[0].currentTime"
        background = "node => getComputedStyle(node).backgroundImage"

        expect(rotor).to_have_css("animation-play-state", "paused")
        star.click()
        self.playing(page)
        expect(engraving).to_have_text("夜空中最亮的星")
        expect(page.locator("#disc-artist")).to_have_text("逃跑计划")
        expect(rotor).to_have_css("animation-play-state", "running")
        expect(rotor).to_have_css("animation-duration", "18s")
        stationary = ".disc-engraving, .hole, .holo"
        fixed_positions = page.locator(stationary).evaluate_all(
            "nodes => nodes.map(node => node.getBoundingClientRect().toJSON())"
        )
        start = rotor.evaluate(transform)
        wait_for(page, f"getComputedStyle(document.querySelector('.disc-rotor')).transform !== {json.dumps(start)}")
        self.assertEqual(fixed_positions, page.locator(stationary).evaluate_all(
            "nodes => nodes.map(node => node.getBoundingClientRect().toJSON())"
        ))
        self.assertEqual(art.evaluate(background), star.locator(".art").evaluate(background))

        page.click("#play")
        expect(rotor).to_have_css("animation-play-state", "paused")
        paused_at = rotor.evaluate(settled_transform)
        paused_time = rotor.evaluate(rotation_time)
        page.click("#queue-panel")
        self.assertEqual(rotor.evaluate(transform), paused_at)
        expect(engraving).to_have_text("夜空中最亮的星")
        page.click("#play")
        self.playing(page)
        expect(rotor).to_have_css("animation-play-state", "running")
        wait_for(page, f"getComputedStyle(document.querySelector('.disc-rotor')).transform !== {json.dumps(paused_at)}")
        self.assertGreater(rotor.evaluate(rotation_time), paused_time)

        page.click("#catalog")
        first_art = art.evaluate(background)
        with self.hold_audio() as started:
            wave.click()
            self.assertTrue(started.wait(5))
            expect(rotor).to_have_css("animation-play-state", "paused")
        self.playing(page)
        self.assertTrue(engraving.text_content().startswith("Ocean waves 海上 👩🏽‍🚀"))
        self.assertTrue(engraving.text_content().endswith("…"))
        expect(page.locator("#disc-artist")).to_have_text("MIX 与 海岸")
        self.assertEqual(art.evaluate(background), wave.locator(".art").evaluate(background))
        self.assertNotEqual(art.evaluate(background), first_art)

        page.emulate_media(reduced_motion="reduce")
        expect(rotor).to_have_css("animation-play-state", "paused")
        reduced_at = rotor.evaluate(settled_transform)
        self.assertFalse(page.locator("#audio").evaluate("audio => audio.paused"))
        self.assertEqual(rotor.evaluate(transform), reduced_at)
        page.emulate_media(reduced_motion="no-preference")
        expect(rotor).to_have_css("animation-play-state", "running")
        page.set_viewport_size({"width": 390, "height": 844})
        expect(engraving).to_have_css("visibility", "hidden")
        page.click("#device-trigger")
        page.click("#logout")
        expect(page.locator("#password")).to_be_visible()
        expect(engraving).to_have_text("")
        expect(art.locator("use")).to_have_attribute("href", "#cover-neutral")
        expect(rotor).to_have_css("animation-name", "none")
        self.assertFalse(self.errors)

    def test_hiding_in_the_blue_uses_one_illustration_in_both_themes(self):
        from playwright.sync_api import expect

        with closing(db.connect(self.home)) as conn:
            conn.execute("UPDATE nav_track SET title = ? WHERE nav_id = ?", ("Hiding In The Blue", "2"))
        page = self.page(self.chromium, "Desktop Chrome", tracks=100)
        disc_art = page.locator("#disc-art")
        row = page.locator("#results .song").filter(has_text="Hiding In The Blue")
        row.click()
        self.playing(page)
        expect(disc_art.locator("use")).to_have_attribute("href", "#cover-blue")
        expect(row.locator(".art use")).to_have_attribute("href", "#cover-blue")
        expect(page.locator("#disc-title")).to_have_text("Hiding In The Blue")
        for scheme, paper in (("light", "rgb(250, 237, 209)"), ("dark", "rgb(151, 62, 46)")):
            with self.subTest(scheme=scheme):
                page.emulate_media(color_scheme=scheme)
                self.assertIn(paper, page.locator(".hub").evaluate("node => getComputedStyle(node).backgroundImage"))
                expect(disc_art).to_have_css("filter", "none")
        self.assertFalse(self.errors)

    def test_local_mac_reduces_motion_except_for_the_playing_disc(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, "Desktop Safari", tracks=100)
        page.emulate_media(reduced_motion="reduce")
        rotor = page.locator(".disc-rotor")
        transform = """node => new Promise(resolve => {
          requestAnimationFrame(() => requestAnimationFrame(() => resolve(getComputedStyle(node).transform)));
        })"""
        expect(rotor).to_have_css("animation-play-state", "paused")
        with self.hold_audio() as started:
            page.click("#play-all")
            self.assertTrue(started.wait(5))
            expect(rotor).to_have_css("animation-play-state", "paused")
        self.playing(page)
        expect(rotor).to_have_css("animation-play-state", "running")
        self.assertNotEqual(rotor.evaluate(transform), rotor.evaluate(transform))
        self.assertTrue(rotor.evaluate("""node => document.getAnimations().every(animation =>
            animation.playState !== 'running' || animation.effect.target === node)"""))

        page.click("#play")
        expect(rotor).to_have_css("animation-play-state", "paused")
        paused_at = rotor.evaluate(transform)
        self.assertEqual(rotor.evaluate(transform), paused_at)
        page.click("#play")
        self.playing(page)
        expect(rotor).to_have_css("animation-play-state", "running")
        self.assertNotEqual(rotor.evaluate(transform), paused_at)

        tablet = self.page(self.chromium, "iPad Pro 11", tracks=100)
        tablet.emulate_media(reduced_motion="reduce")
        tablet.click("#claim")
        self.playing(tablet)
        expect(tablet.locator(".disc-rotor")).to_have_css("animation-play-state", "paused")
        expect(rotor).to_have_css("animation-play-state", "paused")
        self.assertFalse(self.errors)

    def test_responsive_library_respects_reduced_motion_and_stays_playable(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        page.emulate_media(reduced_motion="reduce", color_scheme="dark")
        expect(page.locator("#cover")).to_have_css("transform", "none")
        for width, height in ((320, 648), (390, 844), (844, 390), (768, 1024), (1440, 900)):
            with self.subTest(width=width, height=height):
                page.set_viewport_size({"width": width, "height": height})
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                expect(page.locator("#request")).to_be_visible()
                if height >= 648:
                    expect(page.locator("#results [data-play-key]").first).to_be_in_viewport()
        self.assertEqual(page.evaluate("""document.getAnimations().filter(animation =>
            animation.playState === 'running' && animation.effect.getTiming().iterations === Infinity
        ).length"""), 0)
        page.set_viewport_size({"width": 390, "height": 844})
        page.click("#play-all")
        self.playing(page)
        page.click("#queue-panel")
        expect(page.locator("#queue-list li")).to_have_count(100)
        page.click("#saved")
        page.get_by_role("button", name="通勤", exact=True).click()
        expect(page.locator("#results .result")).to_have_count(3)
        self.assertEqual(len(page.request.get(self.url + "api/state").json()["items"]), 100)
        self.assertFalse(page.locator("#audio").evaluate("audio => audio.paused"))
        self.assertFalse(self.errors)

    def test_new_queue_loaded_in_shuffle_mode_restores_after_handoff(self):
        page = self.page(self.chromium, tracks=100)
        page.evaluate("""() => {
            const random = crypto.getRandomValues.bind(crypto);
            crypto.getRandomValues = array => array instanceof Uint32Array ? array.fill(0) : random(array);
        }""")
        page.click("#play-all")
        self.playing(page)
        page.click("#shuffle")
        page.locator('#shuffle[aria-pressed="true"]').wait_for()
        page.fill("#request", "来五首")
        page.click("#generate")
        wait_for(page, "document.querySelectorAll('#results li.result').length === 5")
        keys = page.locator("#results [data-play-key]").evaluate_all("rows => rows.map(row => row.dataset.playKey)")
        page.click("#play-all")
        wait_for(page, "async () => (await (await fetch('/api/state')).json()).items.length === 5")
        self.playing(page)
        phone = self.page(self.chromium, "Pixel 7", tracks=100)
        phone.click("#claim")
        self.playing(phone)
        before = phone.request.get(self.url + "api/state").json()
        self.assertEqual([item["key"] for item in before["items"]], keys[1:] + keys[:1])
        phone.click("#shuffle")
        phone.locator('#shuffle[aria-pressed="false"]').wait_for()
        after = phone.request.get(self.url + "api/state").json()
        self.assertEqual([item["key"] for item in after["items"]], [keys[1], keys[0], *keys[2:]])
        self.assertEqual(before["epoch"], after["epoch"])
        self.assertFalse(phone.locator("#audio").evaluate("audio => audio.paused"))
        self.assertFalse(self.errors)

    def test_favorite_reverses_without_clearing_another_preference(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        page.click("#play-all")
        self.playing(page)
        favorite = page.locator("#heart")
        expect(favorite).to_be_enabled()
        favorite.click()
        expect(favorite).to_have_attribute("aria-pressed", "true")
        item = page.request.get(self.url + "api/state").json()["items"][0]
        with closing(db.connect(self.home)) as conn:
            mixes.feedback(conn, item["key"], "avoid", scene="睡前")
        page.reload()
        page.locator("#claim").click()
        self.playing(page)
        expect(favorite).to_have_attribute("aria-pressed", "true")
        favorite.click()
        expect(favorite).to_have_attribute("aria-pressed", "false")
        with closing(db.connect(self.home)) as conn:
            spec = {"keys": [item["key"]]}
            self.assertEqual(mixes.generate(conn, spec | {"liked_only": True})["items"], [])
            self.assertEqual(mixes.generate(conn, spec | {"scene": "睡前"})["items"], [])
            self.assertEqual(len(mixes.generate(conn, spec)["items"]), 1)
        self.assertFalse(self.errors)

    def test_clearing_empty_results_restores_the_current_page_without_interrupting_playback(self):
        from playwright.sync_api import expect

        self.add_catalog_pages()
        page = self.page(self.chromium, tracks=100)
        page.click("#page-next")
        expect(page.locator("#page-count")).to_have_text("101–200 / 755")
        page.click("#play-all")
        self.playing(page)
        before = page.request.get(self.url + "api/state").json()
        query = page.locator("#request")
        query.fill("播放我喜欢的歌")
        query.press("Enter")
        expect(page.locator("#empty")).to_be_visible()
        expect(page.locator("#play-all")).to_be_disabled()
        page.click("#save-toggle")
        expect(page.locator("#save-form")).to_be_visible()

        current = before["items"][before["index"]]["key"]
        response = page.request.post(
            self.url + "api/feedback", headers={"Origin": self.url.rstrip("/")},
            data={"key": current, "action": "like", "enabled": True},
        )
        self.assertEqual(response.status, 200)
        requests = []
        page.on("request", lambda req: requests.append(req.url.rsplit("/", 1)[-1]))
        query.clear()
        expect(query).to_be_focused()
        expect(page.locator("#pages")).to_be_visible()
        expect(page.locator("#page-count")).to_have_text("101–200 / 755")
        expect(page.locator("#results .result")).to_have_count(100)
        expect(page.locator("#empty")).to_be_hidden()
        expect(page.locator("#proposal-head")).to_be_hidden()
        expect(page.locator("#save-toggle")).to_have_attribute("aria-expanded", "false")
        expect(page.locator("#play-all")).to_be_enabled()
        self.assertFalse({"home", "mix"}.intersection(requests))
        expect(page.locator("#heart")).to_have_attribute("aria-pressed", "true")
        after = page.request.get(self.url + "api/state").json()
        self.assertEqual((before["epoch"], before["items"]), (after["epoch"], after["items"]))
        self.assertFalse(page.locator("#audio").evaluate("audio => audio.paused"))
        self.assertFalse(self.errors)

    def test_empty_submit_skips_saved_back_history_and_clears_search_errors(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        query = page.locator("#request")
        query.fill("来五首")
        query.press("Enter")
        results = page.locator("#results .result")
        expect(results).to_have_count(5)
        page.click("#saved")
        query.clear()
        expect(page.locator("#saved-view")).to_be_visible()
        page.locator(".saved-entry").click()
        expect(results).to_have_count(3)
        page.click("#restore-catalog")
        expect(results).to_have_count(5)
        for value in ("", "   "):
            page.click("#saved")
            page.locator(".saved-entry").click()
            expect(results).to_have_count(3)
            query.fill("草稿")
            query.fill(value)
            expect(results).to_have_count(3)
            if value:
                query.press("Enter")
            else:
                page.click("#generate")
            expect(results).to_have_count(100)
            expect(query).to_have_value("")

        query.fill("不明关键词xyz")
        with page.expect_response("**/api/mix") as response:
            query.press("Enter")
        self.assertEqual(response.value.status, 422)
        expect(page.locator("#library-status")).to_be_visible()
        expect(page.locator("#library-status")).to_have_text("没找到匹配的歌曲")
        query.evaluate("""input => {
            input.value = "";
            input.dispatchEvent(new InputEvent("input", { isComposing: true }));
        }""")
        expect(page.locator("#library-status")).to_be_visible()
        query.dispatch_event("compositionend")
        expect(page.locator("#library-status")).to_be_hidden()
        expect(query).to_be_focused()
        self.assertFalse(self.errors)

    def test_keyword_search_plays_a_later_recording_and_restores_page_on_clear(self):
        from playwright.sync_api import expect

        self.add_catalog_pages()
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.client.server_key, [
                {"id": "999", "title": "我不是黄蓉", "artist": "王蓉", "duration": 90},
            ])
        page = self.page(self.chromium, tracks=100)
        page.click("#page-next")
        expect(page.locator("#page-count")).to_have_text("101–200 / 756")
        query = page.locator("#request")
        target = page.locator("#results .song").filter(has_text="我不是黄蓉")
        expect(target).to_have_count(0)
        query.fill("新曲")
        query.press("Enter")
        expect(page.locator("#result-count")).to_have_text("找到 655 首 · 显示前 100 首 · 可播 100 首")

        query.fill("不是黄蓉 王蓉")
        query.press("Enter")
        expect(page.locator("#result-title")).to_have_text("搜索结果")
        expect(page.locator("#results .result")).to_have_count(1)
        for control in ("rerank", "reroll", "save-toggle"):
            expect(page.locator(f"#{control}")).to_be_hidden()
        target.click()
        self.playing(page)
        expect(page.locator("#now-title")).to_have_text("我不是黄蓉")
        before = page.request.get(self.url + "api/state").json()

        refreshed = page.request.get(self.url + "api/home").json()
        page.route("**/api/sync", lambda route: route.fulfill(json=refreshed))
        with page.expect_response(lambda response: response.url.endswith("/api/mix")
                                  and response.request.post_data_json == {"text": "不是黄蓉 王蓉"}) as replay:
            page.click("#sync")
        self.assertTrue(replay.value.ok)
        expect(page.locator("#sync")).to_be_enabled()
        expect(page.locator("#result-title")).to_have_text("搜索结果")

        query.clear()
        expect(page.locator("#page-count")).to_have_text("101–200 / 756")
        expect(page.locator("#results .result")).to_have_count(100)
        after = page.request.get(self.url + "api/state").json()
        self.assertEqual((before["epoch"], before["items"]), (after["epoch"], after["items"]))
        self.assertFalse(page.locator("#audio").evaluate("audio => audio.paused"))

        query.fill("来两首适合通勤的歌")
        query.press("Enter")
        expect(page.locator("#result-title")).to_have_text("为你选的歌")
        expect(page.locator("#results .result")).to_have_count(2)
        expect(page.locator("#reroll")).to_be_visible()
        expect(page.locator("#save-toggle")).to_be_visible()
        query.fill("来两首适合通勤的歌，必须没有鼓")
        query.press("Enter")
        expect(page.locator("#library-status")).to_have_text("无法生成歌单，请检查选歌条件或规则名称")
        expect(page.locator("#results .result")).to_have_count(2)
        self.assertFalse(self.errors)

    def test_clearing_search_discards_pending_and_deferred_results(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        held = []
        page.route("**/api/mix", lambda route: held.append(route))
        query = page.locator("#request")
        for pending in (True, False):
            query.fill("来三首")
            with page.expect_request("**/api/mix"):
                page.click("#generate")
            query.focus()
            if not pending:
                held.pop().continue_()
                expect(page.locator("#catalog")).to_have_text("看结果")
            query.clear()
            expect(page.locator("#generate")).to_have_attribute("aria-busy", "false")
            if pending:
                with page.expect_request_finished(lambda req: req.url.endswith("/api/mix")):
                    held.pop().continue_()
            expect(page.locator("#catalog")).to_have_text("曲库")
            expect(page.locator("#library-status")).to_be_hidden()
            expect(query).to_be_focused()
            page.click("#catalog")
            expect(page.locator("#results .result")).to_have_count(100)
        self.assertFalse(self.errors)

    def test_slow_selection_does_not_steal_focus_or_switch_the_queue(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        page.emulate_media(reduced_motion="no-preference")
        page.click("#play-all")
        self.playing(page)
        blocked = []
        page.route("**/api/mix", lambda route: blocked.append(route))
        page.fill("#request", "来三首")
        with page.expect_request("**/api/mix"):
            page.click("#generate")
        wait_for(page, "() => document.body.dataset.busy === 'true'")
        self.assertEqual(len(blocked), 1)
        wash = page.locator(".ambient")
        motion = "node => getComputedStyle(node, '::before').animationPlayState"
        self.assertEqual(wash.evaluate(motion), "running")
        during_scroll = page.locator("#library-view").evaluate("""pane => new Promise((resolve, reject) => {
            const timeout = setTimeout(() => reject(Error("Library did not scroll")), 2000);
            pane.addEventListener("scroll", () => {
                clearTimeout(timeout);
                resolve(getComputedStyle(document.querySelector(".ambient"), "::before").animationPlayState);
            }, { once: true });
            pane.scrollTop = 200;
        })""")
        self.assertEqual(during_scroll, "paused")
        wait_for(page, "getComputedStyle(document.querySelector('.ambient'), '::before').animationPlayState === 'running'")
        page.click("#queue-panel")
        expect(page.locator("#queue-list")).to_be_visible()
        blocked.pop().continue_()
        wait_for(page, "() => document.body.dataset.busy !== 'true'")
        expect(page.locator("#queue-list")).to_be_visible()
        self.assertFalse(page.locator("#audio").evaluate("audio => audio.paused"))
        self.assertFalse(self.errors)

    def test_recent_feedback_and_device_menu_are_safe_on_a_narrow_screen(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        page.set_viewport_size({"width": 360, "height": 740})
        menu = page.locator("#device-trigger")
        menu.click()
        expect(page.locator("#device-panel")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#logout")).to_be_hidden()
        expect(menu).to_be_focused()
        row = page.locator("#results .result").first
        row.locator("summary").click()
        expect(row.locator(".track-info")).to_be_visible()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        with page.expect_response("**/api/feedback") as ack:
            row.locator('[data-action="like"]').click()
        self.assertTrue(ack.value.ok)
        expect(row.locator('[data-action="like"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#heart")).to_have_attribute("aria-pressed", "true")
        row.locator("summary").click()
        expect(row.locator(".track-info")).to_be_hidden()
        self.assertFalse(self.errors)

    def test_private_http_fallback_selects_the_command_and_never_the_password(self):
        from playwright.sync_api import expect

        page = self.chromium.new_page(viewport={"width": 360, "height": 700})
        self.addCleanup(page.close)
        page.add_init_script("""
            Object.defineProperty(navigator, "clipboard", { value: undefined });
            document.execCommand = () => false;
        """)
        page.goto(self.url)
        page.fill("#password", self.password)
        page.locator("#login-help summary").click()
        page.locator("#copy-command").click()
        expect(page.locator("#copy-status")).to_contain_text("复制")
        selected = page.evaluate("""() => {
            const current = document.activeElement;
            if (current instanceof HTMLInputElement || current instanceof HTMLTextAreaElement)
                return current.value.slice(current.selectionStart, current.selectionEnd);
            return window.getSelection().toString();
        }""")
        self.assertEqual(selected.strip(), "melo connect --relay --copy-password")
        self.assertNotIn(self.password, page.inner_text("body"))
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

    def test_qq_link_preserves_active_row_heart_and_current_occurrence(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        page.click("#play-all")
        self.playing(page)
        before = page.request.get(self.url + "api/state").json()
        original = before["items"][0]["key"]
        fixture = self.home / "songs.json"
        fixture.write_text(json.dumps(snapshot(songs=[song("relinked", title="重新关联的歌")])))

        with closing(db.connect(self.home)) as conn:
            catalog.import_qq(conn, fixture)
            catalog.set_match(conn, "confirm", "relinked", original)
        page.reload()
        page.locator("#claim").click()
        self.playing(page)
        row = page.locator('#results li[data-key="qq:relinked"]')
        expect(row).to_have_attribute("aria-current", "true")
        page.click("#heart")
        expect(page.locator("#heart")).to_have_attribute("aria-pressed", "true")
        row.locator("summary").click()
        expect(row.locator('[data-action="like"]')).to_have_attribute("aria-pressed", "true")
        row.locator("button.song").click()
        wait_for(page, "document.querySelector('#audio').paused")
        after = page.request.get(self.url + "api/state").json()
        self.assertEqual(after["epoch"], before["epoch"] + 1)
        self.assertEqual(after["items"][0]["key"], original)
        self.assertFalse(self.errors)

    def test_late_mix_keeps_reading_position_until_opened(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        held = []
        page.route("**/api/mix", lambda route: held.append(route))
        page.fill("#request", "来三首")
        with page.expect_request("**/api/mix"):
            page.click("#generate")
        view = page.locator("#library-view")
        view.evaluate("view => { view.scrollTop = 1500; }")
        with page.expect_response("**/api/mix"):
            held.pop().continue_()
        wait_for(page, "() => document.body.dataset.busy !== 'true'")
        self.assertEqual(view.evaluate("view => view.scrollTop"), 1500)
        page.click("#catalog")
        expect(page.locator("#results .result")).to_have_count(3)
        self.assertEqual(view.evaluate("view => view.scrollTop"), 0)
        self.assertFalse(self.errors)

    def test_sync_keeps_an_in_progress_save_form(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        page.fill("#request", "来三首")
        page.click("#generate")
        expect(page.locator("#results .result")).to_have_count(3)
        held = []
        page.route("**/api/sync", lambda route: held.append(route))
        with page.expect_request("**/api/sync"):
            page.click("#sync")
        page.click("#save-toggle")
        page.fill("#mix-name", "没有写完")
        with page.expect_response("**/api/mix"):
            held.pop().fulfill(json=page.request.get(self.url + "api/home").json())
        wait_for(page, "() => document.body.dataset.busy !== 'true'")
        expect(page.locator("#save-toggle")).to_have_attribute("aria-expanded", "true")
        expect(page.locator("#mix-name")).to_be_focused()
        expect(page.locator("#mix-name")).to_have_value("没有写完")
        self.assertFalse(self.errors)

    def test_opening_deferred_results_supersedes_in_flight_sync(self):
        from playwright.sync_api import expect

        page = self.page(self.chromium, tracks=100)
        page.fill("#request", "来三首")
        page.click("#generate")
        expect(page.locator("#results .result")).to_have_count(3)
        held = []
        page.route("**/api/mix", lambda route: held.append(route))
        page.fill("#request", "来五首")
        with page.expect_request("**/api/mix"):
            page.click("#generate")
        page.focus("#request")
        held.pop().continue_()
        expect(page.locator("#catalog")).to_have_text("看结果")
        refreshed = page.request.get(self.url + "api/home").json()
        page.route("**/api/sync", lambda route: route.fulfill(json=refreshed))
        with page.expect_request("**/api/mix"):
            page.click("#sync")
        page.click("#catalog")
        expect(page.locator("#results .result")).to_have_count(5)
        held.pop().continue_()
        expect(page.locator("#sync")).to_be_enabled()
        expect(page.locator("#results .result")).to_have_count(5)
        self.assertFalse(self.errors)

    def add_catalog_pages(self):
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, Upstream.server_key, [
                {"id": str(i), "title": "新曲 " + str(i), "duration": 90}
                for i in range(100, 755)
            ])

    def test_paging_reaches_all_755_songs_and_keeps_the_playing_queue(self):
        from playwright.sync_api import expect

        self.add_catalog_pages()
        page = self.page(self.chromium, tracks=100)
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.locator("#pages")).to_be_visible()
        expect(page.locator("#page-prev")).to_be_disabled()
        page.click("#play-all")
        self.playing(page)
        state = page.request.get(self.url + "api/state").json()
        keys = []
        for index in range(8):
            if index:
                with page.expect_response("**/api/mix") as response:
                    page.click("#page-next")
                self.assertTrue(response.value.ok)
            expect(page.locator("#page-count")).to_contain_text("755")
            page.wait_for_function("""first =>
                document.querySelector('#page-count').textContent.trim().startsWith(first)
            """, arg=str(index * 100 + 1))
            expect(page.locator("#results .result")).to_have_count(55 if index == 7 else 100)
            keys.extend(page.locator("#results .result").evaluate_all("rows => rows.map(row => row.dataset.key)"))
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.assertEqual(len(set(keys)), 755)
        expect(page.locator("#page-next")).to_be_disabled()
        page.fill("#request", "来三首")
        page.click("#generate")
        expect(page.locator("#results .result")).to_have_count(3)
        expect(page.locator("#pages")).to_be_hidden()
        page.click("#restore-catalog")
        expect(page.locator("#results .result")).to_have_count(55)
        self.assertEqual(page.locator("#results .result").last.get_attribute("data-key"), keys[-1])
        page.click("#page-prev")
        expect(page.locator("#results .result")).to_have_count(100)
        after = page.request.get(self.url + "api/state").json()
        self.assertEqual((state["epoch"], state["items"]), (after["epoch"], after["items"]))
        self.assertFalse(page.locator("#audio").evaluate("audio => audio.paused"))
        self.assertFalse(self.errors)

    def test_late_catalog_page_cannot_replace_a_newer_mix(self):
        from playwright.sync_api import expect

        self.add_catalog_pages()
        page = self.page(self.chromium, tracks=100)
        held = []

        def intercept(route):
            if route.request.post_data_json.get("offset"):
                held.append(route)
            else:
                route.continue_()

        page.route("**/api/mix", intercept)
        with page.expect_request("**/api/mix"):
            page.click("#page-next")
        page.fill("#request", "来三首")
        page.click("#generate")
        expect(page.locator("#results .result")).to_have_count(3)
        held.pop().continue_()
        wait_for(page, "() => document.body.dataset.busy !== 'true'")
        expect(page.locator("#results .result")).to_have_count(3)
        expect(page.locator("#pages")).to_be_hidden()
        self.assertFalse(self.errors)

    def test_paging_after_another_device_syncs_updates_both_counts(self):
        from playwright.sync_api import expect

        self.add_catalog_pages()
        page = self.page(self.chromium, tracks=100)
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, Upstream.server_key, [
                {"id": "another-track", "title": "更多收藏", "duration": 90}
            ])
        page.click("#page-next")
        expect(page.locator("#page-count")).to_contain_text("756")
        page.click("#device-trigger")
        expect(page.locator("#catalog-count")).to_have_text("756 首可播 / 756 首收录")
