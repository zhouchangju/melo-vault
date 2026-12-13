import json
import os
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlencode

from melo_vault import catalog, db, navidrome, relay
from melo_vault.nav_transport import NavidromeError
from tests.test_real_server import disposable_server

_BINARY = os.environ.get("MELO_TEST_NAVIDROME")
_PASSWORD = "lyric-test-listener"
_SONG = {"id": "own", "title": "Fixture", "artist": "Test", "album": "Synthetic"}
_TTML = """<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="zh">
<head><metadata><translation xml:lang="en"><text for="l1">Clouds part</text></translation></metadata></head>
<body><div><p key="l1" begin="00:00:01.000" end="00:00:04.000"><span begin="00:00:01.000" end="00:00:02.000">云</span> <span begin="00:00:02.000" end="00:00:04.000">开</span><br/>天</p></div></body>
</tt>"""


def _structured(*tracks):
    return {"lyricsList": {"structuredLyrics": list(tracks)}}


@contextmanager
def _running_relay(home):
    password_file = home / "listener.password"
    password_file.touch(mode=0o600)
    password_file.write_text(_PASSWORD)
    with relay.RelayServer(home, 0) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def _request(port, method, path, *, token=None, body=None):
    headers = {"Cookie": token} if token else {}
    if body is not None:
        headers |= {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"}
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request(method, path, headers=headers, body=json.dumps(body) if body else None)
        with conn.getresponse() as response:
            return response.status, response.headers, json.loads(response.read())


def _login(port):
    status, headers, _ = _request(port, "POST", "/api/login", body={"password": _PASSWORD})
    if status != 200:
        raise AssertionError("Could not log in to the disposable relay")
    return headers["Set-Cookie"].split(";", 1)[0]


def _get(port, key, nav_id, token=None):
    return _request(port, "GET", "/api/lyrics?" + urlencode({"key": key, "nav_id": nav_id}), token=token)


class _Upstream:
    server_key = "fixture-account"
    username = "fixture"

    def __init__(self):
        self.song = _SONG
        self.lyrics = _structured()
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "getSong":
            if self.song is None:
                raise NavidromeError("/private/upstream-secret", code=70)
            return {"song": self.song}
        if method == "getLyricsBySongId":
            return self.lyrics
        raise AssertionError("Unexpected upstream call")


class LyricsTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = home
        self.upstream = _Upstream()
        with closing(db.connect(home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                _SONG | {"path": "/private/media"},
                {"id": "missing", "title": "Unavailable", "missing": True},
            ])
            catalog.sync_tracks(conn, "foreign-account", [{"id": "foreign", "title": "Foreign"}])
            self.keys = {row["nav_id"]: row["nav_key"] for row in catalog.tracks(conn)}
        self.enterContext(patch.object(relay.RelayServer, "_client", return_value=self.upstream))
        self.port = self.enterContext(_running_relay(home))
        self.token = _login(self.port)

    def get(self, nav_id="own", key=None):
        return _get(self.port, key or self.keys["own"], nav_id, self.token)

    def test_authentication_wrong_recording_and_missing_ids(self):
        self.assertEqual(_get(self.port, self.keys["own"], "own")[0], 401)
        self.assertEqual(self.get("stale")[0], 404)
        self.assertEqual(self.get("missing", self.keys["missing"])[0], 404)
        self.assertEqual(self.get("foreign", self.keys["foreign"])[0], 404)
        self.assertEqual(self.get("")[0], 400)
        for query in ({"key": self.keys["own"]}, {"key": ["key", "key"], "nav_id": "own"},
                      {"key": "key", "nav_id": "own", "extra": "field"}):
            path = "/api/lyrics?" + urlencode(query, doseq=True)
            self.assertEqual(_request(self.port, "GET", path, token=self.token)[0], 400)
        self.assertEqual(self.upstream.calls, [])

    def test_rechecks_stale_recording_with_upstream_without_exposing_error(self):
        self.upstream.song = None
        status, _, payload = self.get()
        self.assertEqual(status, 404)
        self.assertNotIn("/private/", str(payload))
        self.upstream.song = _SONG | {"title": "Another recording"}
        self.assertEqual(self.get()[0], 404)
        self.assertEqual([method for method, _ in self.upstream.calls], ["getSong", "getSong"])

    def test_exact_catalog_rebind_keeps_recording_id(self):
        original = self.get()[2]["recording"]
        self.upstream.song = _SONG | {"id": "rebound"}
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [self.upstream.song], complete=True)
        self.assertEqual(self.get("own")[2]["recording"], original)
        self.assertEqual(self.get("rebound")[2]["recording"], original)
        self.assertEqual(self.upstream.calls[-1], ("getLyricsBySongId", {"id": "rebound", "enhanced": "true"}))

    def test_no_lyrics_plain_text_and_bounded_response(self):
        status, headers, payload = self.get()
        self.assertEqual(status, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(payload, {"recording": self.keys["own"], "kind": "none", "lines": []})

        self.upstream.lyrics = _structured({
            "displayArtist": "/private/media",
            "line": [{"value": "  Cloud\n sky  "}, {"value": ""}],
        })
        status, _, payload = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(payload["kind"], "plain")
        self.assertEqual(payload["lines"], [
            {"start": None, "end": None, "text": "  Cloud\n sky  "},
            {"start": None, "end": None, "text": ""},
        ])
        self.assertNotIn("/private/", str(payload))

        self.upstream.lyrics = _structured({"line": [{"start": 0, "value": "First line"}]})
        status, _, payload = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(payload["kind"], "line")
        self.assertEqual(payload["lines"], [{"start": 0, "end": None, "text": "First line"}])

        self.upstream.lyrics = _structured({"line": [{"value": "云" * (1024 * 1024 // 3)}]})
        status, _, payload = self.get()
        self.assertEqual(status, 502)
        self.assertEqual(set(payload), {"error"})

    def test_cue_offsets_and_line_times_are_preserved_and_sorted(self):
        self.upstream.lyrics = _structured({
            "kind": "main",
            "offset": 100,
            "line": [
                {"start": 5500, "value": "  last", "end": 6400},
                {"start": 1000, "value": "云 开\n天"},
            ],
            "cueLine": [{
                "index": 1, "start": 1000, "end": 4000, "value": "云 开\n天",
                "cue": [
                    {"start": 2000, "byteStart": 4, "byteEnd": 6},
                    {"start": 1000, "end": 2000, "byteStart": 0, "byteEnd": 3},
                ],
            }],
        }, {
            "kind": "translation", "line": [{"start": 900, "value": "Clouds part"}],
        })
        status, _, payload = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(payload["kind"], "word")
        self.assertEqual(payload["lines"], [
            {"start": 900, "end": 3900, "text": "云 开\n天", "translation": "Clouds part", "words": [
                {"start": 900, "end": 1900, "text": "云 "},
                {"start": 1900, "end": None, "text": "开"},
            ]},
            {"start": 5400, "end": 6300, "text": "  last"},
        ])


@unittest.skipUnless(_BINARY, "Set MELO_TEST_NAVIDROME to a Navidrome executable")
class LiveLyricsTest(unittest.TestCase):
    def test_enhanced_sidecars_and_empty_lyrics_through_authenticated_relay(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        query, ids = self.enterContext(disposable_server(_BINARY, home))
        music = home / "music"
        (music / "1.ttml").write_text(_TTML, encoding="utf-8")
        (music / "1.elrc").write_text("[00:01.00]<00:01.00>Other format", encoding="utf-8")
        (music / "2.elrc").write_text(
            "[offset:100]\n[00:02.00]<00:02.00>Two <00:03.00>words<00:04.00>", encoding="utf-8",
        )
        (music / "2.lrc").write_text("[00:01.00]Other format", encoding="utf-8")
        prior_scan = query("getScanStatus")["scanStatus"]["lastScan"]
        query("startScan", fullScan="true")
        until = time.monotonic() + 10
        while time.monotonic() < until:
            scan = query("getScanStatus")["scanStatus"]
            if not scan["scanning"] and scan["lastScan"] != prior_scan:
                break
            time.sleep(0.1)
        else:
            self.fail("Navidrome did not finish its isolated rescan")

        with closing(db.connect(home)) as conn:
            navidrome.sync(conn, navidrome.Client.from_home(home))
            keys = {row["nav_id"]: row["key"] for row in catalog.tracks(conn)}
        port = self.enterContext(_running_relay(home))
        token = _login(port)
        results = {}
        for album, nav_id in ids.items():
            status, _, results[album] = _get(port, keys[nav_id], nav_id, token)
            self.assertEqual(status, 200, results[album])

        self.assertEqual(results["Record 1"]["kind"], "word")
        self.assertEqual(results["Record 1"]["lines"], [{
            "start": 1000, "end": 4000, "text": "云 开\n天", "translation": "Clouds part",
            "words": [
                {"start": 1000, "end": 2000, "text": "云"},
                {"start": 2000, "end": 4000, "text": "开"},
            ],
        }])
        self.assertEqual(results["Record 2"]["kind"], "word")
        self.assertEqual(results["Record 2"]["lines"], [{
            "start": 1900, "end": 3900, "text": "Two words",
            "words": [
                {"start": 1900, "end": 2900, "text": "Two "},
                {"start": 2900, "end": 3900, "text": "words"},
            ],
        }])
        self.assertEqual(results["Record 3"]["kind"], "none")
        self.assertEqual(results["Record 3"]["lines"], [])
