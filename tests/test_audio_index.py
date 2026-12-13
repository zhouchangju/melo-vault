import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from melo_vault import audio_index, catalog, db, nav_transport, relay
from tests import test_relay
from tests.test_catalog import snapshot, song

_AUDIO = b"fLaC-original-fixture"
_RECORDING = {
    "id": "original", "title": "Original", "artists": ["Artist"], "album": "Album",
    "duration": 12, "path": "Album/Song.flac",
}


class AudioIndexTest(unittest.TestCase):
    running = test_relay.RelayTest.running
    request = test_relay.RelayTest.request
    login = test_relay.RelayTest.login

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.config = {"url": "http://127.0.0.1:4533", "username": "index-fixture",
                       "password_file": "unused-fixture"}
        self.config_path = self.home / "navidrome.json"
        test_relay._private(self.config_path, json.dumps(self.config))
        test_relay._private(self.home / "listener.password", test_relay._PASSWORD)
        self.music = self.root / "music"
        self.file = self.music / _RECORDING["path"]
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(_AUDIO)
        self.index = self.home / "runtime" / "audio-index.json"
        account = nav_transport.configured_account(self.home)
        self.upstream = test_relay.Upstream()
        self.upstream.server_key = account.server_key
        self.upstream.username = account.username
        self.upstream.audio = _AUDIO
        self.enterContext(patch.object(relay.RelayServer, "_client", lambda _: self.upstream))
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, account.server_key, [_RECORDING])
            self.nav_key = catalog.tracks(conn, server_key=account.server_key)[0]["key"]
        self.server = self.enterContext(self.running())
        self.token = self.login()

    def cli(self, root=None):
        return subprocess.run(
            [sys.executable, "-m", "melo_vault.audio_index", "--home", str(self.home),
             "--music-dir", str(root or self.music)],
            capture_output=True, text=True, check=False,
        )

    def fetch_index(self, **options):
        status, headers, body = self.request("GET", "/api/cache-index", token=self.token, **options)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return body

    def test_cli_exact_paths_and_api_uses_current_playback_keys(self):
        self.assertEqual(self.request("GET", "/api/cache-index")[0], 401)
        empty = self.fetch_index()
        self.assertEqual(empty["items"], [])
        self.assertRegex(empty["scope"], r"^[a-f0-9]{64}$")

        for relative in ("direct.flac", "only-by-name.flac", "duplicate.flac", "foreign.flac"):
            (self.music / relative).write_bytes(_AUDIO)
        outside = self.root / "outside.flac"
        outside.write_bytes(_AUDIO)
        (self.music / "alias.flac").symlink_to(self.file)
        (self.music / "Alias").symlink_to(self.file.parent, target_is_directory=True)
        lookalike = self.root / "music-other"
        lookalike.mkdir()
        (lookalike / "other.flac").write_bytes(_AUDIO)
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": str(index), "title": f"Fixture {index}", "path": path}
                for index, path in enumerate([
                    str(self.music / "direct.flac"), "missing/only-by-name.flac", str(outside),
                    "../outside.flac", "Alias/Song.flac", "alias.flac", "Album/song.flac",
                    "duplicate.flac", str(self.music / "duplicate.flac"), str(lookalike / "other.flac"),
                ])
            ])
            catalog.sync_tracks(conn, "fixture-foreign", [
                {"id": "foreign", "title": "Foreign", "path": "foreign.flac"},
            ])
            qq = self.root / "qq.json"
            qq.write_text(json.dumps(snapshot(songs=[song("linked", title="Linked fixture")])))
            catalog.import_qq(conn, qq)

        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.index.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.file.read_bytes(), _AUDIO)
        self.assertEqual(set(self.fetch_index()["items"][0]), {
            "key", "nav_id", "sha256", "size", "title", "artists", "album", "duration", "playable",
        })
        self.assertCountEqual([row["nav_id"] for row in self.fetch_index()["items"]], ["0", "original"])

        with closing(db.connect(self.home)) as conn:
            catalog.set_match(conn, "confirm", "linked", self.nav_key)
        body = self.fetch_index()
        self.assertEqual(body["scope"], empty["scope"])
        rows = {item["key"]: item for item in body["items"] if item["nav_id"] == "original"}
        self.assertEqual(set(rows), {self.nav_key, "qq:linked"})
        expected_hash = hashlib.sha256(_AUDIO).hexdigest()
        for key, row in rows.items():
            self.assertTrue(row["playable"])
            self.assertEqual((row["sha256"], row["size"], row["duration"]), (expected_hash, len(_AUDIO), 12))
            url = "/api/audio?" + urlencode({"key": key, "nav_id": row["nav_id"]})
            self.assertEqual(self.request("GET", url, token=self.token)[2], _AUDIO)
        self.assertEqual(rows["qq:linked"]["title"], "Linked fixture")
        self.assertNotIn(str(self.music), json.dumps(body))

    def test_changed_deleted_rebound_and_private_metadata(self):
        self.assertEqual(self.cli().returncode, 0)
        old_row, = self.fetch_index()["items"]
        with patch.object(hashlib, "file_digest", side_effect=AssertionError("unchanged file rehashed")):
            self.assertEqual(audio_index.build(self.home, self.music), 1)
        original_stat = self.file.stat()
        self.file.write_bytes(b"x" * len(_AUDIO))
        os.utime(self.file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        self.assertEqual(self.fetch_index()["items"], [])
        self.assertEqual(self.cli().returncode, 0)
        self.assertNotEqual(self.fetch_index()["items"][0]["sha256"], old_row["sha256"])

        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                _RECORDING | {"id": "rebound"},
            ], complete=True)
        self.assertEqual(self.fetch_index()["items"], [])
        self.assertEqual(self.cli().returncode, 0)
        row, = self.fetch_index()["items"]
        self.assertEqual((row["key"], row["nav_id"]), (self.nav_key, "rebound"))

        self.index.chmod(0o644)
        self.assertEqual(self.fetch_index()["items"], [])
        self.index.chmod(0o600)
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                _RECORDING | {"id": "rebound", "missing": True},
            ])
        self.assertEqual(self.fetch_index()["items"], [])
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [_RECORDING | {"id": "rebound"}])
        self.assertEqual(len(self.fetch_index()["items"]), 1)
        self.file.unlink()
        self.assertEqual(self.fetch_index()["items"], [])
        self.file.symlink_to(self.root / "anything")
        self.assertEqual(self.fetch_index()["items"], [])
        self.assertEqual(self.cli().returncode, 0)
        self.assertEqual(self.fetch_index()["items"], [])

    def test_account_and_root_changes(self):
        self.assertEqual(self.cli().returncode, 0)
        old = self.fetch_index()
        link = self.root / "music-link"
        link.symlink_to(self.music, target_is_directory=True)
        self.assertNotEqual(self.cli(link).returncode, 0)
        self.assertEqual(self.fetch_index(), old)

        self.config_path.write_text(json.dumps(self.config | {"username": "other-fixture"}))
        account = nav_transport.configured_account(self.home)
        other_upstream = test_relay.Upstream()
        other_upstream.server_key = account.server_key
        other_upstream.username = account.username
        with patch.object(relay.RelayServer, "_client", lambda _: other_upstream), self.running() as other:
            token = self.login(server=other)
            status, _, body = self.request("GET", "/api/cache-index", token=token, server=other)
        self.assertEqual(status, 200)
        self.assertEqual(body["items"], [])
        self.assertNotEqual(body["scope"], old["scope"])
        self.assertEqual(self.fetch_index(), old)

    def test_serve_https_hosts_origin_and_static_resources(self):
        runtime = self.home / "runtime"
        runtime.mkdir(mode=0o700)
        test_relay._private(runtime / "private.url", "https://device.tailnet.ts.net:443/\n")
        web = self.root / "web"
        web.mkdir()
        expected_type = {
            "offline.js": "text/javascript", "sw.js": "text/javascript",
            "manifest.webmanifest": "application/manifest+json", "icon.svg": "image/svg+xml",
        }
        for name in expected_type:
            (web / name).write_bytes(b"fixture")
        with self.running() as server, patch.object(relay, "_WEB", web):
            hostname = "device.tailnet.ts.net"
            headers = {"Host": f"{hostname}:443", "Origin": f"https://{hostname}"}
            status, response, _ = self.request(
                "POST", "/api/login", headers=headers, server=server, data={"password": test_relay._PASSWORD},
            )
            self.assertEqual(status, 200)
            self.assertIn("; Secure", response["Set-Cookie"])
            cookie = response["Set-Cookie"].split(";", 1)[0]
            self.assertEqual(self.request(
                "GET", "/api/cache-index", token=cookie, headers={"Host": hostname}, server=server,
            )[0], 200)
            self.assertEqual(self.request(
                "GET", "/api/cache-index", token=cookie,
                headers=headers | {"Origin": f"https://{hostname}:443"}, server=server,
            )[0], 200)
            for bad in ({"Host": "example.ts.net"}, {"Host": f"{hostname}:4534"},
                        headers | {"Origin": "https://example.ts.net"},
                        headers | {"Origin": f"http://{hostname}"}):
                with self.subTest(headers=bad):
                    self.assertEqual(self.request("GET", "/api/cache-index", headers=bad, server=server)[0], 403)
            for name, mime in expected_type.items():
                status, response, raw = self.request("GET", f"/{name}", headers=headers, server=server)
                self.assertEqual((status, raw), (200, b"fixture"))
                self.assertTrue(response["Content-Type"].startswith(mime))
                self.assertEqual(response["Cache-Control"], "no-store")
                for rule in ("media-src 'self' blob:", "worker-src 'self'", "manifest-src 'self'"):
                    self.assertIn(rule, response["Content-Security-Policy"])
