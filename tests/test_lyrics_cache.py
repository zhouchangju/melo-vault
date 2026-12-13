import hashlib
import json
import os
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import parse_qsl, urlsplit

WEB = Path(__file__).resolve().parents[1] / "melo_vault" / "web"
SEND = """data => new Promise(resolve => {
  const channel = new MessageChannel();
  channel.port1.onmessage = event => {
    channel.port1.close();
    resolve(event.data);
  };
  navigator.serviceWorker.controller.postMessage({type: 'melo-offline', ...data}, [channel.port2]);
})"""
GET = """async ([url, options]) => {
  try {
    const response = await fetch(url, options);
    return [response.status, await response.text()];
  } catch {
    return [0, ''];
  }
}"""


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright")
class LyricsCacheTest(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        self.raw = {track: f"synthetic audio {track}".encode() for track in ("one", "two", "three")}
        self.scope = "one"
        self.offline = False
        self.blocked = set()
        self.lyrics_status = {}
        self.oversized = set()
        self.lyric_text = "Synthetic line"
        self.lyrics_requested = Counter()
        self.synthetic_requested = 0
        self.audio_requested = Counter()
        self.lyrics_started = Event()
        self.lyrics_release = Event()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, status, body=b"", content_type="text/plain", length=True):
                self.send_response(status)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Type", content_type)
                if length:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path.startswith("/.melo-lyrics/"):
                    fixture.synthetic_requested += 1
                    return self.respond(200, b"unexpected server data")
                if fixture.offline:
                    self.close_connection = True
                    return
                if url.path.startswith("/api/"):
                    if self.headers.get("Cookie") != f"fixture={fixture.scope}":
                        return self.respond(401)
                    if url.path == "/api/cache-index":
                        items = [fixture.item(track) for track in fixture.raw]
                        if getattr(fixture, "alias", False):
                            items.append(fixture.item("one") | {"key": "qq:linked"})
                        return self.respond(200, json.dumps({"scope": fixture.scope, "items": items}).encode())
                    if url.path == "/api/home":
                        return self.respond(200)
                    fields = parse_qsl(url.query)
                    if len(fields) != 2 or [name for name, _ in fields] != ["key", "nav_id"]:
                        return self.respond(400)
                    track = fields[1][1]
                    alias = getattr(fixture, "alias", False) and track == "one" and fields[0][1] == "qq:linked"
                    if track not in fixture.raw or (not alias and fields[0][1] != fixture.item(track)["key"]):
                        return self.respond(404)
                    if url.path == "/api/audio":
                        fixture.audio_requested[track] += 1
                        return self.respond(200, fixture.raw[track], "audio/wav")
                    if url.path == "/api/lyrics":
                        fixture.lyrics_requested[track] += 1
                        body = fixture.payload(track)
                        if track in fixture.blocked:
                            fixture.lyrics_started.set()
                            fixture.lyrics_release.wait(6)
                        oversized = track in fixture.oversized
                        if oversized:
                            body["lines"][0]["text"] = "x" * 1024 ** 2
                        return self.respond(fixture.lyrics_status.get(track, 200), json.dumps(body).encode(),
                                            "application/json", length=not oversized)
                if url.path == "/":
                    return self.respond(200, b"<!doctype html><title>Lyrics cache fixture</title>", "text/html")
                if url.path == "/lyrics.js":
                    return self.respond(200, b"window.fixtureLyrics = true;", "text/javascript")
                if url.path in {"/sw.js", "/app.css", "/app.js", "/offline.js", "/manifest.webmanifest", "/icon.svg"}:
                    return self.respond(200, (WEB / url.path[1:]).read_bytes(), "text/javascript")
                self.respond(404)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=3)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.lyrics_release.set)
        self.url = f"http://127.0.0.1:{server.server_port}/"
        playwright = self.enterContext(sync_playwright())
        if os.environ.get("MELO_TEST_OFFLINE_WEBKIT") == "1":
            browser = playwright.webkit.launch()
        else:
            browser = playwright.chromium.launch(executable_path=os.environ.get("MELO_CHROMIUM"), args=[
                "--proxy-server=direct://", "--proxy-bypass-list=*",
            ])
        self.addCleanup(browser.close)
        self.context = browser.new_context(service_workers="allow")
        self.authenticate()

    def item(self, track):
        raw = self.raw[track]
        return {
            "key": f"fixture {track}", "nav_id": track, "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw), "playable": True,
        }

    def payload(self, track):
        return {
            "recording": f"fictional-{self.scope}-{track}", "kind": "line",
            "lines": [{"start": 100, "end": 800, "text": self.lyric_text}],
        }

    def authenticate(self):
        self.context.add_cookies([{"name": "fixture", "value": self.scope, "url": self.url}])

    def page(self):
        page = self.context.new_page()
        page.goto(self.url)
        page.evaluate("""async () => {
          await navigator.serviceWorker.register('/sw.js');
          await navigator.serviceWorker.ready;
        }""")
        page.wait_for_function("navigator.serviceWorker.controller !== null")
        return page

    def send(self, page, action, **fields):
        return page.evaluate(SEND, {"action": action, **fields})

    def connect(self, page):
        self.assertIn("value", self.send(page, "connect"))

    def download(self, page, track, action="pin", **fields):
        item = self.item(track)
        key = json.dumps([item["key"], item["nav_id"]], separators=(",", ":"))
        self.assertIn("value", self.send(page, action, hash=item["sha256"], key=key, **fields))

    def get(self, page, path, **options):
        return page.evaluate(GET, [path, options])

    def open_offline(self, page):
        self.offline = True
        self.assertIsNotNone(self.send(page, "open-offline")["value"])

    def lyric_url(self, track):
        return f"/api/lyrics?key=fixture+{track}&nav_id={track}"

    def local_path(self, track):
        return "/.melo-lyrics/" + self.item(track)["sha256"]

    def wait_lyrics(self, page, track):
        path = self.local_path(track)
        deadline = monotonic() + 5
        while True:
            status, body = self.get(page, path)
            if status == 200 or monotonic() >= deadline:
                break
            sleep(0.02)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), self.payload(track))

    def wait_requests(self, **counts):
        deadline = monotonic() + 5
        while not all(self.lyrics_requested[track] >= count for track, count in counts.items()):
            self.assertLess(monotonic(), deadline, (counts, self.lyrics_requested))
            sleep(0.02)

    def test_automatic_lyrics_are_shared_and_audio_finishes_first(self):
        online, offline = self.page(), self.page()
        self.connect(online)
        self.assertIn("value", self.send(online, "enable", enabled=True))
        self.blocked.add("one")
        self.assertEqual(self.get(online, "/api/audio?key=fixture+one&nav_id=one"),
                         [200, self.raw["one"].decode()])
        self.assertTrue(self.lyrics_started.wait(3))
        self.assertEqual(self.get(online, self.local_path("one"))[0], 404)
        online.evaluate("""path => { window.currentLyrics = Promise.all([fetch(path), fetch(path)]).then(
          responses => Promise.all(responses.map(response => response.json())),
        ); }""", self.lyric_url("one"))
        online.evaluate("new Promise(resolve => setTimeout(resolve, 100))")
        self.lyrics_release.set()
        self.assertEqual(online.evaluate("window.currentLyrics"), [self.payload("one")] * 2)
        self.assertEqual(self.lyrics_requested["one"], 1)
        self.open_offline(offline)
        self.wait_lyrics(offline, "one")
        self.assertEqual(self.get(offline, self.lyric_url("one"))[0], 0)
        self.assertEqual(self.get(offline, "/lyrics.js"), [200, "window.fixtureLyrics = true;"])
        self.assertEqual(self.synthetic_requested, 0)

    def test_retained_bulk_and_prefetched_originals_keep_lyrics(self):
        online, offline = self.page(), self.page()
        self.connect(online)
        self.send(online, "enable", enabled=True)
        self.blocked.add("one")
        self.download(online, "one")
        self.assertTrue(self.lyrics_started.wait(3))
        self.download(online, "two", job="bulk-fixture")
        self.download(online, "three", action="preload")
        self.wait_requests(one=1, two=1, three=1)
        self.lyrics_release.set()
        self.open_offline(offline)
        for track in self.raw:
            self.wait_lyrics(offline, track)
        self.assertIn("value", self.send(offline, "trim"))
        self.assertEqual(self.get(offline, self.local_path("three"))[0], 404)
        self.wait_lyrics(offline, "one")
        self.send(offline, "remove", hash=self.item("two")["sha256"])
        self.assertEqual(self.get(offline, self.local_path("two"))[0], 404)
        self.send(online, "enable", enabled=False)
        self.assertEqual(self.get(offline, self.local_path("one"))[0], 404)
        self.assertIsNone(self.send(offline, "open-offline")["value"])

    def test_alias_backfills_lyrics_for_the_same_cached_recording(self):
        online, offline = self.page(), self.page()
        self.connect(online)
        self.send(online, "enable", enabled=True)
        self.lyrics_status["one"] = 503
        self.download(online, "one")
        self.wait_requests(one=1)
        self.alias = True
        self.lyrics_status.clear()
        self.assertIn("value", self.send(online, "refresh"))
        self.assertEqual(self.get(online, "/api/lyrics?key=qq%3Alinked&nav_id=one")[0], 200)
        self.open_offline(offline)
        self.wait_lyrics(offline, "one")

    def test_cached_audio_backfills_and_online_lyrics_stay_authenticated(self):
        online, offline = self.page(), self.page()
        self.connect(online)
        self.send(online, "enable", enabled=True)
        self.lyrics_status["one"] = 503
        self.download(online, "one")
        self.wait_requests(one=1)
        self.assertEqual(self.get(online, self.lyric_url("one"))[0], 503)
        self.lyrics_status.clear()
        self.assertEqual(self.get(online, self.lyric_url("one"), credentials="omit")[0], 401)
        before = self.lyrics_requested["one"]
        self.assertEqual(self.get(online, "/api/audio?key=fixture+one&nav_id=one")[0], 200)
        self.assertEqual(self.audio_requested["one"], 1)
        self.wait_requests(one=before + 1)
        self.open_offline(offline)
        self.wait_lyrics(offline, "one")
        self.assertIn("value", self.send(online, "expire"))
        self.assertEqual(self.get(offline, self.local_path("one"))[0], 404)
        self.offline = False
        self.connect(online)
        self.open_offline(offline)
        self.wait_lyrics(offline, "one")
        self.assertIn("value", self.send(online, "clear"))
        self.assertEqual(self.get(offline, self.local_path("one"))[0], 404)

    def test_refresh_and_account_switch_reject_stale_lyrics(self):
        online, offline = self.page(), self.page()
        self.connect(online)
        self.send(online, "enable", enabled=True)
        self.blocked.add("one")
        self.download(online, "one")
        self.assertTrue(self.lyrics_started.wait(3))
        obsolete = self.local_path("one")
        self.raw["one"] = b"replacement audio"
        self.assertIn("value", self.send(online, "refresh"))
        self.blocked.clear()
        self.lyrics_release.set()
        self.download(online, "one")
        self.wait_requests(one=2)
        self.open_offline(offline)
        self.wait_lyrics(offline, "one")
        self.assertEqual(self.get(offline, obsolete)[0], 404)
        self.offline = False
        self.scope = "two"
        self.authenticate()
        self.connect(online)
        self.assertEqual(self.get(offline, self.local_path("one"))[0], 404)
        self.assertEqual(self.get(online, self.lyric_url("one"))[0], 200)
        self.assertEqual(self.synthetic_requested, 0)

    def test_remove_during_fetch_then_retain_same_hash_uses_fresh_lyrics(self):
        online, offline = self.page(), self.page()
        self.connect(online)
        self.send(online, "enable", enabled=True)
        self.blocked.add("one")
        self.download(online, "one")
        self.assertTrue(self.lyrics_started.wait(3))
        self.send(online, "remove", hash=self.item("one")["sha256"])
        self.blocked.clear()
        self.lyric_text = "Fresh synthetic line"
        self.download(online, "one")
        self.wait_requests(one=2)
        self.lyrics_release.set()
        self.open_offline(offline)
        self.wait_lyrics(offline, "one")

    def test_oversized_lengthless_lyrics_never_replace_audio(self):
        online, offline = self.page(), self.page()
        self.connect(online)
        self.send(online, "enable", enabled=True)
        self.oversized.add("one")
        self.download(online, "one")
        self.assertEqual(self.get(online, self.lyric_url("one"))[0], 502)
        self.open_offline(offline)
        self.assertEqual(self.get(offline, self.local_path("one"))[0], 404)
        self.assertEqual(self.get(offline, self.local_path("one").replace("lyrics", "offline")),
                         [200, self.raw["one"].decode()])
