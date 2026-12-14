"""Private collection operations through the data API and CLI."""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from melo_vault import catalog, collections, db
from melo_vault.nav_transport import configured_account
from tests.test_catalog import child, snapshot


class CollectionsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = self.enterContext(closing(db.connect(self.home)))
        config = self.home / "navidrome.json"
        config.touch(mode=0o600)
        config.write_text(json.dumps({
            "url": "http://127.0.0.1:1", "username": "test", "password_file": "unused",
        }))
        self.server = configured_account(self.home).server_key
        catalog.sync_tracks(self.conn, self.server, [child()])
        self.key = catalog.tracks(self.conn)[0]["key"]

    def cli(self, *args, as_json=True):
        command = [sys.executable, "-m", "melo_vault", "--home", str(self.home)]
        if as_json:
            command.append("--json")
        run = subprocess.run([*command, "collection", *args], text=True, capture_output=True, check=True)
        return json.loads(run.stdout) if as_json else run.stdout

    def test_crud_normalization_and_cascade(self):
        self.assertEqual(collections.list_collections(self.conn, server_key=self.server), [])
        with self.assertRaisesRegex(ValueError, "找不到收藏夹"):
            collections.get(self.conn, "missing", server_key=self.server)
        first = collections.create(self.conn, " Ａ  Club ", description="简介", server_key=self.server)
        collection_id = first["collection_id"]
        with self.assertRaisesRegex(ValueError, "这个收藏夹名称已存在"):
            collections.create(self.conn, "a club", server_key=self.server)
        second = collections.create(self.conn, "备用", server_key=self.server)
        with self.assertRaisesRegex(ValueError, "这个收藏夹名称已存在"):
            collections.rename(self.conn, second["collection_id"], "A CLUB", server_key=self.server)
        changed = collections.rename(self.conn, "a club", "夜间", description="", server_key=self.server)
        self.assertEqual(changed["collection_id"], collection_id)
        self.assertEqual(changed["created_at"], first["created_at"])
        self.assertEqual(changed["description"], "")
        self.assertEqual(collections.get(self.conn, "夜间", server_key=self.server), changed)
        collections.add_track(self.conn, collection_id, self.key, server_key=self.server)
        self.assertEqual(collections.get(self.conn, collection_id, server_key=self.server)["track_count"], 1)
        self.assertTrue(collections.delete(self.conn, "夜间", server_key=self.server)["deleted"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM user_collection_item").fetchone()[0], 0)
        self.assertEqual([row["name"] for row in collections.list_collections(self.conn, server_key=self.server)], ["备用"])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_alias_aware_memberships_and_idempotent_item_changes(self):
        first = collections.create(self.conn, "常听", server_key=self.server)
        second = collections.create(self.conn, "整理", server_key=self.server)
        qq = self.home / "qq.json"
        self.assertTrue(collections.add_track(self.conn, "常听", self.key, note="原备注", server_key=self.server)["added"])
        initial = collections.get(self.conn, "常听", server_key=self.server)
        qq.write_text(json.dumps(snapshot()))
        catalog.import_qq(self.conn, qq)
        self.assertFalse(collections.add_track(self.conn, "常听", "qq:mid-a", note="原备注", server_key=self.server)["added"])
        self.assertEqual(collections.get(self.conn, "常听", server_key=self.server), initial)
        self.assertFalse(collections.add_track(self.conn, "常听", "qq:mid-a", note="新备注", server_key=self.server)["added"])
        changed = collections.get(self.conn, "常听", server_key=self.server)
        self.assertEqual(changed["items"][0]["note"], "新备注")
        self.assertEqual(changed["items"][0]["added_at"], initial["items"][0]["added_at"])
        self.assertEqual(changed["track_count"], 1)
        with self.assertRaisesRegex(ValueError, "找不到收藏夹"):
            collections.add_track(self.conn, "整理", "qq:mid-a", server_key="foreign")
        self.assertTrue(collections.add_track(self.conn, "整理", "qq:mid-a", server_key=self.server)["added"])
        self.assertEqual(collections.track_memberships(self.conn, catalog.tracks(self.conn), server_key=self.server), {
            "qq:mid-a": [
                {"collection_id": first["collection_id"], "name": "常听"},
                {"collection_id": second["collection_id"], "name": "整理"},
            ],
        })
        self.assertTrue(collections.remove_track(self.conn, "常听", "qq:mid-a", server_key=self.server)["removed"])
        self.assertFalse(collections.remove_track(self.conn, "常听", self.key, server_key=self.server)["removed"])

    def test_cli_round_trip(self):
        self.assertEqual(self.cli("list"), [])
        created = self.cli("create", "晚间", "--description", "安静")
        collection_id = created["collection_id"]
        self.assertTrue(self.cli("add", collection_id, self.key, "--note", "曲目备注")["added"])
        self.assertEqual(self.cli("show", "晚间")["items"][0]["note"], "曲目备注")
        self.assertEqual(self.cli("rename", collection_id, "收藏")["name"], "收藏")
        self.assertIn("收藏", self.cli("list", as_json=False))
        self.assertTrue(self.cli("remove", "收藏", self.key)["removed"])
        self.assertTrue(self.cli("delete", "收藏")["deleted"])
        self.assertEqual(self.cli("list"), [])

    def test_account_ownership_and_same_names(self):
        first = collections.create(self.conn, "Private", server_key=self.server)
        collection_id = first["collection_id"]
        self.assertEqual(collections.list_collections(self.conn), [])
        self.assertEqual(collections.list_collections(self.conn, server_key="other"), [])
        for operation, args in (
            (collections.get, (collection_id,)),
            (collections.rename, (collection_id, "Renamed")),
            (collections.delete, (collection_id,)),
            (collections.add_track, (collection_id, self.key)),
            (collections.remove_track, (collection_id, self.key)),
        ):
            with self.subTest(operation=operation.__name__), self.assertRaisesRegex(ValueError, "找不到收藏夹"):
                operation(self.conn, *args, server_key="other")
        other = collections.create(self.conn, "  PRIVATE ", server_key="other")
        self.assertNotEqual(other["collection_id"], collection_id)
        self.assertEqual(collections.get(self.conn, "private", server_key=self.server), first)
        self.assertEqual(collections.get(self.conn, "private", server_key="other"), other)
        self.assertEqual(self.cli("list")[0]["collection_id"], collection_id)

    def test_local_folder_rejects_foreign_navidrome_track_with_unspecified_scope(self):
        folder = collections.create(self.conn, "Local")
        with self.assertRaisesRegex(ValueError, "找不到曲目"):
            collections.add_track(self.conn, folder["collection_id"], self.key, server_key=None)
        self.assertEqual(collections.get(self.conn, folder["collection_id"])["items"], [])

    def test_legacy_local_folders_and_items_survive_migration(self):
        with db.transaction(self.conn):
            self.conn.execute("""
                CREATE TABLE user_collection (
                    collection_id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
                    description TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )
            """)
            self.conn.execute("""
                CREATE TABLE user_collection_item (
                    collection_id TEXT NOT NULL REFERENCES user_collection(collection_id) ON DELETE CASCADE,
                    track_key TEXT NOT NULL, added_at TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (collection_id, track_key)
                )
            """)
            self.conn.execute("INSERT INTO user_collection VALUES ('old', 'Old', 'old', '', 'then', 'then')")
            self.conn.execute("INSERT INTO user_collection_item VALUES ('old', ?, 'then', 'kept')", (self.key,))
        before = collections.get(self.conn, "old")
        self.assertEqual(collections.list_collections(self.conn, server_key=self.server), [])
        with db.transaction(self.conn):
            collections.create(self.conn, "Old", server_key=self.server)
        self.assertEqual(collections.get(self.conn, "old", server_key=""), before)
        self.assertEqual(collections.get(self.conn, "old", server_key=self.server)["items"], [])
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        collections.delete(self.conn, "old")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM user_collection_item").fetchone()[0], 0)

    def test_collection_counts_exclude_qq_items_linked_to_another_account(self):
        from tests.test_catalog import song as qq_song

        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[qq_song("qq-only", title="Unique QQ Track")])))
        catalog.import_qq(self.conn, qq)
        folder = collections.create(self.conn, "Focus", server_key=self.server)
        self.assertTrue(collections.add_track(self.conn, folder["collection_id"], "qq:qq-only", server_key=self.server)["added"])
        self.assertEqual(collections.list_collections(self.conn, server_key=self.server)[0]["track_count"], 1)
        catalog.sync_tracks(self.conn, "other-server", [child("other-rec", title="Other Recording")])
        other_key = next(r["nav_key"] for r in catalog.tracks(self.conn) if r["server_key"] == "other-server")
        catalog.set_match(self.conn, "confirm", "qq-only", other_key)
        self.assertEqual(collections.list_collections(self.conn, server_key=self.server)[0]["track_count"], 0)
        self.assertEqual(collections.get(self.conn, folder["collection_id"], server_key=self.server)["items"], [])
        self.assertEqual(self.cli("list")[0]["track_count"], 0)
