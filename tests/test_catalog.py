import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from melo_vault import catalog, db

ACCOUNT = "synthetic-account-12345"
FOREIGN_OWNER = "synthetic-owner-98765"


def playlist(playlist_id, name="练习", *, liked=False, count=1):
    return {
        "playlist_id": playlist_id, "dirid": 201, "name": name, "owner_id": ACCOUNT,
        "liked": liked, "song_count": count,
    }


def song(mid="mid-a", *, title="同一首歌", artists=None, album="专辑", lists=("list-a",)):
    return {
        "song_id": "1", "song_mid": mid, "song_type": 0, "title": title,
        "artists": ["歌手"] if artists is None else artists, "album": album,
        "existing_playlists": list(lists),
    }


def snapshot(snapshot_id="snap-a", *, when="2026-01-01T00:00:00Z", playlists=None, songs=None):
    return {
        "snapshot_id": snapshot_id, "account_id": ACCOUNT, "created_at": when,
        "playlists": [playlist("list-a")] if playlists is None else playlists,
        "songs": [song()] if songs is None else songs,
    }


def child(nav_id="nav-a", *, title="同一首歌", album="专辑", **fields):
    return {"id": nav_id, "title": title, "artist": "歌手", "album": album, **fields}


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.home = self.root / "home"
        self.conn = db.connect(self.home)
        self.addCleanup(self.conn.close)

    def write(self, raw, *, filename="input.json"):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return path

    def import_snapshot(self, raw=None):
        return catalog.import_qq(self.conn, self.write(snapshot() if raw is None else raw))

    def track(self, key="qq:mid-a"):
        return catalog.show(self.conn, key)

    def nav_key(self, nav_id="nav-a", server="local"):
        return next(row["nav_key"] for row in catalog.tracks(self.conn)
                    if row["nav_id"] == nav_id and row["server_key"] == server)

    def test_private_database_and_connection(self):
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.home / db.DATABASE_NAME).stat().st_mode), 0o600)
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()["foreign_keys"], 1)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        link = self.root / "link"
        link.symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(ValueError):
            db.connect(link)

    def test_out_of_order_renamed_and_duplicate_name_playlists(self):
        newer = snapshot(
            "snap-new", when="2026-02-01T08:00:00+08:00",
            playlists=[playlist("list-b", "改名", liked=False), playlist("empty", count=0)],
            songs=[song(title="新歌名", album="新专辑", lists=("list-b",))],
        )
        older = snapshot(
            playlists=[playlist("list-a", liked=True), playlist("list-b")],
            songs=[song(lists=("list-a", "list-b"))],
        )
        self.import_snapshot(newer)
        self.import_snapshot(older)
        shown = self.track()
        self.assertEqual((shown["title"], shown["album"], shown["liked"]), ("新歌名", "新专辑", False))
        self.assertEqual([row["playlist_id"] for row in shown["memberships"]["current"]], ["list-b"])
        self.assertEqual(
            [(row["name"], row["playlist_id"], row["liked"]) for row in shown["memberships"]["history"]],
            [("练习", "list-a", True), ("练习", "list-b", False), ("改名", "list-b", False)],
        )
        self.assertEqual([row["title"] for row in shown["qq_observations"]], ["同一首歌", "新歌名"])
        self.assertEqual([row["playlist_id"] for row in catalog.lists(self.conn)], ["empty", "list-b"])
        self.assertIsNone(shown["last_played"])
        self.assertIsNone(shown["play_count"])

    def test_stale_membership_stays_historical_after_empty_snapshot(self):
        self.import_snapshot(snapshot(
            "empty", when="2026-02-01T00:00:00Z", playlists=[], songs=[],
        ))
        self.import_snapshot(snapshot(playlists=[playlist("list-a", liked=True)]))
        row = self.track()
        self.assertEqual(row["memberships"]["current"], [])
        self.assertEqual(len(row["memberships"]["history"]), 1)
        self.assertFalse(row["liked"])
        self.assertEqual(catalog.lists(self.conn), [])

    def test_idempotence_hash_conflicts_and_second_account(self):
        original = snapshot()
        self.assertEqual(self.import_snapshot(original), {"imported": 1, "unchanged": 0})
        nav_key = self.sync()
        baseline = catalog.export_catalog(self.conn)
        self.assertEqual(self.import_snapshot(original), {"imported": 0, "unchanged": 1})
        self.assertEqual(self.sync(), nav_key)
        self.assertEqual(len(self.track()["match_history"]), 1)

        renamed = original | {"snapshot_id": "copied"}
        different = copy.deepcopy(original)
        different["songs"][0]["title"] = "被修改的版本"
        stranger = snapshot("snap-stranger", when="2026-03-01T00:00:00Z")
        stranger["account_id"] = "another-fake-account"
        stranger["playlists"][0]["owner_id"] = stranger["account_id"]
        for bad in (renamed, different, stranger):
            with self.assertRaises(catalog.CatalogError) as error:
                self.import_snapshot(bad)
            self.assertNotIn(stranger["account_id"], str(error.exception))
            self.assertEqual(catalog.export_catalog(self.conn), baseline)

    def test_malformed_batch_is_atomic_and_checks_folder_ids(self):
        folder = self.root / "snapshots"
        first = snapshot()
        second = snapshot("snap-b", when="2026-02-01T00:00:00Z")
        self.write(first, filename="snapshots/snap-a/snapshot.json")
        for malformed in (
            second | {"playlists": [playlist("list-a", count=2)]},
            second | {"playlists": [playlist("list-a") | {"owner_id": FOREIGN_OWNER}]},
            second | {"songs": [song(lists=("unknown",))]},
            second | {"songs": [song(), song()]},
            second | {"songs": [song(lists=())]},
            second | {"created_at": "2026-02-01"},
            second | {"snapshot_id": "wrong-folder"},
        ):
            self.write(malformed, filename="snapshots/snap-b/snapshot.json")
            with self.assertRaises(catalog.CatalogError):
                catalog.import_qq(self.conn, folder)
            self.assertEqual(catalog.stats(self.conn)["snapshots"], 0)
        different_owner = second | {"account_id": "other", "playlists": [playlist("list-a") | {"owner_id": "other"}]}
        self.write(different_owner, filename="snapshots/snap-b/snapshot.json")
        with self.assertRaises(catalog.CatalogError):
            catalog.import_qq(self.conn, folder)
        self.assertEqual(catalog.stats(self.conn)["snapshots"], 0)
        self.write(second, filename="snapshots/snap-b/snapshot.json")
        self.assertEqual(catalog.import_qq(self.conn, folder)["imported"], 2)

    def test_duplicate_json_fields_do_not_silently_replace_data(self):
        path = self.root / "input.json"
        text = json.dumps(snapshot())
        path.write_text('{"songs": [], ' + text[1:], encoding="utf-8")
        with self.assertRaises(catalog.CatalogError):
            catalog.import_qq(self.conn, path)

    def sync(self, row=None, *, server="local"):
        row = child() if row is None else row
        catalog.sync_tracks(self.conn, server, [row])
        return self.nav_key(row["id"], server)

    def test_unicode_exact_match_and_scoped_recording(self):
        self.import_snapshot(snapshot(songs=[song(title="Ｃafe\u0301", artists=["B", "Ａ"], album="Ａlbum")]))
        nav_key = self.sync(child(
            title="café", artists=[{"id": "a", "name": "A"}, {"id": "b", "name": "b"}],
            album="Album", duration=120, genre="合成", playCount=7,
            played="2026-02-01T08:00:00+08:00", userRating=4,
            starred="2026-02-01T08:00:00+08:00", path="/synthetic/private/audio.flac",
        ))
        shown = self.track(nav_key)
        self.assertEqual((shown["key"], shown["source"], shown["nav_id"]), ("qq:mid-a", "linked", "nav-a"))
        self.assertEqual((shown["play_count"], shown["rating"], shown["starred"]), (7, 4, True))
        self.assertEqual((shown["duration"], shown["genre"]), (120.0, "合成"))
        self.assertEqual(shown["last_played"], "2026-02-01T00:00:00.000000+00:00")
        self.assertEqual(shown["versions"]["navidrome"]["title"], "café")
        self.assertEqual(shown["path"], "/synthetic/private/audio.flac")
        second_key = self.sync(child(title="另一个后端"), server="another")
        self.assertNotEqual(second_key, nav_key)
        self.assertEqual(self.track(second_key)["source"], "navidrome")

    def test_version_differences_and_missing_album_require_review(self):
        self.import_snapshot()
        catalog.sync_tracks(self.conn, "local", [
            child("live", title="同一首歌（现场版）"),
            child("acoustic", album="Acoustic"),
            child("unknown", album=None),
            child("original"),
        ])
        report = catalog.match_report(self.conn)[0]
        reasons = {row["nav_id"]: row["reason"] for row in report["candidates"]}
        self.assertEqual(report["status"], "review")
        self.assertEqual(reasons, {
            "live": "title_version_differs", "acoustic": "album_version_differs",
            "unknown": "missing_album", "original": "exact_title_artists_album",
        })
        self.assertIsNone(self.track()["nav_id"])

    def test_exact_album_disambiguates_different_albums(self):
        self.import_snapshot()
        catalog.sync_tracks(self.conn, "local", [child("alternate", album="现场专辑"), child("original")])
        self.assertEqual(self.track()["nav_id"], "original")

    def test_ambiguous_symmetric_matches_and_version_confirmation(self):
        self.import_snapshot(snapshot(
            playlists=[playlist("list-a", count=2)], songs=[song(), song("mid-b")],
        ))
        first = self.sync()
        second = self.sync(child("nav-b"))
        self.assertTrue(all(row["status"] == "review" for row in catalog.match_report(self.conn)))
        self.assertEqual(catalog.stats(self.conn)["linked"], 0)
        self.assertTrue(catalog.set_match(self.conn, "confirm", "mid-a", first)["changed"])
        self.assertFalse(catalog.set_match(self.conn, "confirm", "qq:mid-a", first)["changed"])
        with self.assertRaises(catalog.CatalogError):
            catalog.set_match(self.conn, "confirm", "mid-b", first)
        self.assertTrue(catalog.set_match(self.conn, "confirm", "mid-b", second)["changed"])

    def test_incomplete_scan_preserves_link_and_later_rematches(self):
        self.import_snapshot()
        first = self.sync(child(playCount=5, starred=True))
        other = self.sync(child("nav-unrelated", title="不同歌曲"))
        catalog.sync_tracks(self.conn, "local", [])
        self.assertEqual(self.track()["nav_key"], first)
        self.assertEqual(self.track(other)["source"], "navidrome")
        catalog.sync_tracks(self.conn, "local", [{"id": "nav-a", "title": "同一首歌"}])
        self.assertEqual(self.track()["play_count"], 5)
        self.sync(child(missing=True))
        self.assertEqual(self.track()["nav_key"], first)
        self.assertTrue(self.track()["missing"])
        self.assertTrue(catalog.set_match(self.conn, "unlink", "mid-a", first)["changed"])
        self.assertFalse(catalog.set_match(self.conn, "unlink", "mid-a", first)["changed"])
        self.assertEqual(self.track(first)["source"], "navidrome")

        self.sync(child(missing=True))
        second = self.sync(child("nav-replacement"))
        self.assertEqual(self.track()["nav_key"], second)
        self.sync(child())
        self.assertEqual(self.track()["nav_key"], second)
        self.assertEqual([item["action"] for item in self.track()["match_history"]], ["auto", "unlink", "auto"])

    def test_rejection_survives_reimport_and_explicit_confirmation(self):
        self.import_snapshot()
        key = self.sync(child(title="同一首歌（现场）"))
        catalog.set_match(self.conn, "reject", "mid-a", key)
        self.sync(child())
        self.import_snapshot(snapshot("snap-new", when="2026-04-01T00:00:00Z"))
        self.assertEqual(self.track()["source"], "qq")
        self.assertEqual(self.track()["match"]["candidates"][0]["decision"], "reject")
        catalog.set_match(self.conn, "confirm", "mid-a", key)
        self.assertEqual(self.track()["match"]["reason"], "manual_confirm")

    def test_replaced_recording_is_not_returned_as_the_old_qq_version(self):
        self.import_snapshot()
        original = self.sync()
        self.assertEqual(self.track()["nav_key"], original)
        self.sync(child(title="同一首歌（现场版）"))
        self.assertTrue(self.track()["missing"])
        self.assertIsNone(self.track()["nav_id"])
        self.assertEqual(self.track()["match"]["status"], "review")
        self.assertEqual(self.track()["match_history"][-1]["reason"], "metadata_changed")
        self.sync(child())
        self.assertEqual(self.track()["nav_key"], original)
        catalog.set_match(self.conn, "confirm", "mid-a", original)
        self.sync(child(album="现场专辑"))
        self.assertEqual(self.track()["match"]["status"], "confirm")

    def test_later_qq_revision_rechecks_an_automatic_link(self):
        self.import_snapshot()
        self.sync()
        self.import_snapshot(snapshot(
            "revision", when="2026-04-01T00:00:00Z", songs=[song(album="重新录制")],
        ))
        self.assertEqual(self.track()["source"], "qq")
        self.assertEqual(self.track()["match"]["status"], "review")

    def test_full_child_clears_zero_feedback_and_invalid_batch_does_not_update(self):
        first = self.sync(child(type="music", playCount=3, userRating=5, starred=True))
        self.sync(child(type="music"))
        row = self.track(first)
        self.assertEqual((row["play_count"], row["rating"], row["starred"]), (0, 0, False))
        with self.assertRaises(catalog.CatalogError):
            catalog.sync_tracks(self.conn, "local", [child(userRating=4), child("bad", played=False)])
        self.assertEqual(self.track(first)["rating"], 0)

    def test_full_update_without_album_cannot_keep_a_stale_automatic_match(self):
        self.import_snapshot()
        key = self.sync(child(type="music", duration=100, path="original.flac", genre="Rock"))
        row = child(type="music")
        del row["album"]
        self.sync(row)
        self.assertIsNone(self.track()["nav_id"])
        self.assertEqual(self.track(key)["source"], "navidrome")
        self.assertIsNone(self.track(key)["path"])

    def cli(self, *args, json_mode=True):
        command = [sys.executable, "-m", "melo_vault"]
        if json_mode:
            command.append("--json")
        result = subprocess.run(
            [*command, *map(str, args)], cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "MELO_HOME": str(self.home)},
            capture_output=True, text=True, check=False,
        )
        return result

    def test_cli_reads_matches_and_exports_without_account_or_path(self):
        self.assertEqual(json.loads(self.cli("init").stdout), {"initialized": True})
        explicit = self.cli("--home", self.root / "override", "init")
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertTrue((self.root / "override" / db.DATABASE_NAME).is_file())
        path = self.write(snapshot())
        self.assertEqual(json.loads(self.cli("import-qq", path).stdout)["imported"], 1)
        key = self.sync(child(title="同一首歌（现场）", path="/synthetic/private.flac"))
        self.assertEqual(json.loads(self.cli("stats").stdout)["tracks"], 2)
        self.assertIn("练习", self.cli("lists", "--history", json_mode=False).stdout)
        self.assertEqual(len(json.loads(self.cli("search", "歌手").stdout)), 2)
        self.assertEqual(json.loads(self.cli("match", "report").stdout)[0]["status"], "review")
        for action in ("confirm", "unlink", "reject"):
            self.assertEqual(json.loads(self.cli("match", action, "mid-a", key).stdout)["action"], action)
        self.assertEqual(json.loads(self.cli("show", "qq:mid-a").stdout)["match_history"][-1]["action"], "reject")
        output = self.root / "export.json"
        self.assertEqual(self.cli("catalog", "export", output).returncode, 0)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        exported = output.read_text(encoding="utf-8")
        for secret in (ACCOUNT, "/synthetic/private.flac", '"path"'):
            self.assertNotIn(secret, exported)
        self.assertEqual(json.loads(self.cli("catalog", "export").stdout), json.loads(exported))
        self.assertEqual(self.cli("catalog", "export", output).returncode, 1)
        self.assertEqual(output.read_text(encoding="utf-8"), exported)

        stranger = self.write(snapshot("stranger") | {
            "account_id": "another-fake-account",
            "playlists": [playlist("list-a") | {"owner_id": "another-fake-account"}],
        })
        rejected = self.cli("import-qq", stranger)
        self.assertEqual(rejected.returncode, 1)
        self.assertNotIn("another-fake-account", rejected.stderr)
        self.assertEqual(rejected.stdout, "")
        self.assertNotIn("Traceback", rejected.stderr)
