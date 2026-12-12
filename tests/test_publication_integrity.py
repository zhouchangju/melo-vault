import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from melo_vault import catalog, cli, db, mixes, navidrome
from tests.test_nav_connector import SyntheticNav, song


class PublicationIntegrity(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = self.enterContext(closing(db.connect(self.home)))
        self.client = SyntheticNav()
        self.client.songs["a"] = song("a", title="Song", artist="Original artist", album="Album")
        navidrome.sync(self.conn, self.client)
        self.keys = {row["nav_id"]: row["key"] for row in catalog.tracks(self.conn)}

    def publish(self, *ids):
        return navidrome.publish(
            self.conn, self.client, "Test", [self.keys[track_id] for track_id in ids], apply=True,
        )

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(navidrome.Client, "from_home", return_value=self.client), redirect_stdout(output):
            self.assertEqual(cli.main(["--home", str(self.home), "--json", *args]), 0)
        return json.loads(output.getvalue())

    def test_changed_recording_during_curate_creates_no_history(self):
        selection = self.home / "selection.json"
        selection.write_text(json.dumps({"items": [{"key": self.keys["a"], "reason": "Test"}]}))
        self.client.while_writing = lambda: self.client.songs["a"].update(artist="Another artist")
        result = self.cli("curate", "Test", "--selection", str(selection), "--apply")
        self.assertEqual(result["publication"]["state"], "failed")
        self.assertEqual(self.cli("history", "Test")["history"], [])
        self.assertEqual(self.conn.execute("SELECT state FROM nav_publish_receipt").fetchone()[0],
                         "uncertain")
        self.assertEqual(len(self.client.writes), 1)

    def test_manual_changes_to_existing_playlist_block_replacement(self):
        playlist = self.client.playlists[self.publish("a")["playlist_id"]]
        original = playlist["entry"][0]
        for change in ({"artist": "Another artist"}, {"type": "podcast"}, {"missing": True}):
            with self.subTest(change=change):
                playlist["entry"] = [original | change]
                with self.assertRaises(navidrome.NavidromeError):
                    self.publish("b")
                self.assertEqual(len(self.client.writes), 1)
        playlist["entry"] = [original]
        playlist["owner"] = "other"
        with self.assertRaises(navidrome.NavidromeError):
            self.publish("b")
        self.assertEqual(len(self.client.writes), 1)

    def test_scan_finished_during_playlist_lookup_stops_publication(self):
        call = self.client.call

        def rescan(method, **params):
            if method == "getPlaylists":
                self.client.last_scan = "2026-12-12T01:24:00Z"
            return call(method, **params)

        with (
            patch.object(self.client, "call", side_effect=rescan),
            self.assertRaisesRegex(navidrome.NavidromeError, "扫描状态已变"),
        ):
            self.publish("a")
        self.assertEqual(self.client.writes, [])
        self.client.last_scan = "2026-12-12T01:23:00Z"
        self.assertEqual(self.publish("a")["state"], "verified")

    def test_dislike_during_remote_preflight_keeps_the_previous_playlist(self):
        playlist = self.client.playlists[self.publish("b")["playlist_id"]]
        selection = self.home / "selection.json"
        key = self.keys["a"]
        selection.write_text(json.dumps({"items": [{"key": key, "reason": "开场"}]}))
        call = self.client.call

        def new_feedback(method, **params):
            if method == "getPlaylists":
                mixes.feedback(self.conn, key, "dislike")
            return call(method, **params)

        with patch.object(self.client, "call", side_effect=new_feedback):
            result = self.cli("curate", "Test", "--selection", str(selection), "--apply")
        self.assertEqual(result["publication"]["state"], "failed")
        self.assertIn(key, result["publication"]["error"])
        self.assertEqual([song["id"] for song in playlist["entry"]], ["b"])
        self.assertEqual(len(self.client.writes), 1)
        self.assertEqual(self.cli("history", "Test")["history"], [])
        mixes.feedback(self.conn, key, "reset")
        self.assertEqual(self.publish("a")["state"], "verified")

    def test_manual_edit_during_reconciliation_stays_uncertain(self):
        self.client.mode = "lost_read"
        with self.assertRaises(navidrome.NavidromeError):
            self.publish("a")
        self.client.mode = None
        playlist = next(iter(self.client.playlists.values()))
        call = self.client.call
        read_back = False

        def call_with_edit(method, **params):
            nonlocal read_back
            if method == "getSong" and read_back:
                playlist["entry"] = [self.client.songs["b"]]
            if method == "getPlaylist":
                read_back = True
            return call(method, **params)

        with (
            patch.object(self.client, "call", side_effect=call_with_edit),
            self.assertRaises(navidrome.NavidromeError),
        ):
            self.publish("a")
        self.assertEqual(self.conn.execute("SELECT state FROM nav_publish_receipt").fetchone()[0],
                         "uncertain")
        self.assertEqual(len(self.client.writes), 1)

    def test_recording_changed_after_initial_preflight_stops_before_write(self):
        call = self.client.call
        preflight_done = False

        def call_with_edit(method, **params):
            nonlocal preflight_done
            if method == "getScanStatus" and preflight_done:
                self.client.songs["a"].update(artist="Another artist")
            if method == "getSong":
                preflight_done = True
            return call(method, **params)

        with (
            patch.object(self.client, "call", side_effect=call_with_edit),
            self.assertRaises(navidrome.NavidromeError),
        ):
            self.publish("a")
        self.assertEqual(self.client.writes, [])

    def test_unrelated_recording_with_same_id_before_or_during_write(self):
        for when in ("before", "during"):
            with (
                self.subTest(when=when),
                tempfile.TemporaryDirectory() as directory,
                closing(db.connect(Path(directory))) as conn,
            ):
                client = SyntheticNav()
                client.songs["a"] = song("a", title="Song", artist="Original artist")
                navidrome.sync(conn, client)
                key = next(item["key"] for item in catalog.tracks(conn) if item["nav_id"] == "a")

                def swap_recording(client=client):
                    client.songs["a"]["artist"] = "Another artist"

                if when == "before":
                    swap_recording()
                else:
                    client.while_writing = swap_recording
                with self.assertRaises(navidrome.NavidromeError):
                    navidrome.publish(conn, client, "Test", [key], apply=True)
                self.assertEqual(len(client.writes), int(when == "during"))
                if when == "during":
                    with self.assertRaises(navidrome.NavidromeError):
                        navidrome.publish(conn, client, "Test", [key], apply=True)
                    self.assertEqual(
                        conn.execute("SELECT state FROM nav_publish_receipt").fetchone()[0],
                        "uncertain",
                    )
                    self.assertEqual(len(client.writes), 1)

    def test_missing_during_write_does_not_receive_a_verified_receipt(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(db.connect(home)))
        client = SyntheticNav()
        navidrome.sync(conn, client)
        key = next(item["key"] for item in catalog.tracks(conn) if item["nav_id"] == "a")
        client.while_writing = lambda: client.songs["a"].update(missing=True)
        with self.assertRaises(navidrome.NavidromeError):
            navidrome.publish(conn, client, "测试", [key], apply=True)
        with self.assertRaises(navidrome.NavidromeError):
            navidrome.publish(conn, client, "测试", [key], apply=True)
        self.assertEqual(len(client.writes), 1)
        self.assertEqual(conn.execute("SELECT state FROM nav_publish_receipt").fetchone()[0], "uncertain")
