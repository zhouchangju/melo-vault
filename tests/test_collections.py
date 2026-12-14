"""Private collection operations through the data API and CLI."""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from melo_vault import catalog, collections, db
from tests.test_catalog import child, snapshot


class CollectionsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = self.enterContext(closing(db.connect(self.home)))
        catalog.sync_tracks(self.conn, "local", [child()])
        self.key = catalog.tracks(self.conn)[0]["key"]

    def cli(self, *args, as_json=True):
        command = [sys.executable, "-m", "melo_vault", "--home", str(self.home)]
        if as_json:
            command.append("--json")
        run = subprocess.run([*command, "collection", *args], text=True, capture_output=True, check=True)
        return json.loads(run.stdout) if as_json else run.stdout

    def test_crud_normalization_and_cascade(self):
        self.assertEqual(collections.list_collections(self.conn), [])
        with self.assertRaisesRegex(ValueError, "找不到收藏夹"):
            collections.get(self.conn, "missing")
        first = collections.create(self.conn, " Ａ  Club ", description="简介")
        collection_id = first["collection_id"]
        with self.assertRaisesRegex(ValueError, "这个收藏夹名称已存在"):
            collections.create(self.conn, "a club")
        second = collections.create(self.conn, "备用")
        with self.assertRaisesRegex(ValueError, "这个收藏夹名称已存在"):
            collections.rename(self.conn, second["collection_id"], "A CLUB")
        changed = collections.rename(self.conn, "a club", "夜间", description="")
        self.assertEqual(changed["collection_id"], collection_id)
        self.assertEqual(changed["created_at"], first["created_at"])
        self.assertEqual(changed["description"], "")
        self.assertEqual(collections.get(self.conn, "夜间"), changed)
        collections.add_track(self.conn, collection_id, self.key)
        self.assertEqual(collections.get(self.conn, collection_id)["track_count"], 1)
        self.assertTrue(collections.delete(self.conn, "夜间")["deleted"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM user_collection_item").fetchone()[0], 0)
        self.assertEqual([row["name"] for row in collections.list_collections(self.conn)], ["备用"])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_alias_aware_memberships_and_idempotent_item_changes(self):
        first = collections.create(self.conn, "常听")
        second = collections.create(self.conn, "整理")
        qq = self.home / "qq.json"
        self.assertTrue(collections.add_track(self.conn, "常听", self.key, note="原备注")["added"])
        initial = collections.get(self.conn, "常听")
        qq.write_text(json.dumps(snapshot()))
        catalog.import_qq(self.conn, qq)
        self.assertFalse(collections.add_track(self.conn, "常听", "qq:mid-a", note="原备注")["added"])
        self.assertEqual(collections.get(self.conn, "常听"), initial)
        self.assertFalse(collections.add_track(self.conn, "常听", "qq:mid-a", note="新备注")["added"])
        changed = collections.get(self.conn, "常听")
        self.assertEqual(changed["items"][0]["note"], "新备注")
        self.assertEqual(changed["items"][0]["added_at"], initial["items"][0]["added_at"])
        self.assertEqual(changed["track_count"], 1)
        with self.assertRaisesRegex(ValueError, "找不到曲目"):
            collections.add_track(self.conn, "整理", "qq:mid-a", server_key="foreign")
        self.assertTrue(collections.add_track(self.conn, "整理", "qq:mid-a", server_key="local")["added"])
        self.assertEqual(collections.track_memberships(self.conn, catalog.tracks(self.conn)), {
            "qq:mid-a": [
                {"collection_id": first["collection_id"], "name": "常听"},
                {"collection_id": second["collection_id"], "name": "整理"},
            ],
        })
        self.assertTrue(collections.remove_track(self.conn, "常听", "qq:mid-a")["removed"])
        self.assertFalse(collections.remove_track(self.conn, "常听", self.key)["removed"])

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
