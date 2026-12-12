import argparse
from contextlib import closing
from copy import deepcopy
from hashlib import md5
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import traceback
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from melo_vault import catalog, db, navidrome
from melo_vault.navidrome import Client, NavidromeError
from tests.test_catalog import snapshot, song as qq_song


def song(track_id, **fields):
    return {"id": track_id, "title": track_id.upper(), "type": "music"} | fields


class SyntheticNav:
    username = "listener"
    server_key = "local_music"

    def __init__(self):
        self.songs = {id: song(id) for id in ("a", "b", "c")}
        self.scan_count = None
        self.last_scan = "2026-12-12T01:23:00Z"
        self.searches = []
        self.mode = None
        self.playlists = {}
        self.writes = []
        self.queue = {"username": self.username}
        self.playing = []
        self.while_writing = None

    def call(self, method, **p):
        result = {}
        if method == "getScanStatus":
            result["scanStatus"] = {
                "scanning": False, "lastScan": self.last_scan,
                "count": self.scan_count if self.scan_count is not None else len(self.songs),
            }
        elif method == "search3":
            assert p["query"] == "" and p["albumCount"] == p["artistCount"] == 0
            offset = p["songOffset"]
            self.searches.append(offset)
            tracks = list(self.songs.values())
            if self.mode == "early_empty" and offset:
                tracks = []
            if self.mode == "reorder" and self.searches.count(0) > 1:
                tracks.reverse()
            if self.mode == "repeat":
                offset = 0
            page = tracks[offset:offset + min(2, p["songCount"])]
            result["searchResult3"] = {"song": page} if page else {}
        elif method == "getSong":
            if p["id"] not in self.songs:
                raise NavidromeError("synthetic not found", code=70)
            result["song"] = self.songs[p["id"]]
        elif method == "getPlaylists":
            result["playlists"] = {
                "playlist": [{key: value for key, value in row.items() if key != "entry"}
                             for row in self.playlists.values()]
            }
        elif method == "getPlaylist":
            if self.mode == "lost_read":
                raise NavidromeError("synthetic read timeout")
            if self.mode == "interrupted":
                raise KeyboardInterrupt
            result["playlist"] = self.playlists[p["id"]]
        elif method == "createPlaylist":
            self.writes.append((method, p))
            if self.while_writing:
                self.while_writing()
            playlist_id = p.get("playlistId")
            if playlist_id is None:
                playlist_id = f"created-{len(self.playlists)}"
                self.add_playlist(p["name"], playlist_id)
            ids = p["songId"][:-1] if self.mode == "drop_id" else p["songId"]
            row = self.playlists[playlist_id]
            row.update(entry=[self.songs[id] for id in ids], songCount=len(ids))
            if self.mode == "lost_ack":
                raise NavidromeError("synthetic write timeout")
            result["playlist"] = row
        elif method == "getPlayQueueByIndex":
            result["playQueueByIndex"] = self.queue
        elif method == "savePlayQueueByIndex":
            self.writes.append((method, p))
            ids = list(p["id"])
            if self.mode == "drop_id":
                ids.pop()
            self.queue.update(
                entry=[self.songs[id] for id in ids], currentIndex=p["currentIndex"],
                position=p["position"],
            )
        elif method == "getNowPlaying":
            result["nowPlaying"] = {"entry": self.playing}
        elif method != "ping":
            raise AssertionError(method)
        return deepcopy(result)

    def add_playlist(self, name, id, **attrs):
        self.playlists[id] = {
            "id": id, "name": name, "owner": self.username, "readonly": False,
            "entry": [], "songCount": 0,
        } | attrs


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(root)
        self.conn = self.enterContext(closing(db.connect(self.home)))
        self.client = SyntheticNav()

    def keys(self):
        return {row["nav_id"]: row["key"] for row in catalog.tracks(self.conn)}

    def seed(self):
        navidrome.sync(self.conn, self.client)
        return self.keys()

    def publish(self, *ids, apply=False, name="个人混音"):
        keys = self.keys()
        return navidrome.publish(self.conn, self.client, name, [keys[id] for id in ids], apply=apply)

    def test_paged_census_and_omitted_fields(self):
        self.client.songs["a"].update(playCount=2, userRating=5, starred=True, genre="pop")
        self.seed()
        self.assertEqual(self.client.searches, [0, 2, 3, 0, 2, 3])
        self.client.songs["a"] = song("a")
        del self.client.songs["b"]
        result = navidrome.sync(self.conn, self.client)
        rows = {row["nav_id"]: row for row in catalog.tracks(self.conn)}
        self.assertEqual((result["available"], result["marked_missing"]), (2, 1))
        self.assertEqual((rows["a"]["play_count"], rows["a"]["rating"], rows["a"]["starred"]),
                         (0, 0, False))
        self.assertEqual(rows["a"]["genre"], "pop")
        self.assertTrue(rows["b"]["missing"])
        self.assertEqual(navidrome.sync(self.conn, self.client)["marked_missing"], 0)
        self.client.songs["b"] = {"id": "b", "title": "B"}
        self.assertEqual(navidrome.sync(self.conn, self.client)["available"], 3)
        self.assertFalse(next(row["missing"] for row in catalog.tracks(self.conn)
                              if row["nav_id"] == "b"))

    def test_partial_or_unstable_census_leaves_catalog_unchanged(self):
        self.seed()
        before = catalog.tracks(self.conn)
        self.client.songs["a"]["title"] = "Changed"
        for mode in ("repeat", "early_empty", "reorder"):
            with self.subTest(mode=mode):
                self.client.searches.clear()
                self.client.mode = mode
                with self.assertRaises(NavidromeError):
                    navidrome.sync(self.conn, self.client)
                self.assertEqual(catalog.tracks(self.conn), before)

    def test_preview_orders_skips_and_dedupes_before_replacing_same_id(self):
        mbid = "4ccf17f2-8293-4ec1-a350-0a29d54b5ae9"
        self.client.songs["a"]["musicBrainzId"] = mbid
        self.client.songs["c"]["musicBrainzId"] = mbid
        keys = self.seed()
        fixture = self.home / "snapshot.json"
        fixture.write_text(json.dumps(snapshot(songs=[qq_song(mid="not-local")])))
        catalog.import_qq(self.conn, fixture)
        preview = navidrome.publish(
            self.conn, self.client, "个人混音",
            [keys["b"], keys["a"], keys["a"], keys["c"], "qq:not-local"],
        )
        self.assertEqual(preview["ids"], ["b", "a"])
        self.assertCountEqual([row["reason"] for row in preview["skipped"]],
                              ["duplicate", "duplicate", "missing"])
        self.assertEqual(self.client.writes, [])
        result = self.publish("b", "a", "c", apply=True)
        self.assertEqual(result["ids"], ["b", "a"])
        self.assertFalse(self.publish("b", "a", apply=True)["changed"])
        updated = self.publish("a", "b", apply=True)
        self.assertEqual(result["playlist_id"], updated["playlist_id"])
        self.assertEqual(self.client.writes[-1][1]["playlistId"], result["playlist_id"])
        self.assertEqual([row["id"] for row in self.client.playlists[result["playlist_id"]]["entry"]],
                         ["a", "b"])
        with self.assertRaises(NavidromeError):
            navidrome.publish(self.conn, self.client, "Raw IDs", ["a"], apply=True)

    def test_publish_skips_absent_file_and_refuses_empty(self):
        self.seed()
        del self.client.songs["b"]
        navidrome.sync(self.conn, self.client)
        result = self.publish("b", "a", apply=True)
        self.assertEqual(result["ids"], ["a"])
        self.assertEqual(result["skipped"][0]["reason"], "missing")
        with self.assertRaises(NavidromeError):
            self.publish("b", apply=True)
        self.assertEqual(len(self.client.writes), 1)

    def test_manual_name_order_privacy_and_readonly_conflicts(self):
        self.seed()
        self.client.add_playlist("个人混音", "manual")
        with self.assertRaises(NavidromeError):
            self.publish("a", apply=True)
        self.assertEqual(self.client.writes, [])
        del self.client.playlists["manual"]
        id = self.publish("a", "b", apply=True)["playlist_id"]
        saved = deepcopy(self.client.playlists[id])
        for edit in ({"entry": list(reversed(saved["entry"]))}, {"public": True},
                     {"name": "改名"}, {"readonly": True}):
            with self.subTest(edit=edit):
                self.client.playlists[id] = saved | edit
                with self.assertRaises(NavidromeError):
                    self.publish("b", "a", apply=True)
                self.assertEqual(len(self.client.writes), 1)

    def test_lost_create_ack_is_never_guessed_or_retried(self):
        self.seed()
        self.client.mode = "lost_ack"
        with self.assertRaises(NavidromeError):
            self.publish("a", apply=True)
        self.client.mode = None
        with closing(db.connect(self.home)) as restarted:
            with self.assertRaises(NavidromeError):
                navidrome.publish(restarted, self.client, "个人混音", [self.keys()["a"]], apply=True)
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(len(self.client.playlists), 1)

    def test_acknowledged_create_reconciles_on_matching_readback(self):
        self.seed()
        self.client.mode = "lost_read"
        with self.assertRaises(NavidromeError):
            self.publish("a", apply=True)
        self.client.mode = None
        result = self.publish("a", apply=True)
        self.assertEqual(result["state"], "verified")
        self.assertTrue(result["reconciled"])
        self.assertEqual(len(self.client.writes), 1)

    def test_interrupted_apply_leaves_pending_receipt_for_next_process(self):
        self.seed()
        self.client.mode = "interrupted"
        with self.assertRaises(KeyboardInterrupt):
            self.publish("b", "a", apply=True)
        self.client.mode = None
        keys = self.keys()
        with closing(db.connect(self.home)) as restarted:
            recovered = navidrome.publish(
                restarted, self.client, "个人混音", [keys["b"], keys["a"]], apply=True,
            )
        self.assertTrue(recovered["reconciled"])
        self.assertEqual(recovered["ids"], ["b", "a"])
        self.assertEqual(len(self.client.writes), 1)

    def test_lost_replacement_ack_reconciles_known_id(self):
        self.seed()
        first = self.publish("a", apply=True)
        self.client.mode = "lost_ack"
        with self.assertRaises(NavidromeError):
            self.publish("b", "a", apply=True)
        self.client.mode = None
        result = self.publish("b", "a", apply=True)
        self.assertEqual(result["playlist_id"], first["playlist_id"])
        self.assertTrue(result["reconciled"])
        self.assertEqual(len(self.client.writes), 2)

    def test_server_dropped_song_blocks_retry(self):
        self.seed()
        self.client.mode = "drop_id"
        with self.assertRaises(NavidromeError):
            self.publish("a", "b", apply=True)
        self.client.mode = None
        with self.assertRaises(NavidromeError):
            self.publish("a", "b", apply=True)
        self.assertEqual(len(self.client.writes), 1)

    def test_apply_requires_durable_receipt_and_holds_publication_lock(self):
        self.seed()
        with closing(db.connect(self.home)) as second:
            def overlap():
                with self.assertRaises(NavidromeError):
                    navidrome.publish(second, self.client, "个人混音", [self.keys()["a"]], apply=True)

            self.client.while_writing = overlap
            with db.transaction(self.conn):
                with self.assertRaises(NavidromeError):
                    self.publish("a", apply=True)
            self.publish("a", apply=True)
        self.assertEqual(len(self.client.writes), 1)

    def test_stale_backend_scan_and_preflight_song_refused(self):
        self.seed()
        self.client.last_scan += "a"
        with self.assertRaises(NavidromeError):
            self.publish("a", apply=True)
        self.client.last_scan = self.client.last_scan[:-1]
        self.client.scan_count = len(self.client.songs)
        del self.client.songs["a"]
        with self.assertRaises(NavidromeError):
            self.publish("a", apply=True)
        self.client.server_key = "wrong_backend"
        with self.assertRaises(NavidromeError):
            self.publish("b", apply=True)
        self.assertEqual(self.client.writes, [])

    def test_queue_preserves_repeated_ids_and_checks_position(self):
        self.assertEqual(navidrome.get_queue(self.client)["index"], None)
        result = navidrome.save_queue(self.client, ["a", "b", "a"], 2, 92_345)
        self.assertEqual((result["ids"], result["index"], result["position_ms"]),
                         (["a", "b", "a"], 2, 92_345))
        self.assertEqual(navidrome.get_queue(self.client), result)
        self.client.mode = "drop_id"
        with self.assertRaises(NavidromeError):
            navidrome.save_queue(self.client, ["a", "b", "a"], 0, 100)
        with self.assertRaises(NavidromeError):
            navidrome.save_queue(self.client, ["a"], 1, 0)

    def test_registered_queue_and_active_playback_output(self):
        keys = self.seed()
        parser = argparse.ArgumentParser()
        navidrome.register(parser.add_subparsers(required=True))
        cmd = ["queue", "save", "--index", "2", "--position-ms", "30", keys["a"],
               keys["b"], keys["a"]]
        self.client.playing = [
            song("a", username="other", path="/private/file"),
            song("b", username="listener", path="/private/file", playerName="Phone", positionMs=2),
        ]
        with patch.object(Client, "from_home", return_value=self.client):
            args = parser.parse_args(cmd)
            args.home = self.home
            preview = args.handler(args, self.conn)
            self.assertEqual(preview["ids"], ["a", "b", "a"])
            self.assertIn("预览", args.renderer(preview))
            self.assertEqual(self.client.writes, [])
            args = parser.parse_args(cmd + ["--apply"])
            args.home = self.home
            self.assertEqual(args.handler(args, self.conn)["index"], 2)
            args = parser.parse_args(["nav", "now"])
            args.home = self.home
            report = args.handler(args, self.conn)
            self.assertEqual(report["count"], 1)
            self.assertEqual(report["entries"][0]["id"], "b")
            self.assertNotIn("/private/file", json.dumps(report))


