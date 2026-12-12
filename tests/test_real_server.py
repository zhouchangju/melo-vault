"""Run against a disposable, loopback-only Navidrome when MELO_TEST_NAVIDROME is set."""

import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from http.cookiejar import CookieJar
from pathlib import Path
from threading import Thread

from tests.test_catalog import playlist, snapshot, song

_BINARY = os.environ.get("MELO_TEST_NAVIDROME")
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@contextmanager
def disposable_server(binary, root):
    music = root / "music"
    state = root / "state"
    for directory in (music, state):
        directory.mkdir(mode=0o700)
    for index, title in enumerate(("Lullaby", "Lullaby", "Melody"), 1):
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                f"sine=frequency={160 + index * 10}:duration=12",
                "-metadata", f"title={title}", "-metadata", "artist=Trial",
                "-metadata", f"album=Record {index}", "-c:a", "flac",
                str(music / f"{index}.flac"),
            ],
            check=True,
        )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    password = secrets.token_urlsafe(22)
    user = "integration"
    for filename, content in (
        ("secret", password),
        ("navidrome.json", json.dumps({"url": url, "username": user, "password_file": "secret"})),
    ):
        file = root / filename
        file.touch(mode=0o600, exist_ok=False)
        file.write_text(content, encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"], "HOME": str(root),
        "ND_ENABLEEXTERNALSERVICES": "false", "ND_ENABLEINSIGHTSCOLLECTOR": "false",
        "ND_ENABLESHARING": "false", "ND_SCANNER_SCHEDULE": "0",
    }
    with (root / "service.log").open("wb") as log:
        server = subprocess.Popen(
            [str(Path(binary).resolve()), "--address", "127.0.0.1", "--port", str(port),
             "--datafolder", str(state), "--musicfolder", str(music), "--loglevel", "error"],
            cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            until = time.monotonic() + 20
            while time.monotonic() < until and server.poll() is None:
                try:
                    with _LOCAL.open(url + "/ping", timeout=1) as req:
                        if req.status == 200 and (state / "navidrome.db").is_file():
                            break
                except (OSError, urllib.error.URLError):
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError("Isolated Navidrome did not start")
            first = urllib.request.Request(
                url + "/auth/createAdmin",
                data=json.dumps({"username": user, "password": password}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with _LOCAL.open(first, timeout=5) as req:
                if not json.load(req).get("token"):
                    raise AssertionError("Cannot initialize disposable account")

            def query(method, /, **params):
                salt = secrets.token_hex(10)
                auth = {"u": user, "s": salt, "t": hashlib.md5((password + salt).encode()).hexdigest(),
                        "v": "1.16.1", "c": "IndependentReader", "f": "json"}
                body = urllib.parse.urlencode({**auth, **params}, doseq=True).encode()
                with _LOCAL.open(url + "/rest/" + method, data=body, timeout=5) as response:
                    inner = json.load(response)["subsonic-response"]
                if inner["status"] != "ok":
                    raise AssertionError(f"Server rejected {method}")
                return inner

            until = time.monotonic() + 25
            while time.monotonic() < until:
                items = query("search3", query="")["searchResult3"].get("song", [])
                scan = query("getScanStatus")["scanStatus"]
                if len(items) == 3 and not scan["scanning"] and scan["count"] == len(items):
                    break
                time.sleep(0.2)
            else:
                raise AssertionError("Incomplete initial scan")
            yield query, {item["album"]: item["id"] for item in items}
        finally:
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


@unittest.skipUnless(_BINARY, "Set MELO_TEST_NAVIDROME to a Navidrome executable")
class LiveCatalogTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(shutil.which("ffmpeg"), "ffmpeg is required")
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.read, self.ids = self.enterContext(disposable_server(_BINARY, self.home))
        self.secret = (self.home / "secret").read_text()

    def command(self, *args, success=True):
        run = subprocess.run(
            [sys.executable, "-m", "melo_vault", "--home", str(self.home), "--json", *args],
            text=True, capture_output=True, timeout=30, check=False,
        )
        if self.secret in (run.stdout + run.stderr):
            self.fail("A credential reached command output")
        self.assertNotIn("Traceback", run.stderr)
        self.assertEqual(run.returncode == 0, success, msg=run.stderr)
        return json.loads(run.stdout) if success else None

    def test_offline_snapshot_to_real_playlist_and_manual_edit(self):
        data = snapshot(
            "recordings", playlists=[playlist("a", count=3)],
            songs=[song(mid, title=title, artists=["Trial"], album=album, lists=["a"])
                   for mid, title, album in [("one", "Lullaby", "Record 1"),
                                             ("two", "Lullaby", "Record 2"),
                                             ("absent", "Unmatched", "Other")]],
        )
        file = self.home / "fixture.json"
        file.write_text(json.dumps(data))
        self.command("import-qq", str(file))
        self.command("nav", "sync")
        stats = self.command("stats")
        self.assertEqual((stats["linked"], stats["qq_only"], stats["navidrome_only"]), (2, 1, 1))
        name = "今日 · 接力"
        publish = ("nav", "publish", name, "qq:two", "qq:absent", "qq:one")
        existing = self.read("getPlaylists")["playlists"].get("playlist", [])
        self.command(*publish)
        self.assertEqual(self.read("getPlaylists")["playlists"].get("playlist", []), existing)
        self.command(*publish, "--apply")
        self.command(*publish, "--apply")
        lists = self.read("getPlaylists")["playlists"]["playlist"]
        self.assertEqual(len(lists), len(existing) + 1)
        target = next(x for x in lists if name in x["name"])
        self.assertFalse(target.get("public"))
        pid = target["id"]

        def order():
            return [r["id"] for r in self.read("getPlaylist", id=pid)["playlist"]["entry"]]

        self.assertEqual(order(), [self.ids["Record 2"], self.ids["Record 1"]])
        self.command("nav", "publish", name, "qq:one", "--apply")
        self.assertEqual(order(), [self.ids["Record 1"]])
        self.read("updatePlaylist", playlistId=pid, songIdToAdd=self.ids["Record 3"])
        self.command(*publish, "--apply", success=False)
        self.assertEqual(order(), [self.ids["Record 1"], self.ids["Record 3"]])

    def test_stream_queue_and_feedback(self):
        from melo_vault import navidrome

        self.command("nav", "sync")
        tracks = self.command("catalog", "export")["tracks"]
        first, second = (self.ids[f"Record {i}"] for i in (1, 2))
        client = navidrome.Client.from_home(self.home)
        with client.stream(first, range_header="bytes=1200-1699") as res:
            self.assertEqual(res.status, 206)
            self.assertEqual(res.read(), (self.home / "music" / "1.flac").read_bytes()[1200:1700])
        with client.stream(first, range_header="bytes=9999999999-") as res:
            self.assertEqual(res.status, 416)
            self.assertEqual(res.headers["Content-Range"], f"bytes */{(self.home / 'music/1.flac').stat().st_size}")
        navidrome.save_queue(client, [first, second, first], 2, 3210)
        saved = self.read("getPlayQueueByIndex")["playQueueByIndex"]
        self.assertEqual([s["id"] for s in saved["entry"]], [first, second, first])
        self.assertEqual((saved["currentIndex"], saved["position"]), (2, 3210))
        self.read("star", id=first)
        self.read("setRating", id=first, rating=5)
        for state, position in [("starting", 0), ("playing", 7500), ("stopped", 7800)]:
            self.read("reportPlayback", mediaId=first, mediaType="song", state=state, positionMs=position)
        self.command("nav", "sync")
        updated = self.command("catalog", "export")["tracks"]
        self.assertEqual(len(tracks), len(updated))
        item = next(t for t in updated if t["nav_id"] == first)
        self.assertEqual((item["play_count"], item["rating"], item["starred"]), (1, 5, True))
        self.assertIsNotNone(item["last_played"])
        self.read("unstar", id=first)
        self.read("setRating", id=first, rating=0)
        self.command("nav", "sync")
        cleared = next(t for t in self.command("catalog", "export")["tracks"] if t["nav_id"] == first)
        self.assertFalse(cleared["starred"])
        self.assertFalse(cleared["rating"])

    def test_live_hand_off_and_real_audio_byte_ranges(self):
        from melo_vault import db, navidrome, relay

        password = secrets.token_urlsafe(18)
        secret = self.home / "listener.password"
        secret.touch(mode=0o600)
        secret.write_text(password)
        with closing(db.connect(self.home)) as conn:
            navidrome.sync(conn, navidrome.Client.from_home(self.home))
        clients = [
            urllib.request.build_opener(
                urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(CookieJar())
            )
            for _ in range(2)
        ]
        with relay.RelayServer(self.home, 0) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_port}"

            def api(index, path, body=None, *, status=200, headers=None):
                data = None if body is None else json.dumps(body).encode()
                request = urllib.request.Request(
                    origin + "/api/" + path, data=data,
                    headers={"Origin": origin, "Content-Type": "application/json", **(headers or {})},
                )
                try:
                    response = clients[index].open(request, timeout=8)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    self.assertEqual(response.status, status)
                    raw = response.read()
                    if response.headers.get_content_type() == "application/json":
                        self.assertNotIn(password.encode(), raw)
                        self.assertNotIn(self.secret.encode(), raw)
                        return json.loads(raw)
                    return raw

            try:
                api(0, "home", status=401)
                for device in range(2):
                    api(device, "login", {"password": password})
                tracks = api(0, "home")["items"]
                by_title = {item["album"]: item["key"] for item in tracks}
                first, second = by_title["Record 1"], by_title["Record 2"]
                request = "audio?" + urllib.parse.urlencode({"key": first})
                part = api(1, request, status=206, headers={"Range": "bytes=2048-2559"})
                self.assertEqual(part, (self.home / "music" / "1.flac").read_bytes()[2048:2560])
                api(0, request, status=416, headers={"Range": "bytes=999999999-"})
                options = {"device": "one", "label": "Mac", "playing": True, "repeat": "all", "shuffle": True}
                queue = [first, second, first]
                start = api(0, "transport", dict(options, action="load", index=2, keys=queue,
                                                position_ms=0, epoch=0))
                update = dict(options, action="update", index=2, position_ms=7130, epoch=start["epoch"], seq=1)
                api(0, "transport", update)
                claimed = api(1, "transport", {"device": "two", "label": "Phone", "action": "claim",
                                               "epoch": start["epoch"]})
                self.assertEqual((claimed["index"], claimed["position_ms"]), (2, 7130))
                self.assertEqual([s["key"] for s in claimed["items"]], queue)
                self.assertEqual((claimed["repeat"], claimed["shuffle"]), ("all", True))
                api(0, "transport", dict(update, seq=2, position_ms=8050), status=409)
                self.assertEqual(api(0, "state")["owner"], "two")
                self.assertEqual(self.read("getSong", id=self.ids["Record 1"])["song"].get("playCount", 0), 0)
                mobile = dict(update, device="two", label="Phone", epoch=claimed["epoch"])
                api(1, "transport", dict(mobile, position_ms=7990))
                api(1, "transport", dict(mobile, seq=2, index=1, position_ms=100))
                self.assertEqual(self.read("getSong", id=self.ids["Record 1"])["song"]["playCount"], 1)
                self.assertNotIn("entry", self.read("getPlayQueueByIndex")["playQueueByIndex"])
                api(1, "logout", {})
                api(1, request, status=401)
            finally:
                server.shutdown()
                thread.join(timeout=3)
