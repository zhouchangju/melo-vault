"""Exercise the relay over loopback HTTP with disposable catalogs and an upstream stub."""

import argparse
import hashlib
import io
import json
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier, Thread
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode

import melo_vault
from melo_vault import catalog, db, mixes, relay
from tests.test_catalog import snapshot, song

_PASSWORD = "listener-fixture"
_BACKEND_PASSWORD = "upstream-password-fixture"
_BYTES = b"0123456789"


class Upstream:
    server_key = "own-server"
    username = "listener"
    fail = False
    bad_range = False
    audio = _BYTES
    content_type = "audio/flac"

    def __init__(self):
        self.calls = []
        self.streams = []
        self.responses = []

    def call(self, method, **params):
        if self.fail:
            raise OSError(f"upstream: {_BACKEND_PASSWORD}")
        self.calls.append((method, params))
        return {"status": "ok"}

    def stream(self, nav_id, range_header=None):
        self.streams.append((nav_id, range_header))
        if self.fail:
            raise OSError(f"upstream: {_BACKEND_PASSWORD}")
        headers = {"Content-Type": self.content_type}
        size = len(self.audio)
        if range_header:
            first, last = range_header.removeprefix("bytes=").split("-")
            start = int(first) if first else max(0, size - int(last))
            end = min(int(last), size - 1) if first and last else size - 1
            if start >= size:
                raise HTTPError("", 416, "", {"Content-Range": f"bytes */{size}"}, io.BytesIO())
            data = self.audio[start:end + 1]
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            if self.bad_range:
                headers["Content-Range"] = "bytes 1-3/10"
        else:
            data = self.audio
        headers["Content-Length"] = str(len(data))
        response = io.BytesIO(data)
        response.status = 206 if range_header else 200
        response.headers = headers
        self.responses.append(response)
        return response


def _private(path, contents):
    path.touch(mode=0o600)
    path.write_text(contents, encoding="utf-8")


