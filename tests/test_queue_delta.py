import os
import unittest
from contextlib import closing

from melo_vault import catalog, db
from tests import test_browser_playback, test_relay


class QueueDeltaTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_relay.RelayTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.token = self.fixture.login()
        self.a, self.b = (self.fixture.keys[key] for key in ("audio-a", "audio-b"))

    def request(self, revision=None, action=None, **fields):
        headers = {} if revision is None else {"X-Melo-Queue": revision}
        if action is None:
            return self.fixture.request("GET", "/api/state", token=self.token, headers=headers)
        data = {
            "action": action, "device": "mac", "label": "Mac", "epoch": 0, "seq": 1,
            "index": 0, "position_ms": 0, "playing": False, "repeat": "off", "shuffle": False,
        }
        return self.fixture.request(
            "POST", "/api/transport", data=data | fields, token=self.token, headers=headers,
        )

    def test_handoff_and_movement_keep_duplicate_queue_out_of_responses(self):
        keys = [self.a, self.b] * 50
        status, headers, full = self.request("full", "load", keys=keys)
        self.assertEqual(status, 200)
        revision = full.pop("queue_revision")
        self.assertRegex(revision, r"^[0-9a-f]{64}$")
        self.assertEqual([item["key"] for item in full["items"]], keys)
        self.assertEqual(self.request()[2], full)
        for _ in range(5):
            status, compact_headers, compact = self.request(revision)
            self.assertEqual(status, 200)
            self.assertEqual(compact_headers["Cache-Control"], "no-store")
            self.assertEqual(compact, {key: value for key, value in full.items() if key != "items"}
                             | {"queue_revision": revision})
            self.assertLess(int(compact_headers["Content-Length"]), int(headers["Content-Length"]) / 10)

        status, _, moved = self.request(revision, "update", epoch=1, index=2, position_ms=4100)
        self.assertEqual((status, moved["index"], moved["position_ms"]), (200, 2, 4100))
        self.assertEqual(moved["queue_revision"], revision)
        self.assertNotIn("items", moved)

        status, _, claimed = self.request(revision, "claim", epoch=1, device="phone")
        self.assertEqual((status, claimed["owner"], claimed["epoch"], claimed["index"]), (200, "phone", 2, 2))
        self.assertEqual(claimed["queue_revision"], revision)
        self.assertNotIn("items", claimed)

        status, headers, rejected = self.request(revision, "update", epoch=1, position_ms=1)
        self.assertEqual(status, 409)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(rejected["state"], self.request()[2])
        self.assertEqual(rejected["state"]["items"], full["items"])
        self.assertEqual(rejected["state"]["position_ms"], 4100)

    def test_reorder_duplicate_count_and_metadata_invalidate_revision(self):
        keys = [self.a, self.b, self.a, self.b]
        status, _, original = self.request("full", "load", keys=keys)
        self.assertEqual(status, 200)
        reordered_keys = [self.a, self.a, self.b, self.b]
        status, _, reordered = self.request(
            original["queue_revision"], "reorder", epoch=1, keys=reordered_keys, shuffle=True,
        )
        self.assertEqual(status, 200)
        self.assertEqual([item["key"] for item in reordered["items"]], reordered_keys)
        self.assertNotEqual(reordered["queue_revision"], original["queue_revision"])

        keys_with_fewer_duplicates = reordered_keys[:-1]
        status, _, shorter = self.request(reordered["queue_revision"], "load", epoch=1, keys=keys_with_fewer_duplicates)
        self.assertEqual(status, 200)
        self.assertEqual([item["key"] for item in shorter["items"]], keys_with_fewer_duplicates)
        self.assertNotEqual(shorter["queue_revision"], reordered["queue_revision"])

        with closing(db.connect(self.fixture.home)) as conn:
            catalog.sync_tracks(conn, self.fixture.upstream.server_key, [
                {"id": "audio-a", "title": "公开曲目 A", "duration": 10},
                {"id": "audio-b", "title": "公开曲目 B", "duration": 20, "album": "新版专辑"},
            ], complete=False)
        status, _, renamed = self.request(shorter["queue_revision"], "load", epoch=2, keys=keys_with_fewer_duplicates)
        self.assertEqual(status, 200)
        self.assertEqual([item["key"] for item in renamed["items"]], keys_with_fewer_duplicates)
        self.assertEqual(renamed["items"][-1]["album"], "新版专辑")
        self.assertNotEqual(renamed["queue_revision"], shorter["queue_revision"])


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright and Chromium")
class BrowserQueueDeltaTest(test_browser_playback.BrowserFixture):
    setUp = test_browser_playback.BrowserReconnectTest.setUp

    def load_remote(self, page, epoch, keys):
        response = page.request.post(self.url + "api/transport", headers={"Origin": self.url.rstrip("/")}, data={
            "action": "load", "device": "test-remote", "label": "Remote", "epoch": epoch, "keys": keys,
            "index": 0, "position_ms": 0, "playing": False, "repeat": "off", "shuffle": False,
        })
        self.assertEqual(response.status, 200, response.text())

    def wait_queue(self, page, length):
        test_browser_playback.wait_for(page, f"document.querySelectorAll('#queue-list li').length === {length}")

    def test_slow_delta_after_new_load_and_relogin(self):
        with closing(db.connect(self.home)) as conn:
            key = catalog.tracks(conn)[0]["key"]
        page = self.page(self.chromium, tracks=1)
        self.load_remote(page, 0, [key])
        self.wait_queue(page, 1)

        held = []

        def hold_delta(route):
            if not held and route.request.headers.get("x-melo-queue") not in (None, "full"):
                response = route.fetch()
                self.assertNotIn("items", response.json())
                held.append((route, response))
            else:
                route.continue_()

        page.route("**/api/state", hold_delta)
        with page.expect_request("**/api/state"):
            page.wait_for_timeout(1900)
        self.assertEqual(len(held), 1)
        self.load_remote(page, 1, [key, key])
        page.click("#claim")
        self.playing(page)
        self.wait_queue(page, 2)
        route, response = held[-1]
        route.fulfill(response=response)
        with page.expect_response("**/api/state"):
            pass
        self.wait_queue(page, 2)

        held.clear()
        with page.expect_request("**/api/state"):
            page.wait_for_timeout(1900)
        self.assertEqual(len(held), 1)
        page.click("#device-trigger")
        page.click("#logout")
        page.fill("#password", self.password)
        with page.expect_response(lambda response: response.url.endswith("/api/state")
                                  and response.request.headers.get("x-melo-queue") == "full") as first:
            page.click("#login")
        self.assertEqual(len(first.value.json()["items"]), 2)
        self.wait_queue(page, 2)
        route, response = held[-1]
        route.fulfill(response=response)
        self.wait_queue(page, 2)
        self.assertTrue(page.eval_on_selector("#audio", "audio => audio.paused"))
        self.assertEqual(self.errors, [])

    def test_unmatched_delta_fetches_full_state(self):
        with closing(db.connect(self.home)) as conn:
            key = catalog.tracks(conn)[0]["key"]
        page = self.page(self.chromium, tracks=1)
        self.load_remote(page, 0, [key, key])
        self.wait_queue(page, 2)
        tampered = []

        def alter_delta(route):
            if not tampered and route.request.headers.get("x-melo-queue") not in (None, "full"):
                response = route.fetch()
                data = response.json()
                self.assertNotIn("items", data)
                tampered.append(True)
                route.fulfill(response=response, json=data | {"queue_revision": "0" * 64})
            else:
                route.continue_()

        page.route("**/api/state", alter_delta)
        with page.expect_response(lambda response: response.url.endswith("/api/state")
                                  and response.request.headers.get("x-melo-queue") == "full") as fallback:
            pass
        self.assertEqual(len(fallback.value.json()["items"]), 2)
        self.wait_queue(page, 2)
        self.assertEqual(self.errors, [])
