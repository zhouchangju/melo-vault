import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from melo_vault import catalog, cli, db, listening, mixes, navidrome
from tests.test_catalog import snapshot
from tests.test_nav_connector import SyntheticNav, song


class RecordingIdentitySyncTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = self.enterContext(closing(db.connect(self.home)))
        self.client = SyntheticNav()
        self.original = song("a", title="同一首歌", artist="歌手", album="专辑")
        self.client.songs["a"] = self.original
        self.enterContext(patch.object(navidrome.Client, "from_home", return_value=self.client))
        self.enterContext(patch.object(listening, "ingest"))

    def import_qq(self):
        fixture = self.home / "snapshot.json"
        fixture.write_text(json.dumps(snapshot()), encoding="utf-8")
        catalog.import_qq(self.conn, fixture)

    def sync(self):
        return navidrome.sync(self.conn, self.client)

    def track(self, key="qq:mid-a"):
        return catalog.show(self.conn, key)

    def key_for(self, track_id):
        return next(row["key"] for row in catalog.tracks(self.conn) if row["nav_id"] == track_id)

    def refresh(self, name):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli.main(["--home", str(self.home), "--json", "refresh", "--name", name, "--apply"])
        self.assertEqual(status, 0, stderr.getvalue())
        return json.loads(stdout.getvalue())["playlists"][0]

    def test_recycled_id_cannot_publish_as_manually_confirmed_recording(self):
        self.import_qq()
        self.client.songs["a"] = self.original | {"title": "同一首歌（现场）"}
        self.sync()
        key = self.key_for("a")
        catalog.set_match(self.conn, "confirm", "mid-a", key)
        before = self.track()
        self.client.songs["a"] = song("a", title="Unrelated", artist="Different artist", album="Other")
        self.sync()
        self.sync()
        after = self.track()
        self.assertTrue(after["missing"])
        self.assertEqual(after["nav_key"], key)
        self.assertEqual(after["versions"], before["versions"])
        self.assertEqual(after["match"]["status"], "confirm")
        preview = navidrome.publish(self.conn, self.client, "Mixed", ["qq:mid-a", self.key_for("b")])
        self.assertEqual(preview["ids"], ["b"])
        self.assertEqual(preview["skipped"][0]["key"], "qq:mid-a")

    def test_recycled_id_does_not_take_prelink_pins_or_annotations(self):
        self.sync()
        key = self.key_for("a")
        mixes.feedback(self.conn, key, "like")
        mixes.annotate(self.conn, key, tags=["instrumental"], note="original")
        self.import_qq()
        unrelated = song("a", title="Unrelated", artist="Different artist", album="Other")
        self.client.songs["a"] = unrelated
        self.sync()
        self.assertTrue(self.track()["missing"])
        self.assertEqual(mixes.annotations(self.conn, "qq:mid-a")[0]["tag"], "instrumental")

        self.client.songs["replacement"] = self.original | {"id": "replacement"}
        self.client.songs["unrelated"] = unrelated | {"id": "unrelated"}
        self.sync()
        original = self.track()
        self.assertEqual((original["nav_key"], original["nav_id"]), (key, "replacement"))
        self.assertEqual(mixes.annotations(self.conn, "qq:mid-a")[0]["tag"], "instrumental")
        self.assertEqual(self.track(key)["key"], "qq:mid-a")
        self.assertEqual(mixes.annotations(self.conn, self.key_for("unrelated")), [])
        mix = mixes.generate(self.conn, {"keys": ["qq:mid-a"], "playable_only": True})
        self.assertIn("手工喜欢", mix["items"][0]["reasons"])

    def test_full_census_rebinds_exact_replacement_in_saved_refresh(self):
        self.import_qq()
        self.sync()
        original_key = self.track()["nav_key"]
        name = "Saved"
        mixes.save(self.conn, name, {"keys": ["qq:mid-a", self.key_for("b")], "playable_only": True})
        first = self.refresh(name)
        self.assertEqual(first["publication"]["state"], "verified")
        del self.client.songs["a"]
        self.client.songs["new"] = self.original | {"id": "new"}
        refreshed = self.refresh(name)
        self.assertEqual((self.track()["nav_key"], self.track()["nav_id"]), (original_key, "new"))
        self.assertEqual(self.track()["match"]["status"], "auto")
        self.assertEqual(refreshed["playable_count"], 2)
        self.assertEqual(refreshed["publication"]["state"], "verified")
        self.assertCountEqual(self.client.writes[-1][1]["songId"], ["new", "b"])

    def test_ambiguous_replacement_cannot_shorten_a_saved_playlist(self):
        self.import_qq()
        self.sync()
        name = "Saved"
        mixes.save(self.conn, name, {"keys": ["qq:mid-a", self.key_for("b")], "playable_only": True})
        first = self.refresh(name)
        self.assertEqual(first["publication"]["state"], "verified")
        del self.client.songs["a"]
        for new_id in ("copy-1", "copy-2"):
            self.client.songs[new_id] = self.original | {"id": new_id}
        ambiguous = self.refresh(name)
        self.assertTrue(self.track()["missing"])
        self.assertEqual(ambiguous["publication"]["state"], "failed")
        self.assertEqual(len(self.client.writes), 1)

    def test_partial_conflict_preserves_identity_and_census_can_restore_it(self):
        self.import_qq()
        self.sync()
        original_key = self.track()["nav_key"]
        catalog.sync_tracks(self.conn, self.client.server_key, [
            song("a", title="Unrelated", artist="Different artist", album="Other"),
        ])
        self.assertTrue(self.track()["missing"])
        self.assertEqual(self.track()["versions"]["navidrome"]["title"], self.original["title"])
        self.sync()
        self.assertFalse(self.track()["missing"])
        self.assertEqual(self.track()["nav_key"], original_key)

    def test_manual_decisions_survive_exact_id_changes(self):
        self.import_qq()
        self.sync()
        key = self.track()["nav_key"]
        catalog.set_match(self.conn, "reject", "mid-a", key)
        del self.client.songs["a"]
        self.client.songs["new"] = self.original | {"id": "new"}
        self.sync()
        self.assertTrue(self.track()["missing"])
        self.assertEqual(self.key_for("new"), key)
        self.assertEqual(self.track()["match"]["candidates"][0]["decision"], "reject")
        catalog.set_match(self.conn, "confirm", "mid-a", key)
        catalog.set_match(self.conn, "unlink", "mid-a", key)
        del self.client.songs["new"]
        self.client.songs["newer"] = self.original | {"id": "newer"}
        self.sync()
        self.assertTrue(self.track()["missing"])
        self.assertEqual(self.key_for("newer"), key)
        self.assertEqual(self.track()["match"]["candidates"][0]["decision"], "unlink")
