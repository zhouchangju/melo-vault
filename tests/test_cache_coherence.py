import hashlib
import json
import os
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

WEB = Path(__file__).resolve().parents[1] / "melo_vault" / "web"


def original(nav_id, raw, size=None):
    return {
        "key": nav_id,
        "nav_id": nav_id,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw) if size is None else size,
        "playable": True,
    }


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1", "Requires Playwright and Chromium")
class CacheCoherenceTest(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        self.raw = {"one": b"first original", "two": b"second original"}
        self.index = [original(key, raw) for key, raw in self.raw.items()]
        self.index_status = 200
        self.index_count = 0
        self.index_started = Event()
        self.index_release = Event()
        self.index_release.set()
        self.audio_started = Event()
        self.audio_release = Event()
        self.audio_release.set()
        self.streams = []
        self.blocked = set()
        self.streaming = set()
        self.no_length = set()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, status, body=b"", headers=None, length=True):
                self.send_response(status)
                self.send_header("Cache-Control", "no-store")
                if length:
                    self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                url = urlsplit(self.path)
                if url.path == "/api/cache-index":
                    fixture.index_count += 1
                    fixture.index_started.set()
                    fixture.index_release.wait(5)
                    body = json.dumps({"scope": "test-account", "items": fixture.index}).encode()
                    return self.respond(fixture.index_status, body)
                if url.path == "/api/audio":
                    nav_id = parse_qs(url.query)["nav_id"][0]
                    raw = fixture.raw[nav_id]
                    requested = self.headers.get("Range")
                    fixture.streams.append((nav_id, requested))
                    headers = {"Content-Type": "audio/wav"}
                    if requested:
                        start, end = requested.removeprefix("bytes=").split("-")
                        start, end = int(start), int(end)
                        headers["Content-Range"] = f"bytes {start}-{end}/{len(raw)}"
                        return self.respond(206, raw[start:end + 1], headers)
                    if nav_id in fixture.streaming:
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(raw)))
                        self.send_header("Content-Type", "audio/wav")
                        self.end_headers()
                        self.wfile.write(raw[:1])
                        self.wfile.flush()
                        fixture.audio_release.wait(5)
                        return self.wfile.write(raw[1:])
                    if nav_id in fixture.blocked:
                        fixture.audio_started.set()
                        fixture.audio_release.wait(5)
                    return self.respond(200, raw, headers, length=nav_id not in fixture.no_length)
                if url.path == "/sw.js":
                    return self.respond(200, (WEB / "sw.js").read_bytes(), {"Content-Type": "text/javascript"})
                if url.path == "/":
                    return self.respond(200, b"<!doctype html><title>Cache coherence fixture</title>",
                                        {"Content-Type": "text/html"})
                self.respond(200)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=3)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.audio_release.set)
        self.addCleanup(self.index_release.set)
        self.url = f"http://127.0.0.1:{server.server_port}/"
        playwright = self.enterContext(sync_playwright())
        chromium = playwright.chromium.launch(
            executable_path=os.environ.get("MELO_CHROMIUM"),
            args=["--proxy-server=direct://", "--proxy-bypass-list=*"],
        )
        self.addCleanup(chromium.close)
        self.context = chromium.new_context(service_workers="allow")

    def page(self):
        page = self.context.new_page()
        page.goto(self.url)
        page.evaluate("""async () => {
          await navigator.serviceWorker.register('/sw.js');
          await navigator.serviceWorker.ready;
        }""")
        page.wait_for_function("navigator.serviceWorker.controller !== null")
        return page

    def start(self, page, expression):
        page.evaluate("(source) => { window.operation = eval(source); }", expression)

    def send(self, page, action, **fields):
        response = page.evaluate("""data => new Promise(resolve => {
          const channel = new MessageChannel();
          channel.port1.onmessage = ({data}) => {
            channel.port1.close();
            resolve(data);
          };
          navigator.serviceWorker.controller.postMessage(
            {type: 'melo-offline', ...data}, [channel.port2],
          );
        })""", {"action": action, **fields})
        return response

    def pin(self, page, item):
        key = json.dumps([item["key"], item["nav_id"]], separators=(",", ":"))
        return self.send(page, "pin", hash=item["sha256"], key=key)

    def hashes(self, page):
        return {entry["sha256"] for entry in self.send(page, "list")["value"]["tracks"]}

    def play_expression(self, track, byte_range=None):
        headers = {"Range": byte_range} if byte_range else {}
        return f"""fetch('/api/audio?key={track}&nav_id={track}', {{headers: {json.dumps(headers)}}})
          .then(async res => [res.status, res.headers.get('Content-Range'), await res.text()])"""

    def test_same_scope_refresh_replaces_old_hashes_across_tabs(self):
        first, second, downloading = self.page(), self.page(), self.page()
        for page in [first, second, downloading]:
            self.assertIn("value", self.send(page, "connect"))
        self.assertIn("value", self.pin(first, self.index[0]))
        self.blocked.add("two")
        self.audio_release.clear()
        self.start(downloading, """(() => new Promise(resolve => {
          const channel = new MessageChannel();
          channel.port1.onmessage = e => resolve(e.data);
          navigator.serviceWorker.controller.postMessage(
            {type: 'melo-offline', action: 'preload', key: '["two","two"]'}, [channel.port2],
          );
        }))()""")
        self.assertTrue(self.audio_started.wait(3))

        self.raw = {"one": b"new first original", "two": b"new second original"}
        self.index = [original(key, raw) for key, raw in self.raw.items()]
        self.assertEqual(self.send(second, "connect")["value"]["tracks"], [])
        self.audio_release.set()
        self.assertIn("error", downloading.evaluate("window.operation"))
        self.assertEqual(self.hashes(first), set())
        plan = self.send(first, "plan", target="library")["value"]
        self.assertEqual({item["hash"] for item in plan}, {item["sha256"] for item in self.index})
        self.assertEqual(first.evaluate(self.play_expression("one", "bytes=0-2")),
                         [206, f"bytes 0-2/{len(self.raw['one'])}", "new"])
        current = self.index[0]
        self.assertIn("value", self.pin(first, current))
        self.assertEqual(self.hashes(first), {current["sha256"]})

        self.index = []
        self.assertIn("value", self.send(second, "connect"))
        self.assertEqual(self.hashes(second), {current["sha256"]})
        self.index_status = 503
        self.assertIn("error", self.send(second, "connect"))
        self.assertEqual(self.hashes(first), {current["sha256"]})

    def test_first_play_after_reload_waits_for_one_shared_connection(self):
        page = self.page()
        self.assertIn("value", self.send(page, "connect"))
        self.assertIn("value", self.pin(page, self.index[0]))
        self.streams.clear()
        page.reload()
        requests = self.index_count
        self.index_started.clear()
        self.index_release.clear()
        self.start(page, self.play_expression("one", "bytes=0-2"))
        self.assertTrue(self.index_started.wait(3))
        self.assertEqual(self.streams, [])
        self.index_release.set()
        self.assertEqual(page.evaluate("window.operation"), [206, "bytes 0-2/14", "fir"])
        self.assertIn("value", self.send(page, "connect"))
        self.assertEqual(self.index_count, requests + 1)
        self.assertEqual(self.streams, [])

    def test_explicit_refresh_replaces_an_implicit_playback_index(self):
        page = self.page()
        self.assertIn("value", self.send(page, "connect"))
        self.assertIn("value", self.pin(page, self.index[0]))
        page.reload()
        self.assertEqual(page.evaluate(self.play_expression("one"))[2], "first original")
        self.raw["one"] = b"replacement"
        self.index = [original(key, raw) for key, raw in self.raw.items()]
        self.assertIn("value", self.send(page, "refresh"))
        self.assertEqual(self.hashes(page), set())
        self.assertEqual(page.evaluate(self.play_expression("one"))[2], "replacement")

    def test_play_waits_for_prefetch_and_falls_back_if_verification_fails(self):
        page = self.page()
        self.assertIn("value", self.send(page, "connect"))
        for track, valid in [("one", True), ("two", False)]:
            with self.subTest(track=track):
                if not valid:
                    self.raw[track] = b"badbad original"
                self.audio_started.clear()
                self.audio_release.clear()
                self.blocked.add(track)
                self.start(page, f"""new Promise(resolve => {{
                  const channel = new MessageChannel();
                  channel.port1.onmessage = e => resolve(e.data);
                  navigator.serviceWorker.controller.postMessage(
                    {{type: 'melo-offline', action: 'preload', key: '["{track}","{track}"]'}}, [channel.port2],
                  );
                }})""")
                self.assertTrue(self.audio_started.wait(3))
                playback = self.play_expression(track, "bytes=1-3")
                page.evaluate("(source) => { window.playback = eval(source); }", playback)
                page.wait_for_timeout(150)
                self.assertNotIn((track, "bytes=1-3"), self.streams)
                self.audio_release.set()
                raw = self.raw[track]
                self.assertEqual(page.evaluate("window.playback"),
                                 [206, f"bytes 1-3/{len(raw)}", raw[1:4].decode()])
                self.assertEqual((track, "bytes=1-3") in self.streams, not valid)
                self.assertIn("value" if valid else "error", page.evaluate("window.operation"))

    def test_another_playback_range_does_not_wait_for_stream_completion(self):
        page = self.page()
        self.assertIn("value", self.send(page, "connect"))
        self.streaming.add("one")
        self.audio_release.clear()
        received = page.evaluate("""async () => {
          const response = await fetch('/api/audio?key=one&nav_id=one');
          window.reader = response.body.getReader();
          return Array.from((await window.reader.read()).value);
        }""")
        self.assertEqual(received, [ord("f")])
        try:
            ranged = page.evaluate("""async () => {
              const response = await fetch('/api/audio?key=one&nav_id=one', {
                headers: {Range: 'bytes=1-3'}, signal: AbortSignal.timeout(1500),
              });
              return [response.status, await response.text()];
            }""")
            self.assertEqual(ranged, [206, "irs"])
        finally:
            self.audio_release.set()
        self.assertEqual(page.evaluate("""async () => {
          const part = await window.reader.read();
          const end = await window.reader.read();
          return [new TextDecoder().decode(part.value), end.done];
        }"""), ["irst original", True])

    def test_manual_download_refuses_large_index_and_aborts_oversized_body(self):
        page = self.page()
        self.index[0] = original("one", self.raw["one"], 64 * 1024 ** 2 + 1)
        self.no_length.add("two")
        self.raw["two"] += b"unexpected extra bytes"
        self.assertIn("value", self.send(page, "connect"))
        self.assertIn("64 MiB", self.send(page, "plan", keys=['["one","one"]'])["error"])
        self.assertIn("64 MiB", self.pin(page, self.index[0])["error"])
        self.assertEqual(self.streams, [])
        self.assertIn("长度", self.pin(page, self.index[1])["error"])
        self.assertEqual(self.hashes(page), set())
