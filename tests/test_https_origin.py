import json
import tempfile
import unittest
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlencode

from melo_vault import catalog, db, navidrome, relay
from tests.test_relay import _PASSWORD, Upstream, _private


class HTTPSOriginTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _private(self.home / "listener.password", _PASSWORD)
        _private(self.home / "navidrome.json", "synthetic-upstream")
        self.upstream = Upstream()
        self.enterContext(patch.object(navidrome.Client, "from_home", return_value=self.upstream))
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [{"id": "audio-a", "title": "Fixture"}])
            key = catalog.tracks(conn)[0]["key"]
        self.audio = "/api/audio?" + urlencode({"key": key})
        runtime = self.home / "runtime"
        runtime.mkdir()
        self.public_url = runtime / "public.url"
        _private(runtime / "private.url", "https://mac.private.ts.net/")

    @contextmanager
    def running(self):
        with relay.RelayServer(self.home, 0) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield server.server_port
            finally:
                server.shutdown()
                thread.join(timeout=2)

    def request(self, port, method, path, headers=(), data=None):
        with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
            conn.putrequest(method, path, skip_host=True)
            for name, value in headers:
                conn.putheader(name, value)
            if data is not None:
                data = json.dumps(data).encode()
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(len(data)))
            conn.endheaders(data)
            with conn.getresponse() as response:
                return response.status, response.headers, response.read()

    def login(self, port, host, origin):
        status, headers, _ = self.request(
            port, "POST", "/api/login", [("Host", host), ("Origin", origin)], {"password": _PASSWORD},
        )
        self.assertEqual(status, 200)
        return headers["Set-Cookie"]

    def test_external_host_needs_opt_in_and_ignores_forwarded_host(self):
        with self.running() as port:
            self.assertEqual(self.request(port, "GET", "/", [("Host", "music.example.com")])[0], 403)
        _private(self.public_url, "https://music.example.com\n")
        with self.running() as port:
            for host in (None, "other.example.com", "music.example.com:444", f"music.example.com:{port}"):
                with self.subTest(host=host):
                    headers = [("X-Forwarded-Host", "music.example.com"),
                               ("Forwarded", "host=music.example.com;proto=https")]
                    if host is not None:
                        headers.append(("Host", host))
                    self.assertEqual(self.request(port, "GET", "/", headers)[0], 403)
            good = [("Host", "music.example.com")]
            self.assertEqual(self.request(port, "GET", "/", good + good)[0], 403)
            self.assertEqual(self.request(port, "GET", "/", good + [("X-Forwarded-Host", "other.example.com")])[0], 200)

    def test_invalid_config_refuses_to_start(self):
        for value in (
            "", "http://music.example.com", "https://localhost", "https://music.localhost",
            "https://127.0.0.1", "https://127.1", "https://0x7f000001", "https://[::1]",
            "https://*.example.com", "https://user:pass@music.example.com", "https://music.example.com/path",
            "https://music.example.com:", "https://music.example.com:444", "https://music.example.com?",
            "https://music.example.com#", "https://music.example.com\\", "https://music.example.com\r",
            "\thttps://music.example.com", "https://music.example.com\n\n", "https://music.exa\tmple.com",
            "https://music.example.com\nhttps://other.example.com", "https://music..example.com",
        ):
            with self.subTest(value=value):
                _private(self.public_url, value)
                with self.assertRaises(ValueError), relay.RelayServer(self.home, 0):
                    pass
        _private(self.public_url, "https://music.example.com")
        for mode in (0o644, 0o400):
            with self.subTest(mode=mode):
                self.public_url.chmod(mode)
                with self.assertRaises(ValueError), relay.RelayServer(self.home, 0):
                    pass
        self.public_url.unlink()
        self.public_url.symlink_to(self.home / "missing.url")
        with self.assertRaises(ValueError), relay.RelayServer(self.home, 0):
            pass

    def test_post_requires_exact_https_origin(self):
        _private(self.public_url, "https://music.example.com:443/")
        with self.running() as port:
            host = [("Host", "music.example.com:443")]
            for origins in (
                (), ("null",), ("http://music.example.com",), ("https://music.example.com:444",),
                ("https://music.example.com/",), ("https://other.example.com",),
                ("https://mac.private.ts.net",), ("https://music.example.com", "https://music.example.com"),
            ):
                with self.subTest(origins=origins):
                    headers = host + [("Origin", value) for value in origins]
                    self.assertEqual(self.request(port, "POST", "/api/login", headers, {"password": _PASSWORD})[0], 403)
            self.login(port, "music.example.com:443", "https://music.example.com")
            self.login(port, "music.example.com", "https://music.example.com:443")

    def test_https_cookie_and_audio_are_bound_to_the_external_origin(self):
        _private(self.public_url, "https://music.example.com")
        with self.running() as port:
            public = [("Host", "music.example.com:443")]
            local = [("Host", f"127.0.0.1:{port}")]
            private = [("Host", "mac.private.ts.net")]
            cookie = self.login(port, "music.example.com", "https://music.example.com")
            for flag in ("Secure", "HttpOnly", "SameSite=Strict"):
                self.assertIn(flag, cookie.split("; ")[1:])
            self.assertNotIn("Domain=", cookie)
            external_session = [("Cookie", cookie.split(";", 1)[0])]
            local_cookie = self.login(port, f"127.0.0.1:{port}", f"http://127.0.0.1:{port}")
            private_cookie = self.login(port, "mac.private.ts.net", "https://mac.private.ts.net")
            for headers in (local, private):
                self.assertEqual(self.request(port, "GET", "/api/state", headers + external_session)[0], 401)
            ranged = public + [("Range", "bytes=2-4")]
            for method in ("GET", "HEAD"):
                self.assertEqual(self.request(port, method, self.audio, ranged)[0], 401)
            for other_cookie in (local_cookie, private_cookie):
                headers = ranged + [("Cookie", other_cookie.split(";", 1)[0])]
                self.assertEqual(self.request(port, "GET", self.audio, headers)[0], 401)
            self.assertEqual(self.upstream.streams, [])
            status, headers, body = self.request(port, "GET", self.audio, ranged + external_session)
            self.assertEqual((status, headers["Content-Range"], body), (206, "bytes 2-4/10", b"234"))
