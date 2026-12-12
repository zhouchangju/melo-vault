"""Exercise the packaged WASI plugin on disposable Navidrome and audio."""

import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from melo_vault import db, listening, navidrome
from tests.test_listening import STORAGE
from tests.test_real_server import _LOCAL

_BINARY = os.environ.get("MELO_TEST_NAVIDROME")
_PACKAGE = Path(__file__).resolve().parents[1] / "plugin/target/melo-listening.ndp"


@unittest.skipUnless(_BINARY, "Set MELO_TEST_NAVIDROME to a Navidrome executable")
class LiveListeningTest(unittest.TestCase):
    def test_collect_all_playback_callbacks_for_one_account(self):
        self.assertTrue(_PACKAGE.is_file(), "Build the artifact with python3 plugin/package.py")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        music = root / "music"
        music.mkdir(mode=0o700)
        for index in range(1, 4):
            subprocess.run(
                ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                 f"sine=frequency={200 + index}:duration=12", "-metadata", "artist=Trial",
                 "-metadata", f"title=Record {index}", str(music / f"{index}.flac")],
                check=True,
            )
        plugin_dir = (root / STORAGE).parents[1]
        plugin_dir.mkdir(parents=True, mode=0o700)
        shutil.copyfile(_PACKAGE, plugin_dir / _PACKAGE.name)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        password = secrets.token_urlsafe(22)
        url = f"http://127.0.0.1:{port}"
        username = "integration"
        config_file = root / "server.toml"
        config_file.write_text(
            f'Address = "127.0.0.1"\nPort = {port}\nDataFolder = "runtime/data"\n'
            'MusicFolder = "music"\nEnableExternalServices = false\n'
            'EnableInsightsCollector = false\nLogLevel = "error"\n'
            '[Scanner]\nSchedule = "0"\n[Plugins]\nEnabled = true\n'
        )
        log = self.enterContext((root / "service.log").open("wb"))
        process = subprocess.Popen(
            [str(Path(_BINARY).resolve()), "--configfile", str(config_file)],
            cwd=root, env={"PATH": os.environ["PATH"], "HOME": str(root)},
            stdout=log, stderr=subprocess.STDOUT, umask=0o077,
        )

        def stop():
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

        self.addCleanup(stop)
        until = time.monotonic() + 20
        while process.poll() is None and time.monotonic() < until:
            try:
                with _LOCAL.open(url + "/ping", timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.1)
        else:
            self.fail("Isolated Navidrome did not start")
        client = navidrome.Client(url, username, password)

        def native(path, method, data=None, token=None):
            headers = {"Content-Type": "application/json"}
            if token:
                headers["X-ND-Authorization"] = "Bearer " + token
            request = urllib.request.Request(
                url + path, method=method, headers=headers,
                data=json.dumps(data).encode() if data is not None else None,
            )
            try:
                response = _LOCAL.open(request, timeout=10)
            except urllib.error.HTTPError as exc:
                self.fail(f"Disposable Navidrome rejected {method} {path}: {exc.code}")
            with response:
                self.assertIn(response.status, (200, 201))
                body = response.read()
                return json.loads(body) if body else None

        token = native("/auth/createAdmin", "POST", {
            "username": client.username, "password": password,
        })["token"]
        native("/api/plugin/rescan", "POST", token=token)
        users = native("/api/user", "GET", token=token)
        user_id = next(user["id"] for user in users if user["userName"] == username)
        enabled = native("/api/plugin/melo-listening", "PUT", {
            "config": json.dumps({"username": client.username}),
            "users": json.dumps([user_id]), "enabled": True,
        }, token)
        self.assertTrue(enabled["enabled"])

        until = time.monotonic() + 20
        while time.monotonic() < until:
            songs = client.call("search3", query="")["searchResult3"].get("song", [])
            if len(songs) == 3:
                break
            time.sleep(0.2)
        else:
            self.fail("Incomplete initial scan")
        ids = {song["title"]: song["id"] for song in songs}

        other_password = secrets.token_urlsafe(22)
        native("/api/user", "POST", {
            "userName": "other", "name": "Other", "password": other_password,
        }, token)
        other = navidrome.Client(url, "other", other_password)
        other.call("reportPlayback", mediaId=ids["Record 3"], mediaType="song",
                   state="starting", positionMs=0)

        for index, finish_position in ((1, 2200), (2, 7800)):
            for state, position in (("starting", 0), ("playing", 1000), ("stopped", finish_position)):
                client.call("reportPlayback", mediaId=ids[f"Record {index}"], mediaType="song",
                     state=state, positionMs=position)

        storage = root / STORAGE
        expected_kinds = {"now_playing", "scrobble", "playback_report"}
        files, events = [], []
        until = time.monotonic() + 12
        while time.monotonic() < until:
            files = sorted(storage.glob("events-*.jsonl"))
            events = [
                json.loads(line) for file in files for line in file.read_bytes().split(b"\n")[:-1]
                if line.strip()
            ]
            if (expected_kinds <= {event["kind"] for event in events}
                    and sum(event["state"] == "stopped" for event in events) >= 2):
                break
            time.sleep(0.1)
        self.assertEqual({event["kind"] for event in events}, expected_kinds,
                         (root / "service.log").read_text())
        self.assertEqual({event["username"] for event in events}, {client.username})
        self.assertEqual({event["nav_id"] for event in events}, {ids["Record 1"], ids["Record 2"]})
        for event in events:
            self.assertEqual(set(event), {
                "version", "username", "nav_id", "kind", "timestamp_ms", "duration_ms",
                "position_ms", "state", "player_id",
            })

        with closing(db.connect(root)) as conn:
            result = listening.ingest(conn, root, client.server_key, client.username)
            self.assertGreaterEqual(result["imported"], 8)
            self.assertEqual(result["skipped"], 0)
            self.assertEqual(listening.ingest(conn, root, client.server_key, client.username)["imported"], 0)
            summary = listening.stats(conn, client.server_key)
            self.assertEqual((summary["tracks"], summary["plays"], summary["early_stops"]), (2, 1, 1))
