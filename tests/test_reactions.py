import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from melo_vault import catalog, db, listening, mixes, navidrome
from tests import test_relay
from tests.test_catalog import playlist, snapshot, song


class ReactionsTest(unittest.TestCase):
    running = test_relay.RelayTest.running
    request = test_relay.RelayTest.request
    login = test_relay.RelayTest.login

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        test_relay._private(
            self.home / "listener.password", test_relay._PASSWORD + "\n"
        )
        test_relay._private(self.home / "navidrome.json", "{}")
        self.upstream = test_relay.Upstream()
        self.enterContext(
            patch.object(navidrome.Client, "from_home", return_value=self.upstream)
        )
        self.enterContext(patch.object(navidrome, "sync"))
        self.enterContext(patch.object(listening, "ingest"))
        self.enterContext(patch.object(listening, "catch_up"))
        qq = self.home / "qq.json"
        qq.write_text(
            json.dumps(
                snapshot(
                    playlists=[playlist("list-a", count=2)],
                    songs=[song("linked"), song("qq-only")],
                )
            )
        )
        with closing(db.connect(self.home)) as conn:
            catalog.import_qq(conn, qq)
            catalog.sync_tracks(
                conn,
                self.upstream.server_key,
                [
                    {"id": "own", "title": "Own recording", "starred": True},
                ],
            )
            catalog.sync_tracks(
                conn, "other-server", [{"id": "foreign", "title": "Foreign recording"}]
            )
            self.keys = {
                row["nav_id"]: row["key"]
                for row in catalog.tracks(conn)
                if row["nav_id"]
            }
        self.server = self.enterContext(self.running())
        self.token = self.login()

    def post(self, endpoint, data):
        return self.request("POST", "/api/" + endpoint, token=self.token, data=data)

    def states(self, keys, scene=""):
        status, _, result = self.post("preferences", {"keys": keys, "scene": scene})
        self.assertEqual(status, 200)
        self.assertEqual(result.keys(), {"states"})
        return result["states"]

    def feedback(self, key, action, **fields):
        status, _, result = self.post(
            "feedback", {"key": key, "action": action} | fields
        )
        self.assertEqual(status, 200)
        return result

    def test_home_and_sync_match_the_direct_playable_roster(self):
        fixture_ids = [f"fixture-{i:03}" for i in range(754)]
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(
                conn,
                self.upstream.server_key,
                [
                    {"id": nav_id, "title": f"Recording {nav_id}"}
                    for nav_id in fixture_ids
                ] + [{"id": "missing", "title": "Unavailable", "missing": True}],
            )
        status, _, home = self.request("GET", "/api/home", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(home["playable"], 755)
        self.assertEqual(len(home["items"]), 100)
        self.assertEqual(self.post("sync", {})[2], home)
        roster = {"playable_only": True, "limit": 100}
        self.assertEqual(
            self.post("mix", roster)[2], self.post("mix", roster | {"offset": 0})[2]
        )
        paged_ids = []
        for offset in (*range(0, 755, 100), 755, 800):
            with self.subTest(offset=offset):
                status, _, page = self.post("mix", roster | {"offset": offset})
                self.assertEqual(status, 200)
                self.assertEqual(page["offset"], offset)
                self.assertEqual(page["total"], 755)
                self.assertEqual(page["tracks"], home["tracks"])
                length = max(0, min(100, 755 - offset))
                self.assertEqual(page["playable_count"], length)
                self.assertEqual(len(page["items"]), length)
                if offset == 0:
                    self.assertEqual(page["items"], home["items"])
                self.assertTrue(all(item["playable"] for item in page["items"]))
                paged_ids.extend(item["nav_id"] for item in page["items"])
        self.assertCountEqual(paged_ids, ["own", *fixture_ids])
        keys = [item["key"] for item in home["items"]]
        self.assertEqual(
            self.states(keys), {key: {"global": [], "scene": []} for key in keys}
        )

    def test_direct_playable_paging_with_an_empty_current_library(self):
        with closing(db.connect(self.home)) as conn:
            catalog.sync_tracks(
                conn, self.upstream.server_key,
                [{"id": "own", "title": "Own recording", "missing": True}],
            )
        status, _, page = self.post("mix", {"playable_only": True, "offset": 0})
        self.assertEqual(status, 200)
        self.assertEqual(page, {
            "items": [], "warnings": [], "scene": "", "playable_count": 0,
            "offset": 0, "total": 0, "tracks": 3,
        })

    def test_offset_requires_a_nonnegative_integer_in_direct_playable_mode(self):
        for invalid in (-1, True, "0", 0.5, None):
            with self.subTest(offset=invalid):
                status, _, _ = self.post("mix", {"playable_only": True, "offset": invalid})
                self.assertEqual(status, 400)
        for source in ({"text": "来点轻松的歌"}, {"name": "已保存"}, {"spec": {}}):
            with self.subTest(source=source):
                status, _, _ = self.post("mix", source | {"playable_only": True, "offset": 0})
                self.assertEqual(status, 400)
        self.assertEqual(self.post("mix", {"offset": 0})[0], 400)
        self.assertEqual(self.post("mix", {"playable_only": False, "offset": 0})[0], 400)

    def test_explicit_preferences_replay_and_remove_only_the_requested_action(self):
        key = self.keys["own"]
        self.assertEqual(self.states([key]), {key: {"global": [], "scene": []}})
        self.assertEqual(
            self.feedback(key, "like", note="private fixture note"), {"ok": True}
        )
        self.assertEqual(
            self.feedback(key, "like", enabled=True), {"ok": True, "removed": False}
        )
        with closing(db.connect(self.home)) as conn:
            self.assertEqual(
                conn.execute("SELECT note FROM mix_feedback").fetchone()[0],
                "private fixture note",
            )
        self.feedback(key, "fit", scene="写代码", enabled=True)
        self.feedback(key, "snooze", scene="coding", enabled=True)
        self.assertEqual(
            self.states([key], "coding"),
            {key: {"global": ["like"], "scene": ["fit", "snooze"]}},
        )
        self.assertEqual(self.states([key]), {key: {"global": ["like"], "scene": []}})
        self.feedback(key, "dislike", enabled=True)
        self.assertEqual(
            self.feedback(key, "like", enabled=False), {"ok": True, "removed": False}
        )
        self.assertEqual(
            self.states([key], "写代码"),
            {key: {"global": ["dislike"], "scene": ["fit", "snooze"]}},
        )
        self.assertEqual(
            self.feedback(key, "dislike", enabled=False), {"ok": True, "removed": True}
        )
        self.assertEqual(
            self.feedback(key, "dislike", enabled=False), {"ok": True, "removed": False}
        )
        self.assertEqual(
            self.states([key], "coding"),
            {key: {"global": [], "scene": ["fit", "snooze"]}},
        )
        self.feedback(key, "like", enabled=True)
        self.assertEqual(self.feedback(key, "reset", scene="coding"), {"ok": True})
        self.assertEqual(
            self.states([key], "coding"), {key: {"global": ["like"], "scene": []}}
        )

    def test_expired_feedback_and_other_scenes_are_absent(self):
        key = self.keys["own"]
        self.feedback(key, "snooze", days=1, scene="coding", enabled=True)
        self.feedback(key, "fit", scene="sleep", enabled=True)

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return super().now(tz) + timedelta(days=2)

        with patch.object(mixes, "datetime", Later):
            self.assertEqual(
                self.states([key], "coding"), {key: {"global": [], "scene": []}}
            )
            self.assertEqual(
                self.states([key], "sleep"), {key: {"global": [], "scene": ["fit"]}}
            )
            self.feedback(key, "snooze", days=1, scene="coding", enabled=True)
            self.assertEqual(
                self.states([key], "coding"), {key: {"global": [], "scene": ["snooze"]}}
            )

    def test_queue_alias_resolves_after_link_and_can_remove_existing_feedback(self):
        nav_key, qq_key = self.keys["own"], "qq:linked"
        self.feedback(nav_key, "like", enabled=True)
        queued = self.request(
            "POST",
            "/api/transport",
            token=self.token,
            data={
                "action": "load",
                "device": "test",
                "label": "Test",
                "epoch": 0,
                "keys": [nav_key],
                "index": 0,
                "position_ms": 0,
                "playing": False,
                "repeat": "off",
                "shuffle": False,
            },
        )
        self.assertEqual(queued[0], 200)
        with closing(db.connect(self.home)) as conn:
            catalog.set_match(conn, "confirm", "linked", nav_key)
        status, _, queue = self.request("GET", "/api/state", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(queue["items"][0]["key"], nav_key)
        self.assertEqual(
            self.states([nav_key, qq_key]),
            {key: {"global": ["like"], "scene": []} for key in (nav_key, qq_key)},
        )
        self.assertEqual(
            self.feedback(qq_key, "like", enabled=False), {"ok": True, "removed": True}
        )
        self.assertEqual(
            self.states([nav_key, qq_key]),
            {key: {"global": [], "scene": []} for key in (nav_key, qq_key)},
        )

    def test_reversing_a_linked_like_does_not_revive_a_hidden_dislike(self):
        qq_key, source = "qq:linked", self.keys["own"]
        self.feedback(qq_key, "dislike")
        self.feedback(qq_key, "snooze", scene="coding")
        self.feedback(source, "like")
        with closing(db.connect(self.home)) as conn:
            catalog.set_match(conn, "confirm", "linked", source)
        self.assertEqual(self.states([qq_key])[qq_key]["global"], ["like"])
        result = self.feedback(qq_key, "dislike", enabled=False)
        self.assertFalse(result["removed"])
        self.assertEqual(self.states([source])[source]["global"], ["like"])
        self.assertTrue(self.feedback(source, "like", enabled=False)["removed"])
        self.assertEqual(
            self.states([qq_key, source], "coding"),
            {key: {"global": [], "scene": ["snooze"]} for key in (qq_key, source)},
        )

    def test_foreign_nav_preferences_are_hidden_even_via_a_visible_qq_alias(self):
        foreign, qq_key = self.keys["foreign"], "qq:linked"
        with closing(db.connect(self.home)) as conn:
            mixes.feedback(conn, foreign, "like", note="foreign profile note")
            catalog.set_match(conn, "confirm", "linked", foreign)
        self.assertEqual(self.states([qq_key]), {qq_key: {"global": [], "scene": []}})
        self.assertEqual(
            self.post("preferences", {"keys": [qq_key, foreign], "scene": ""})[0], 404
        )
        self.assertEqual(
            self.post("feedback", {"key": foreign, "action": "like", "enabled": False})[
                0
            ],
            404,
        )
        self.assertEqual(
            self.feedback(qq_key, "like", enabled=False), {"ok": True, "removed": False}
        )
        second = test_relay.Upstream()
        second.server_key = "other-server"
        second.username = "other-user"
        with (
            patch.object(navidrome.Client, "from_home", return_value=second),
            self.running() as server,
        ):
            token = self.login(server=server)
            status, _, result = self.request(
                "POST",
                "/api/preferences",
                token=token,
                server=server,
                data={"keys": [foreign], "scene": ""},
            )
            self.assertEqual(
                (status, result),
                (200, {"states": {foreign: {"global": ["like"], "scene": []}}}),
            )
            status, _, result = self.request(
                "POST",
                "/api/feedback",
                token=token,
                server=server,
                data={"key": qq_key, "action": "dislike", "enabled": True},
            )
            self.assertEqual((status, result), (200, {"ok": True, "removed": False}))
        self.assertEqual(self.states([qq_key]), {qq_key: {"global": [], "scene": []}})

    def test_invalid_and_unauthorized_requests(self):
        key = self.keys["own"]
        good = {"keys": [key], "scene": ""}
        self.assertEqual(self.request("POST", "/api/preferences", data=good)[0], 401)
        self.assertEqual(
            self.request(
                "POST",
                "/api/preferences",
                data=good,
                token=self.token,
                headers={"Origin": "https://example.invalid"},
            )[0],
            403,
        )
        self.assertEqual(
            self.request("GET", "/api/preferences", token=self.token)[0], 404
        )
        for invalid in (
            [],
            {"keys": [key]},
            good | {"keys": key},
            good | {"keys": [4]},
            good | {"keys": [key] * 101},
            good | {"scene": False},
            good | {"scene": "\u0000"},
            good | {"note": "unexpected"},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.post("preferences", invalid)[0], 400)
        feedback = {"key": key, "action": "like"}
        for invalid in (
            feedback | {"enabled": "false"},
            feedback | {"enabled": None},
            feedback | {"enabled": 0},
            feedback | {"action": "reset", "enabled": False},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.post("feedback", invalid)[0], 400)
        self.assertEqual(
            self.request("POST", "/api/feedback", data=feedback | {"enabled": False})[
                0
            ],
            401,
        )
        self.assertEqual(self.states([]), {})
        self.assertEqual(self.states([key]), {key: {"global": [], "scene": []}})