def _feedback(conn, key, action, *, scene, note, days, server_key):
    with db.transaction(conn):
        conn.execute("CREATE TABLE IF NOT EXISTS fixture_feedback (key, action, scene, note, days)")
        conn.execute("INSERT INTO fixture_feedback VALUES (?, ?, ?, ?, ?)", (key, action, scene, note, days))


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _private(self.home / "listener.password", _PASSWORD + "\n")
        _private(self.home / "navidrome.json", _BACKEND_PASSWORD)
        self.upstream = Upstream()
        self.syncs = []
        self.ingests = []
        self.specs = []
        fixtures = {
            "navidrome": SimpleNamespace(
                Client=SimpleNamespace(from_home=lambda home: self.upstream),
                sync=lambda conn, client: self._sync(client),
            ),
            "listening": SimpleNamespace(
                catch_up=lambda conn, home, client: None,
                ingest=lambda conn, home, server_key, username: self.ingests.append((home, server_key, username)),
            ),
            "mixes": SimpleNamespace(
                names=lambda conn: ["夜间"],
                parse=lambda conn, text, *, tracks: {"scene": text},
                load=lambda conn, name: {"scene": name},
                generate=self._generate,
                feedback=_feedback,
            ),
        }
        for name, fixture in fixtures.items():
            self.enterContext(patch.object(melo_vault, name, fixture, create=True))
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": "audio-a", "title": "公开曲目 A", "duration": 10, "path": "/private/file-a"},
                {"id": "audio-b", "title": "公开曲目 B", "duration": 20},
                {"id": "audio-c", "title": "已下架", "missing": True},
            ])
            catalog.sync_tracks(conn, "other-server", [
                {"id": "foreign-id", "title": "另一账号的曲目", "path": "/private/foreign"},
            ])
            qq_file = self.home / "fixture-qq.json"
            qq_file.write_text(json.dumps(snapshot(songs=[song("only-qq", title="QQ 回忆")])))
            catalog.import_qq(conn, qq_file)
            self.keys = {item["nav_id"]: item["key"] for item in catalog.tracks(conn)}
        self.server = self.enterContext(self.running())
        self.host = f"127.0.0.1:{self.server.server_port}"
        self.origin = f"http://{self.host}"

    def _sync(self, client):
        if self.upstream.fail:
            raise ValueError(_BACKEND_PASSWORD)
        self.syncs.append(client.username)

    def _generate(self, conn, spec, *, tracks, server_key):
        self.specs.append(spec)
        return {
            "spec": spec,
            "warnings": ["缺少音源"],
            "items": [
                track | {"playable": True, "reasons": ["偏好匹配"]}
                for track in tracks
            ],
        }

    @contextmanager
    def running(self):
        with relay.RelayServer(self.home, 0) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                yield server
            finally:
                server.shutdown()
                thread.join(timeout=2)

    def request(self, method, path, *, data=None, token=None, headers=None, server=None):
        server = server or self.server
        port = server.server_port
        request_headers = {}
        if data is not None:
            request_headers.update({"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"})
        if token:
            request_headers["Cookie"] = token
        request_headers.update(headers or {})
        raw = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
        with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
            conn.request(method, path, body=raw, headers=request_headers)
            with conn.getresponse() as response:
                body = response.read()
                if body and "application/json" in response.headers.get("Content-Type", ""):
                    body = json.loads(body)
                return response.status, response.headers, body

    def login(self, *, password=_PASSWORD, **options):
        status, headers, body = self.request("POST", "/api/login", data={"password": password}, **options)
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        return headers["Set-Cookie"].split(";", 1)[0]

    def transport(self, token, action, *, device="phone", epoch=0, server=None, **fields):
        request = {"action": action, "device": device, "label": device, "epoch": epoch}
        if action in ("load", "reorder"):
            request |= {"keys": [self.keys["audio-a"]]}
        if action in ("load", "update"):
            request |= {"index": 0, "position_ms": 0, "playing": True, "repeat": "off", "shuffle": False}
        if action in ("update", "reorder"):
            request["seq"] = 1
        return self.request("POST", "/api/transport", token=token, server=server, data=request | fields)

    def audio_path(self, nav_id):
        return "/api/audio?" + urlencode({"key": self.keys[nav_id]})

    def public_headers(self):
        runtime = self.home / "runtime"
        runtime.mkdir(mode=0o700)
        _private(runtime / "public.url", "https://relay.example.test\n")
        return {"Host": "relay.example.test", "Origin": "https://relay.example.test"}

    def rotate_password(self, *flags):
        return subprocess.run(
            [sys.executable, "-m", "melo_vault", "--home", str(self.home), *flags, "relay", "rotate-password"],
            capture_output=True, text=True, timeout=10,
        )

    def test_session_survives_restart_and_logout_revokes_it(self):
        headers = self.public_headers()
        with self.running() as server:
            token = self.login(headers=headers, server=server)
        with self.running() as server:
            self.assertEqual(self.request("GET", "/api/home", token=token, headers=headers, server=server)[0], 200)
            status, response, _ = self.request(
                "POST", "/api/logout", data={}, token=token, headers=headers, server=server,
            )
            self.assertEqual(status, 200)
            self.assertIn("Max-Age=0", response["Set-Cookie"])
        with self.running() as server:
            self.assertEqual(self.request("GET", "/api/home", token=token, headers=headers, server=server)[0], 401)

    def test_session_is_rejected_by_another_account_on_the_same_host(self):
        headers = self.public_headers()
        with self.running() as server:
            token = self.login(headers=headers, server=server)
        other = Upstream()
        other.username = "other-user"
        with patch.object(melo_vault.navidrome.Client, "from_home", return_value=other), self.running() as server:
            self.assertEqual(self.request("GET", "/api/home", token=token, headers=headers, server=server)[0], 401)
            self.login(headers=headers, server=server)

    def test_login_and_home_set_persistent_cookie_and_store_only_its_digest(self):
        headers = self.public_headers()
        with self.running() as server:
            status, login, _ = self.request(
                "POST", "/api/login", data={"password": _PASSWORD}, headers=headers, server=server,
            )
            self.assertEqual(status, 200)
            token = login["Set-Cookie"].split(";", 1)[0]
            raw_token = token.split("=", 1)[1]
            status, home, _ = self.request("GET", "/api/home", token=token, headers=headers, server=server)
            self.assertEqual(status, 200)
            self.assertEqual(home.get("X-Melo-Telemetry-Scope"), server.account)
            for response in (login, home):
                self.assertEqual(response["Set-Cookie"].split("; ", 1)[0], token)
                self.assertTrue(
                    {"Max-Age=34560000", "HttpOnly", "SameSite=Strict", "Secure"}
                    .issubset(response["Set-Cookie"].split("; "))
                )
            status, state_headers, _ = self.request("GET", "/api/state", token=token, headers=headers, server=server)
            self.assertEqual(status, 200)
            self.assertIsNone(state_headers.get("Set-Cookie"))
        with closing(db.connect(self.home)) as conn:
            rows = conn.execute("SELECT * FROM relay_session").fetchall()
            self.assertEqual([row["token_hash"] for row in rows], [hashlib.sha256(raw_token.encode()).hexdigest()])
            self.assertNotIn(raw_token, repr([tuple(row) for row in rows]))
            self.assertNotIn(_PASSWORD, repr([tuple(row) for row in rows]))

    def test_second_relay_refresh_after_rotation_preserves_new_sessions(self):
        headers = self.public_headers()
        with self.running() as first, self.running() as second:
            old_token = self.login(headers=headers, server=first)
            result = self.rotate_password()
            self.assertEqual(result.returncode, 0, result.stderr)
            password = (self.home / "listener.password").read_text().strip()
            new_token = self.login(password=password, headers=headers, server=first)
            self.assertEqual(self.request("GET", "/api/state", token=old_token, headers=headers, server=second)[0], 401)
            self.assertEqual(self.request("GET", "/api/state", token=new_token, headers=headers, server=first)[0], 200)
            self.assertEqual(self.request("GET", "/api/state", token=new_token, headers=headers, server=second)[0], 200)

    def test_rotate_password_succeeds_even_when_database_is_locked(self):
        old_token = self.login()
        with closing(db.connect(self.home)) as lock_conn:
            lock_conn.execute("BEGIN IMMEDIATE")
            try:
                args = argparse.Namespace(home=self.home)
                with closing(db.connect(self.home)) as busy_conn:
                    busy_conn.execute("PRAGMA busy_timeout = 10")
                    self.assertEqual(relay._rotate_password(args, busy_conn), {"rotated": True})
            finally:
                lock_conn.rollback()
        new_password = (self.home / "listener.password").read_text().strip()
        self.assertNotEqual(new_password, _PASSWORD)
        self.assertEqual(self.request("GET", "/api/state", token=old_token)[0], 401)
        self.assertEqual(self.request("GET", "/api/state", token=self.login(password=new_password))[0], 200)

    def test_home_does_not_renew_a_concurrently_revoked_session(self):
        token = self.login()
        original_home = relay.RelayHandler._home

        def home_after_logout(handler, conn, body):
            result = original_home(handler, conn, body)
            self.assertEqual(self.request("POST", "/api/logout", data={}, token=token)[0], 200)
            return result

        with patch.object(relay.RelayHandler, "_home", home_after_logout):
            status, headers, _ = self.request("GET", "/api/home", token=token)
        self.assertEqual(status, 401)
        self.assertIsNone(headers.get("Set-Cookie"))

    def test_rotate_password_via_cli_revokes_sessions_and_keeps_password_private(self):
        headers = self.public_headers()
        password_file = self.home / "listener.password"
        with self.running() as server:
            old_token = self.login(headers=headers, server=server)
            with password_file.open() as old_file:
                result = self.rotate_password("--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {"rotated": True})
                self.assertEqual(old_file.read().strip(), _PASSWORD)
            password = password_file.read_text().strip()
            self.assertNotEqual(password, _PASSWORD)
            self.assertEqual(stat.S_IMODE(password_file.stat().st_mode), 0o600)
            self.assertEqual(self.request("GET", "/api/home", token=old_token, headers=headers, server=server)[0], 401)
            new_token = self.login(password=password, headers=headers, server=server)
        with self.running() as server:
            self.assertEqual(self.request("GET", "/api/home", token=old_token, headers=headers, server=server)[0], 401)
            self.assertEqual(self.request("GET", "/api/home", token=new_token, headers=headers, server=server)[0], 200)
        rendered = self.rotate_password()
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertEqual(rendered.stdout.strip(), "已重新生成听众口令，所有旧登录会话已失效")
        for output in (result.stdout, result.stderr, rendered.stdout, rendered.stderr):
            for secret in (_PASSWORD, password, password_file.read_text().strip()):
                self.assertNotIn(secret, output)

    def test_rotate_password_rejects_a_directory(self):
        password_file = self.home / "listener.password"
        password_file.unlink()
        password_file.mkdir()
        result = self.rotate_password()
        self.assertEqual(result.returncode, 1)
        self.assertIn("听众口令路径不能是目录", result.stderr)
        self.assertTrue(password_file.is_dir())

    def test_session_limit_evicts_least_recently_used_session(self):
        first = self.login()
        second = self.login()
        self.assertEqual(self.request("GET", "/api/home", token=first)[0], 200)
        rest = [self.login() for _ in range(127)]
        self.assertEqual(self.request("GET", "/api/state", token=second)[0], 401)
        self.assertEqual(self.request("GET", "/api/state", token=first)[0], 200)
        for token in rest:
            self.assertEqual(self.request("GET", "/api/state", token=token)[0], 200)
        with closing(db.connect(self.home)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM relay_session").fetchone()[0], 128)

    def test_running_relay_revokes_sessions_when_password_changes(self):
        tokens = [self.login(), self.login()]
        replacement = self.home / "next.password"
        password_file = self.home / "listener.password"
        _private(replacement, "replacement-password")
        replacement.replace(password_file)

        attempts = [
            ("GET", "/api/state", {"token": tokens[0]}),
            ("HEAD", self.audio_path("audio-a"), {"token": tokens[1]}),
            ("POST", "/api/login", {"data": {"password": _PASSWORD}}),
            ("POST", "/api/login", {"data": {"password": "replacement-password"}}),
        ]
        barrier = Barrier(len(attempts))

        def request(attempt):
            method, path, fields = attempt
            barrier.wait(timeout=2)
            return self.request(method, path, **fields)

        with ThreadPoolExecutor(max_workers=len(attempts)) as pool:
            responses = list(pool.map(request, attempts))
        self.assertEqual([status for status, _, _ in responses], [401, 401, 401, 200])
        new_token = responses[-1][1]["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(self.request("GET", "/api/state", token=new_token)[0], 200)

    def test_missing_or_unsafe_password_does_not_revive_sessions(self):
        password_file = self.home / "listener.password"
        for invalid in ("missing", "public", "symlink", "empty"):
            with self.subTest(invalid=invalid):
                password_file.unlink(missing_ok=True)
                _private(password_file, _PASSWORD)
                token = self.login()
                if invalid == "public":
                    password_file.chmod(0o644)
                elif invalid == "empty":
                    password_file.write_text("")
                else:
                    password_file.unlink()
                    if invalid == "symlink":
                        target = self.home / "unsafe-target"
                        _private(target, _PASSWORD)
                        password_file.symlink_to(target)
                self.assertEqual(self.request("GET", "/api/state", token=token)[0], 401)
                self.assertEqual(self.request("POST", "/api/login", data={"password": _PASSWORD})[0], 401)
                password_file.unlink(missing_ok=True)
                _private(password_file, _PASSWORD)
                self.assertEqual(self.request("GET", "/api/state", token=token)[0], 401)
                self.assertEqual(self.request("GET", "/api/state", token=self.login())[0], 200)

    def test_password_file_replacement_revokes_even_with_same_contents(self):
        token = self.login()
        replacement = self.home / "next.password"
        _private(replacement, _PASSWORD + "\n")
        replacement.replace(self.home / "listener.password")
        self.assertEqual(self.request("GET", "/api/state", token=token)[0], 401)
        self.assertEqual(self.request("GET", "/api/state", token=self.login())[0], 200)

    def test_nav_key_follows_its_recording_across_qq_link_changes(self):
        token = self.login()
        original = self.keys["audio-a"]
        self.assertEqual(self.transport(token, "load")[0], 200)
        with closing(db.connect(self.home)) as conn:
            catalog.set_match(conn, "confirm", "only-qq", original)
        status, _, claimed = self.transport(token, "claim", device="tablet", epoch=1)
        self.assertEqual(status, 200)
        self.assertEqual(claimed["items"][0]["key"], original)
        self.assertEqual(self.request("GET", self.audio_path("audio-a"), token=token)[0], 200)
        self.assertEqual(self.upstream.streams[-1][0], "audio-a")
        _, _, home = self.request("GET", "/api/home", token=token)
        self.assertEqual([item["key"] for item in home["items"] if item["nav_id"] == "audio-a"], ["qq:only-qq"])

        self.assertEqual(self.transport(token, "load", epoch=2, keys=["qq:only-qq"])[0], 200)
        with closing(db.connect(self.home)) as conn:
            catalog.set_match(conn, "unlink", "only-qq", original)
        self.assertEqual(self.transport(token, "claim", epoch=3)[0], 422)
        self.assertEqual(self.request("GET", self.audio_path("audio-a"), token=token)[0], 200)
        with closing(db.connect(self.home)) as conn:
            catalog.set_match(conn, "confirm", "only-qq", self.keys["audio-b"])
        self.assertEqual(self.transport(token, "claim", epoch=3)[0], 422)
        self.assertEqual(self.transport(token, "update", epoch=3)[0], 422)
        self.assertEqual(self.transport(token, "reorder", epoch=3, index=0, shuffle=True, keys=["qq:only-qq"])[0], 422)
        audio = "/api/audio?" + urlencode({"key": "qq:only-qq", "nav_id": "audio-a"})
        self.assertEqual(self.request("GET", audio, token=token)[0], 404)
        self.assertEqual(self.request("GET", self.audio_path("audio-a"), token=token)[0], 200)
        self.assertEqual(self.upstream.streams[-1][0], "audio-a")

    def test_reorder_keeps_playback_occurrence_and_rejects_queue_edits(self):
        token = self.login()
        a, b = self.keys["audio-a"], self.keys["audio-b"]
        keys = [a, b, a, b, a]
        self.assertEqual(self.transport(token, "load", keys=keys, index=1)[0], 200)
        self.assertEqual(self.transport(token, "update", epoch=1, index=1, position_ms=500)[0], 200)
        changes = {"keys": [a, b, b, a, a], "index": 1, "seq": 2, "shuffle": True, "epoch": 1}
        for invalid in (
            {"device": "tablet"}, {"epoch": 0}, {"seq": 1}, {"index": 2},
            {"keys": [b, b, b, a, a]}, {"keys": [a, a, b, b, a]}, {"keys": [a, b, a, a, a]},
        ):
            status, _, _ = self.transport(token, "reorder", **(changes | invalid))
            self.assertEqual(status, 409, invalid)
        status, _, state = self.transport(token, "reorder", **changes)
        self.assertEqual(status, 200)
        self.assertEqual((state["epoch"], state["index"], state["position_ms"], state["playing"]), (1, 1, 500, True))
        self.assertTrue(state["shuffle"])
        self.assertEqual([item["key"] for item in state["items"]], changes["keys"])
        self.assertEqual(self.transport(token, "reorder", **changes)[0], 409)
        self.assertEqual(self.transport(
            token, "update", epoch=1, seq=3, index=1, position_ms=20000, playing=False, ended=True,
        )[0], 200)
        self.assertEqual(self.transport(token, "update", epoch=1, seq=4, index=2)[0], 200)
        events = [(params["mediaId"], params["state"], params["positionMs"]) for _, params in self.upstream.calls]
        self.assertEqual(events, [
            ("audio-b", "starting", 500), ("audio-b", "playing", 500),
            ("audio-b", "stopped", 20000), ("audio-b", "starting", 0), ("audio-b", "playing", 0),
        ])

    def test_unshuffle_after_handoff_only_restores_unplayed_occurrences(self):
        token = self.login()
        a, b = self.keys["audio-a"], self.keys["audio-b"]
        original = [a, b, a, b, a]
        shuffled = [a, a, b, a, b]
        self.assertEqual(self.transport(token, "load", keys=original)[0], 200)
        self.assertEqual(self.transport(token, "reorder", epoch=1, index=0, keys=shuffled, shuffle=True)[0], 200)
        self.assertEqual(self.transport(
            token, "update", epoch=1, seq=2, index=1, position_ms=1234, shuffle=True,
        )[0], 200)
        self.assertEqual(self.transport(token, "claim", epoch=1, device="tablet")[0], 200)
        reports = list(self.upstream.calls)
        change = {"epoch": 2, "device": "tablet", "index": 1, "shuffle": False}
        self.assertEqual(self.transport(token, "reorder", keys=[a, a, b, b], **change)[0], 409)
        status, _, state = self.transport(token, "reorder", keys=shuffled, **change)
        self.assertEqual(status, 200)
        self.assertEqual([item["key"] for item in state["items"]], [a, a, b, b, a])
        self.assertEqual((state["epoch"], state["index"], state["position_ms"], state["playing"]), (2, 1, 1234, True))
        self.assertFalse(state["shuffle"])
        self.assertEqual(self.upstream.calls, reports)

    def test_shuffled_load_validates_original_order_and_accepts_legacy_queues(self):
        token = self.login()
        a, b = self.keys["audio-a"], self.keys["audio-b"]
        shuffled = [b, b, a, a]
        for invalid in ([a, a, b], [a, a, a, b], [a, None, b, a], "bad"):
            self.assertEqual(self.transport(
                token, "load", keys=shuffled, shuffle=True, source_order=invalid,
            )[0], 400)
        self.assertEqual(self.transport(
            token, "load", keys=shuffled, shuffle=True, source_order=[a, b, a, b],
        )[0], 200)
        _, _, state = self.transport(token, "reorder", epoch=1, index=0, keys=shuffled, shuffle=False)
        self.assertEqual([item["key"] for item in state["items"]], [b, a, a, b])
        self.assertEqual(self.transport(token, "load", epoch=1, keys=shuffled, shuffle=True)[0], 200)
        _, _, state = self.transport(token, "reorder", epoch=2, index=0, keys=shuffled, shuffle=False)
        self.assertEqual([item["key"] for item in state["items"]], shuffled)

    def test_exact_recording_rebind_keeps_queue_and_playback_occurrence(self):
        token = self.login()
        a, b = self.keys["audio-a"], self.keys["audio-b"]
        original = [
            {"id": "audio-a", "title": "公开曲目 A", "artists": ["甲"], "album": "甲的专辑"},
            {"id": "audio-b", "title": "公开曲目 B", "artists": ["乙"], "album": "乙的专辑"},
        ]
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, original)
            catalog.set_match(conn, "confirm", "only-qq", a)
        keys = ["qq:only-qq", b, a]
        self.assertEqual(self.transport(token, "load", keys=keys)[0], 200)
        self.assertEqual(self.transport(token, "update", epoch=1, position_ms=500)[0], 200)
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                row | {"id": row["id"] + "-new"} for row in original
            ], complete=True)

        stale_audio = "/api/audio?" + urlencode({"key": keys[0], "nav_id": "audio-a"})
        self.assertEqual(self.request("GET", stale_audio, token=token)[0], 200)
        self.assertEqual(self.upstream.streams[-1][0], "audio-a-new")
        status, _, state = self.transport(token, "claim", device="tablet", epoch=1)
        self.assertEqual((status, state["epoch"], state["position_ms"]), (200, 2, 500))
        self.assertEqual([item["key"] for item in state["items"]], keys)
        self.assertEqual([item["nav_id"] for item in state["items"]], ["audio-a-new", "audio-b-new", "audio-a-new"])
        self.assertEqual(self.transport(token, "update", epoch=1, seq=2, position_ms=300)[0], 409)
        self.assertEqual(self.transport(token, "update", device="tablet", epoch=2, position_ms=700)[0], 200)
        self.assertEqual(self.transport(token, "update", device="tablet", epoch=2, seq=2, index=1)[0], 200)
        self.assertEqual(
            [(params["mediaId"], params["state"]) for _, params in self.upstream.calls],
            [("audio-a", "starting"), ("audio-a", "playing"), ("audio-a-new", "playing"),
             ("audio-a-new", "stopped"), ("audio-b-new", "starting"), ("audio-b-new", "playing")],
        )

    def test_recycled_id_does_not_authorize_audio_or_claim(self):
        token = self.login()
        old = {"id": "audio-a", "title": "公开曲目 A", "artists": ["甲"], "album": "甲的专辑"}
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [old])
            catalog.set_match(conn, "confirm", "only-qq", self.keys["audio-a"])
        self.assertEqual(self.transport(token, "load", keys=["qq:only-qq"])[0], 200)
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                old | {"title": "另一录音", "artists": ["乙"]},
                old | {"id": "audio-a-new"},
            ], complete=True)
            history = conn.execute("SELECT recycled FROM nav_id_history WHERE nav_id = 'audio-a'").fetchone()
            self.assertEqual(history["recycled"], 1)
        stale_audio = "/api/audio?" + urlencode({"key": "qq:only-qq", "nav_id": "audio-a"})
        self.assertEqual(self.request("GET", stale_audio, token=token)[0], 404)
        self.assertEqual(self.transport(token, "claim", epoch=1)[0], 422)

    def test_unauthorized_host_origin_logout_and_login_rate(self):
        for method, path in (("GET", "/api/home"), ("GET", "/api/state"), ("HEAD", self.audio_path("audio-a"))):
            self.assertEqual(self.request(method, path)[0], 401)
        self.assertEqual(self.upstream.streams, [])
        data = {"password": _PASSWORD}
        self.assertEqual(self.request("POST", "/api/login", data=data, headers={"Host": "evil.test"})[0], 403)
        for origin in ("https://" + self.host, "null", "http://evil.test"):
            self.assertEqual(self.request("POST", "/api/login", data=data, headers={"Origin": origin})[0], 403)
        self.assertEqual(self.request("POST", "/api/login")[0], 403)
        token = self.login()
        self.assertEqual(self.request(
            "POST", "/api/logout", token=token, data={}, headers={"Origin": "http://evil.test"}
        )[0], 403)
        self.assertEqual(self.request("GET", "/api/state", token=token)[0], 200)
        self.assertEqual(self.request("POST", "/api/logout", data={}, token=token)[0], 200)
        self.assertEqual(self.request("GET", "/api/state", token=token)[0], 401)
        for _ in range(8):
            status, headers, body = self.request("POST", "/api/login", data={"password": _BACKEND_PASSWORD})
            self.assertEqual(status, 401)
            self.assertIsNone(headers.get("Set-Cookie"))
            self.assertNotIn(_BACKEND_PASSWORD, str(body))
        self.assertEqual(self.request("POST", "/api/login", data=data)[0], 429)

    def test_private_address_and_response_headers(self):
        runtime = self.home / "runtime"
        runtime.mkdir(mode=0o700)
        _private(runtime / "private.url", "https://mac.private.ts.net/")
        with self.running() as server:
            host = f"mac.private.ts.net:{server.server_port}"
            headers = {"Host": host, "Origin": f"https://{host}"}
            status, response_headers, _ = self.request(
                "POST", "/api/login", data={"password": _PASSWORD}, headers=headers, server=server,
            )
            self.assertEqual(status, 200)
            self.assertIn("; Secure", response_headers["Set-Cookie"])
            self.assertEqual(response_headers["Cache-Control"], "no-store")
            self.assertEqual(response_headers["Cross-Origin-Resource-Policy"], "same-origin")
            self.assertNotIn("unsafe-inline", response_headers["Content-Security-Policy"])
            self.assertIsNone(response_headers.get("Access-Control-Allow-Origin"))
            cookie = response_headers["Set-Cookie"].split(";", 1)[0]
            self.assertEqual(self.request("GET", "/api/state", token=cookie, server=server)[0], 401)
        _private(runtime / "private.url", "http://100.77.22.11:4533")
        with self.running() as server:
            host = f"100.77.22.11:{server.server_port}"
            self.login(headers={"Host": host, "Origin": f"http://{host}"}, server=server)
            self.assertEqual(self.request("GET", "/api/state", headers={"Host": "100.77.22.11:1"}, server=server)[0], 403)
        _private(runtime / "private.url", "http://127.0.0.1:4533")
        with self.running() as server:
            self.assertEqual(set(server.hosts), {
                f"{host}:{server.server_port}" for host in ("127.0.0.1", "localhost", "[::1]")
            })

    def test_selection_feedback_sync_and_no_private_catalog_data(self):
        token = self.login()
        status, _, home = self.request("GET", "/api/home", token=token)
        self.assertEqual(status, 200)
        self.assertEqual((home["tracks"], home["playable"], home["mixes"]), (4, 2, ["夜间"]))
        for data in ({"playable_only": True, "limit": 1}, {"text": "夜间", "playable_only": True, "limit": 1}):
            status, _, result = self.request("POST", "/api/mix", token=token, data=data)
            self.assertEqual(status, 200)
            self.assertEqual(len(result["items"]), 1)
            self.assertTrue(result["items"][0]["playable"])
        status, _, result = self.request("POST", "/api/mix", token=token, data={"name": "夜间"})
        self.assertEqual((status, result["scene"]), (200, "夜间"))
        self.assertEqual(result["warnings"], ["缺少音源"])
        self.assertIn("QQ 回忆", [row["title"] for row in result["items"]])
        for item in home["items"] + result["items"]:
            self.assertNotIn("path", item)
            self.assertNotEqual(item.get("nav_id"), "foreign-id")
        data = {"key": self.keys["audio-a"], "action": "snooze", "days": 5, "scene": "夜间", "note": "已听过"}
        self.assertEqual(self.request("POST", "/api/feedback", token=token, data=data)[0], 200)
        self.assertEqual(self.request("POST", "/api/feedback", token=token, data=data | {"key": self.keys["foreign-id"]})[0], 404)
        with closing(db.connect(self.home)) as conn:
            self.assertEqual(tuple(conn.execute("SELECT * FROM fixture_feedback").fetchone()), (
                self.keys["audio-a"], "snooze", "夜间", "已听过", 5,
            ))
        self.assertEqual(self.request("POST", "/api/sync", token=token, data={})[2], home)
        self.assertEqual(self.syncs, ["listener"])
        self.assertEqual(self.ingests, [(self.home, "own-server", "listener")])

    def test_playable_limit_and_years_apply_to_the_signed_in_library(self):
        token = self.login()
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, "other-server", [
                {"id": "foreign-id", "title": "另一账号的曲目", "starred": True, "year": 2000},
            ])
            mixes.feedback(conn, self.keys["foreign-id"], "like")
        with patch.object(melo_vault, "mixes", mixes):
            status, _, result = self.request(
                "POST", "/api/mix", token=token, data={"spec": {"limit": 1}, "playable_only": True},
            )
            self.assertEqual(status, 200)
            self.assertEqual(result["playable_count"], 1)
            self.assertIn(result["items"][0]["nav_id"], {"audio-a", "audio-b"})
            status, _, result = self.request("POST", "/api/mix", token=token, data={"text": "2000 年前后的歌"})
            self.assertEqual(status, 422)
            self.assertIn("缺少可靠的发行年份", result["error"])

    def test_page_limit_does_not_expand_a_small_request_or_saved_rule(self):
        token = self.login()
        for field, operation in (("text", "parse"), ("name", "load")):
            with self.subTest(field=field), patch.object(
                melo_vault.mixes, operation, return_value={"limit": 2, "playable_only": True},
            ):
                status, _, result = self.request(
                    "POST", "/api/mix", token=token, data={field: "只听两首", "limit": 40},
                )
                self.assertEqual(status, 200)
                self.assertEqual(self.specs[-1]["limit"], 2)
                self.assertTrue(self.specs[-1]["playable_only"])
                self.assertEqual(len(result["items"]), 2)

    def test_keyword_search_ranks_scoped_recordings_with_and_terms(self):
        token = self.login()
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(conn, self.upstream.server_key, [
                {"id": "main", "title": "我不是黄蓉", "artist": "王蓉", "album": "合辑"},
                {"id": "live", "title": "我不是黄蓉（现场）", "artist": "王蓉"},
                {"id": "other", "title": "快乐", "artist": "王蓉"},
                {"id": "english", "title": "Hiding in the Blue", "album": "The Storm"},
                {"id": "cross", "title": "Hiding", "album": "Blue"},
                {"id": "miss", "title": "我不是黄蓉（缺失）", "artist": "王蓉", "missing": True},
                {"id": "blue", "title": "Blue"},
                {"id": "ambiguous", "title": "王蓉"},
                {"id": "invalid", "title": "周末合辑必须没有鼓"},
            ])
            catalog.sync_tracks(conn, "other-server", [
                {"id": "foreign", "title": "Another 黄蓉", "artist": "王蓉"},
            ])
            qq_file = self.home / "search-qq.json"
            qq_file.write_text(json.dumps(snapshot("snap-search", when="2026-01-02T00:00:00Z", songs=[
                song("linked", title="我不是黄蓉", artists=["王蓉"], album="合辑"),
            ])))
            catalog.import_qq(conn, qq_file)
        upstream_calls = list(self.upstream.calls)
        with patch.object(melo_vault, "mixes", mixes):
            def request(phrase, **options):
                return self.request("POST", "/api/mix", token=token, data={"text": phrase, **options})

            for phrase in ("我不是", "不是黄蓉", "黄蓉", "我不是黄蓉 王蓉", "王蓉，黄蓉", "我不-是黄蓉"):
                with self.subTest(phrase=phrase):
                    status, _, result = request(phrase)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(
                        [row["nav_id"] for row in result["items"]], ["main", "live", "miss"],
                    )
                    self.assertEqual(result["items"][0]["key"], "qq:linked")
                    self.assertEqual(
                        {key: result[key] for key in ("kind", "spec", "scene", "playable_count", "can_rerank")},
                        {"kind": "search", "spec": None, "scene": "", "playable_count": 2, "can_rerank": False},
                    )
            for phrase, expected in (
                ("hiding blue", ["english", "cross"]),
                ("ＨＩＤＩＮＧ，ＢＬＵＥ", ["english", "cross"]),
                ("hiding storm", ["english"]),
            ):
                with self.subTest(phrase=phrase):
                    status, _, result = request(phrase)
                    self.assertEqual(status, 200, result)
                    self.assertEqual([row["nav_id"] for row in result["items"]], expected)

            status, _, result = request("黄蓉", limit=1, playable_only=True)
            self.assertEqual(status, 200)
            self.assertEqual((result["total"], result["playable_count"]), (2, 1))
            self.assertEqual([row["nav_id"] for row in result["items"]], ["main"])
            for phrase in ("Another 黄蓉", "，—", "hiding absent"):
                with self.subTest(phrase=phrase):
                    status, _, result = request(phrase)
                    self.assertEqual((status, result["error"]), (422, "没找到匹配的歌曲"))

            for phrase in (
                "王蓉", "不要黄蓉", "只听可播放的歌，黄蓉", "来零首", "歌手「王蓉",
                "从「未知歌单」选歌", "周末合辑必须没有", "歌手:黄蓉", "周末合辑, 只听没有鼓",
            ):
                with self.subTest(phrase=phrase):
                    status, _, result = request(phrase)
                    self.assertEqual(status, 422)
                    self.assertNotEqual(result["error"], "没找到匹配的歌曲")

            for phrase, field, value in (
                ("我不是黄蓉", "titles", ["我不是黄蓉"]),
                ("歌手「王蓉」，排除《我不是黄蓉（现场）》", "artists", ["王蓉"]),
                ("来两首适合通勤的歌", "scene", "commute"),
            ):
                with self.subTest(phrase=phrase):
                    status, _, result = request(phrase)
                    self.assertEqual(status, 200, result)
                    self.assertEqual(result["spec"][field], value)
        self.assertEqual(self.upstream.calls, upstream_calls)

    def test_explicit_track_count_survives_page_default(self):
        token = self.login()
        with patch.object(melo_vault.mixes, "parse", return_value={"limit": 36}):
            status, _, _ = self.request("POST", "/api/mix", token=token, data={"text": "来36首"})
        self.assertEqual(status, 200)
        self.assertEqual(self.specs[-1]["limit"], 36)

    @contextmanager
    def stalled_audio(self):
        self.upstream.audio = bytes(range(256)) * (32 * 1024)
        self.server.request_timeout = 0.15
        self.server.audio_write_poll = 0.05
        token = self.login()
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)) as conn:
            conn.request("GET", self.audio_path("audio-a"), headers={"Cookie": token})
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                prefix = response.read(1024)
                time.sleep(2 * self.server.request_timeout)
                yield response, prefix

    def test_audio_survives_backpressure_beyond_request_timeout(self):
        with self.stalled_audio() as (response, prefix):
            self.assertEqual(prefix + response.read(), self.upstream.audio)

    def test_shutdown_releases_stalled_audio_stream(self):
        with self.stalled_audio():
            upstream = self.upstream.responses[-1]
            self.assertFalse(upstream.closed)
            deadline = time.monotonic() + 1
            self.server.shutdown()
            self.server.server_close()
            while not upstream.closed and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(upstream.closed, "Relay left the stalled stream open")
            self.assertLess(time.monotonic(), deadline)

    def test_range_head_and_backend_errors(self):
        token = self.login()
        path = self.audio_path("audio-a")
        status, headers, body = self.request("GET", path, token=token)
        self.assertEqual((status, body, headers["Content-Length"]), (200, _BYTES, "10"))
        for value, fragment, expected in (
            ("bytes=2-4", b"234", "bytes 2-4/10"),
            ("bytes=-3", b"789", "bytes 7-9/10"),
            ("bytes=8-", b"89", "bytes 8-9/10"),
            ("bytes=8-20", b"89", "bytes 8-9/10"),
        ):
            status, headers, body = self.request("GET", path, token=token, headers={"Range": value})
            self.assertEqual((status, headers["Content-Range"], body), (206, expected, fragment))
            self.assertEqual(headers["Accept-Ranges"], "bytes")
            self.assertEqual(headers["Content-Type"], "audio/flac")
        status, headers, body = self.request("HEAD", path, token=token, headers={"Range": "bytes=1-2"})
        self.assertEqual((status, headers["Content-Length"], headers["Content-Range"], body), (206, "2", "bytes 1-2/10", b""))
        for value in ("invalid", "bytes=1-2,4-5", "bytes=5-2", "bytes=-0"):
            self.assertEqual(self.request("GET", path, token=token, headers={"Range": value})[0], 416)
        status, headers, _ = self.request("GET", path, token=token, headers={"Range": "bytes=10-"})
        self.assertEqual((status, headers["Content-Range"]), (416, "bytes */10"))
        calls = len(self.upstream.streams)
        for unusable in ("audio-c", "foreign-id", None):
            self.assertEqual(self.request("GET", self.audio_path(unusable), token=token)[0], 404)
        self.assertEqual(self.request("GET", path + "&key=extra", token=token)[0], 400)
        self.assertEqual(len(self.upstream.streams), calls)
        self.assertTrue(all(response.closed for response in self.upstream.responses))
        self.upstream.bad_range = True
        self.assertEqual(self.request("GET", path, token=token, headers={"Range": "bytes=0-2"})[0], 502)
        self.upstream.fail = True
        for method, endpoint, data in (("GET", path, None), ("POST", "/api/sync", {})):
            status, _, body = self.request(method, endpoint, token=token, data=data)
            self.assertEqual(status, 502)
            self.assertNotIn(_BACKEND_PASSWORD, str(body))

    def test_last_track_sends_one_final_stop_instead_of_a_pause(self):
        token = self.login()
        self.assertEqual(self.transport(token, "load")[0], 200)
        self.assertEqual(self.transport(token, "update", epoch=1, position_ms=200)[0], 200)
        self.assertEqual(self.transport(
            token, "update", epoch=1, seq=2, playing=True, ended=True, position_ms=10000,
        )[0], 400)
        for seq in (2, 3):
            status, _, state = self.transport(
                token, "update", epoch=1, seq=seq, playing=False, ended=True, position_ms=10000,
            )
            self.assertEqual(status, 200)
            self.assertFalse(state["playing"])
        self.assertEqual(self.transport(token, "load", epoch=1)[0], 200)
        reports = [(p["state"], p["positionMs"]) for method, p in self.upstream.calls
                   if method == "reportPlayback"]
        self.assertEqual(reports, [("starting", 200), ("playing", 200), ("stopped", 10000)])

    def test_duplicate_queue_handoff_fences_and_persists(self):
        first = self.login()
        second = self.login()
        keys = [self.keys["audio-a"], self.keys["audio-b"], self.keys["audio-a"]]
        status, _, loaded = self.transport(first, "load", keys=keys, index=2)
        self.assertEqual((status, loaded["epoch"], loaded["index"]), (200, 1, 2))
        self.assertEqual([row["key"] for row in loaded["items"]], keys)
        self.assertEqual(self.transport(first, "update", epoch=1, index=2, seq=2, position_ms=4100)[0], 200)
        status, _, rejected = self.transport(first, "update", epoch=1, index=2, seq=1, position_ms=300)
        self.assertEqual((status, rejected["state"]["position_ms"]), (409, 4100))
        status, _, claimed = self.transport(second, "claim", device="tablet", epoch=1)
        self.assertEqual((status, claimed["epoch"], claimed["index"], claimed["position_ms"]), (200, 2, 2, 4100))
        self.assertTrue(claimed["playing"])
        for action in ("claim", "load", "update"):
            status, _, rejected = self.transport(first, action, epoch=1)
            self.assertEqual((status, rejected["state"]), (409, claimed))
        self.assertEqual(self.transport(first, "update", epoch=2, index=2)[0], 409)
        self.assertEqual(self.transport(second, "update", device="tablet", epoch=2, index=2, position_ms=6100)[0], 200)
        self.assertEqual(self.transport(second, "update", device="tablet", epoch=2, index=2, seq=2, playing=False, position_ms=6200)[0], 200)
        self.assertEqual(self.transport(second, "update", device="tablet", epoch=2, index=0, seq=3, position_ms=300)[0], 200)
        events = [(params["mediaId"], params["state"], params["positionMs"]) for _, params in self.upstream.calls]
        self.assertEqual(events, [
            ("audio-a", "starting", 4100), ("audio-a", "playing", 4100), ("audio-a", "playing", 6100),
            ("audio-a", "paused", 6200), ("audio-a", "stopped", 6200),
            ("audio-a", "starting", 300), ("audio-a", "playing", 300),
        ])
        with self.running() as restart:
            self.assertEqual(self.request("GET", "/api/state", token=second, server=restart)[0], 401)
            token = self.login(server=restart)
            status, _, saved = self.request("GET", "/api/state", token=token, server=restart)
            self.assertEqual((status, saved["epoch"], saved["index"], saved["position_ms"]), (200, 2, 0, 300))
            self.assertEqual([item["key"] for item in saved["items"]], keys)
            self.assertEqual(self.transport(token, "claim", device="fresh", epoch=2, server=restart)[0], 200)
            self.assertEqual(self.transport(token, "update", device="fresh", epoch=3, position_ms=900, server=restart)[0], 200)
            self.assertEqual(self.upstream.calls[-1][1]["state"], "playing")

    def test_claim_race_and_durable_position_after_report_failure(self):
        token = self.login()
        self.assertEqual(self.transport(token, "load")[0], 200)
        barrier = Barrier(2)

        def take(device):
            barrier.wait(timeout=2)
            return self.transport(token, "claim", device=device, epoch=1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(take, ["laptop", "tablet"]))
        self.assertEqual(sorted(status for status, _, _ in responses), [200, 409])
        winner = next(body for status, _, body in responses if status == 200)
        self.assertEqual(next(body["state"] for status, _, body in responses if status == 409), winner)
        self.upstream.fail = True
        status, _, saved = self.transport(token, "update", device=winner["owner"], epoch=2, position_ms=400)
        self.assertEqual(status, 200)
        self.assertTrue(saved.pop("reporting_warning"))
        self.assertNotIn(_BACKEND_PASSWORD, str(saved))
        self.assertEqual(saved["position_ms"], 400)
        self.assertEqual(self.request("GET", "/api/state", token=token)[2], saved)
        self.assertEqual(self.transport(token, "update", device=winner["owner"], epoch=2)[0], 409)

    def test_rejects_invalid_mutations_and_serves_only_known_assets(self):
        token = self.login()
        for fields in ({"keys": []}, {"keys": [self.keys["foreign-id"]]}, {"index": 2}, {"epoch": True}):
            self.assertIn(self.transport(token, "load", **fields)[0], (400, 422))
        self.assertEqual(self.request("GET", "/api/state", token=token)[2]["epoch"], 0)
        for data, headers, code in (
            ([], {}, 400),
            ({}, {"Content-Type": "text/plain"}, 415),
            ({"text": "a" * 66000}, {}, 413),
        ):
            self.assertEqual(self.request("POST", "/api/mix", token=token, data=data, headers=headers)[0], code)
        with tempfile.TemporaryDirectory() as root:
            web = Path(root)
            (web / "index.html").write_text("<!doctype html><title>Fixture</title>")
            (web / "app.js").write_text("void 0")
            (web / "private.txt").write_text(_BACKEND_PASSWORD)
            with patch.object(relay, "_WEB", web):
                status, headers, body = self.request("GET", "/")
                self.assertEqual(status, 200)
                self.assertIn(b"Fixture", body)
                self.assertIn("text/html", headers["Content-Type"])
                self.assertEqual(self.request("HEAD", "/app.js")[2], b"")
                for path in ("/private.txt", "/../private.txt", "/app.css"):
                    self.assertEqual(self.request("GET", path)[0], 404)

    def test_accounts_do_not_share_transport_state(self):
        first = self.login()
        self.assertEqual(self.transport(first, "load")[0], 200)
        second_client = Upstream()
        second_client.server_key = "other-server"
        second_client.username = "other-user"
        with (
            patch.object(melo_vault.navidrome.Client, "from_home", return_value=second_client),
            self.running() as server,
        ):
            self.assertEqual(self.request("GET", "/api/state", token=first, server=server)[0], 401)
            token = self.login(server=server)
            self.assertEqual(self.request("GET", "/api/state", token=token, server=server)[2]["items"], [])
            self.assertEqual(self.request("GET", self.audio_path("audio-a"), token=token, server=server)[0], 404)
            self.assertEqual(self.request("GET", self.audio_path("foreign-id"), token=token, server=server)[0], 200)
            self.assertEqual(second_client.streams, [("foreign-id", None)])
            self.assertEqual(self.upstream.streams, [])

    def test_empty_and_qq_only_catalogs_need_no_music_service(self):
        self.home.joinpath("navidrome.json").unlink()
        with self.running() as server:
            token = self.login(server=server)
            status, _, result = self.request("GET", "/api/home", token=token, server=server)
            self.assertEqual((status, result["tracks"], result["playable"], result["items"]), (200, 1, 0, []))
            self.assertEqual(self.transport(token, "claim", server=server)[0], 422)
            self.assertEqual(self.request("POST", "/api/sync", token=token, server=server, data={})[0], 422)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _private(self.home / "listener.password", _PASSWORD)
        with self.running() as server:
            token = self.login(server=server)
            status, _, result = self.request("GET", "/api/home", token=token, server=server)
            self.assertEqual((status, result["tracks"], result["playable"], result["items"]), (200, 0, 0, []))

    def test_cli_registration_and_password_file_safety(self):
        parser = argparse.ArgumentParser()
        relay.register(parser.add_subparsers(required=True))
        args = parser.parse_args(["relay", "serve"])
        self.assertEqual(args.port, 4534)
        self.assertTrue(callable(args.handler))
        password_file = self.home / "listener.password"
        password_file.chmod(0o644)
        with self.assertRaises(ValueError) as error:
            relay.RelayServer(self.home, 0)
        self.assertNotIn(_PASSWORD, str(error.exception))
        password_file.unlink()
        password_file.symlink_to(self.home / "navidrome.json")
        with self.assertRaises(ValueError):
            relay.RelayServer(self.home, 0)