class TransportTests(unittest.TestCase):
    PASSWORD = "demo-Secret-Synthetic"
    USERNAME = "synthetic-user"

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(root)
        (self.home / "runtime").mkdir(mode=0o700)
        self.secret = self.home / "runtime" / "player.password"
        self.secret.write_text(self.PASSWORD + "\n")
        self.secret.chmod(0o600)
        self.requests = []
        requests = self.requests
        password = self.PASSWORD

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode(),
                                 keep_blank_values=True)
                requests.append((self.path, form, self.headers.get("Range")))
                if self.path.endswith("/redirect.view"):
                    self.send_response(302)
                    self.send_header("Location", f"http://localhost/never-follow/{password}")
                    self.end_headers()
                    return
                if self.path.endswith("/stream.view"):
                    self.send_response(206)
                    self.send_header("Content-Type", "audio/flac")
                    self.send_header("Content-Range", "bytes 1-2/5")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"bc")
                    return
                if self.path.endswith("/badJson.view"):
                    self.wfile.write(f"HTTP/1.0 200 OK\r\n\r\n{password}".encode())
                    return
                response = {"status": "ok", "version": "1.16.1"}
                if self.path.endswith("/denied.view"):
                    response = {"status": "failed", "error": {"code": 40, "message": password}}
                body = json.dumps({"subsonic-response": response}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/music"
        self.config = self.home / "navidrome.json"
        self.config.write_text(json.dumps({
            "url": self.url, "username": self.USERNAME, "password_file": "runtime/player.password",
        }))
        self.config.chmod(0o600)

    def test_signed_post_preserves_repeated_values_and_bypasses_proxy(self):
        client = Client.from_home(self.home)
        with patch.dict("os.environ", {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}):
            client.call("createPlaylist", songId=["a", "b", "a"])
            client.call("ping")
        path, form, _ = self.requests[0]
        self.assertEqual(path, "/music/rest/createPlaylist.view")
        self.assertEqual(form["songId"], ["a", "b", "a"])
        self.assertEqual(form["u"], [self.USERNAME])
        salt = form["s"][0]
        self.assertEqual(form["t"], [md5((self.PASSWORD + salt).encode()).hexdigest()])
        self.assertNotEqual(salt, self.requests[1][1]["s"][0])
        self.assertNotIn(self.PASSWORD, repr(self.requests))
        self.assertNotIn(self.USERNAME, client.server_key)

    def test_responses_and_configuration_errors_redact_credentials_and_paths(self):
        client = Client.from_home(self.home)
        for endpoint in ("redirect", "denied", "badJson"):
            with self.subTest(endpoint=endpoint):
                try:
                    client.call(endpoint)
                except NavidromeError as error:
                    trace = "".join(traceback.format_exception(error))
                    for secret in (self.PASSWORD, self.USERNAME, self.url, str(self.home)):
                        self.assertNotIn(secret, trace)
                else:
                    self.fail("expected request failure")
        self.assertEqual(len(self.requests), 3)
        self.secret.chmod(0o640)
        with self.assertRaises(NavidromeError):
            Client.from_home(self.home)
        self.secret.unlink()
        self.secret.symlink_to(self.config)
        with self.assertRaises(NavidromeError):
            Client.from_home(self.home)

    def test_accepts_trusted_url_shapes_and_rejects_public_cleartext(self):
        for value in ("http://100.64.0.8", "http://[fd7a:115c:a1e0::20]", "https://server.example"):
            Client(value, self.USERNAME, self.PASSWORD)
        for value in ("http://10.0.0.2", "http://example.com", "http://[::ffff:8.8.8.8]",
                      "https://synthetic-user:secret@example.com", "https://example.com/?token=a"):
            with self.assertRaises(NavidromeError):
                Client(value, self.USERNAME, self.PASSWORD)

    def test_raw_range_stream_is_closeable_and_checks_bounds(self):
        client = Client.from_home(self.home)
        with client.stream("a", "bytes=1-2") as audio:
            self.assertEqual(audio.status, 206)
            self.assertEqual(audio.read(), b"bc")
        self.assertEqual(self.requests[0][1]["format"], ["raw"])
        self.assertEqual(self.requests[0][2], "bytes=1-2")
        with self.assertRaises(NavidromeError):
            client.stream("a", "bytes=0-3")
        for value in ("bytes=5-2", "bytes=1-2,4-5", "bytes=2-\r\nInjected: header"):
            with self.assertRaises(NavidromeError):
                client.stream("a", value)
        self.assertEqual(len(self.requests), 2)
