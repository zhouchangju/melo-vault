import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from melo_vault import catalog, db, navidrome
from tests.test_nav_connector import SyntheticNav


class PublicationIntegrity(unittest.TestCase):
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
