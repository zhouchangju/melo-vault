"""Exercise the listener's insight, metadata, and collection routes over HTTP."""

import json
import tempfile
import tomllib
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from melo_vault import catalog, collections, db, listening, mixes, navidrome, telemetry
from tests import test_relay
from tests.test_catalog import child, snapshot, song
from tests.test_listening import STORAGE, record


class InsightsUpstream(test_relay.Upstream):
    song = {"id": "track", "title": "First", "duration": 60}

    def call(self, method, **params):
        result = super().call(method, **params)
        if method == "getSong":
            if self.song is None:
                raise navidrome.NavidromeError("Retired", code=70)
            return {"song": self.song}
        return result


class InsightsAPITest(unittest.TestCase):
    running = test_relay.RelayTest.running
    request = test_relay.RelayTest.request
    login = test_relay.RelayTest.login

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        test_relay._private(self.home / "listener.password", test_relay._PASSWORD + "\n")
        test_relay._private(self.home / "navidrome.json", "{}")
        self.upstream = InsightsUpstream()
        self.enterContext(patch.object(navidrome.Client, "from_home", return_value=self.upstream))
        self.conn = self.enterContext(closing(db.connect(self.home)))
        catalog.sync_tracks(self.conn, self.upstream.server_key, [
            {"id": "track", "title": "First", "duration": 60, "playCount": 4,
             "played": "2026-01-01T21:00:00+08:00", "path": "/private/fixture-first.flac"},
            {"id": "second", "title": "Second", "duration": 60, "playCount": 2, "starred": True},
            {"id": "third", "title": "Third", "duration": 60, "starred": True},
        ])
        catalog.sync_tracks(self.conn, "foreign-server", [{"id": "foreign", "title": "Another account"}])
        self.keys = {track["nav_id"]: track["key"] for track in catalog.tracks(self.conn)}
        self.server = self.enterContext(self.running())
        self.token = self.login()

    def event(self, event_id, **fields):
        return {
            "event_id": event_id, "track_key": self.keys["track"], "nav_id": "track",
            "started_at": "2026-01-05T12:00:00Z", "ended_at": "2026-01-05T12:01:00Z",
            "duration_ms": 60_000, "listened_ms": 60_000, "end_reason": "completed",
            "source": "catalog", "scene": "写代码", "local_hour": 23, "local_weekday": 0,
        } | fields

    def post(self, endpoint, body):
        return self.request("POST", "/api/" + endpoint, token=self.token, data=body)

    def get(self, endpoint):
        return self.request("GET", "/api/" + endpoint, token=self.token)

    def success(self, response):
        status, headers, body = response
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIsNone(headers["Access-Control-Allow-Origin"])
        return body

    def test_telemetry_requires_session_and_origin_and_is_bounded_and_idempotent(self):
        good = {"events": [self.event("first")]}
        url = "/api/telemetry"
        self.assertEqual(self.request("POST", url, data=good)[0], 401)
        self.assertEqual(self.request(
            "POST", url, data=good, token=self.token, headers={"Origin": "https://elsewhere.invalid"},
        )[0], 403)
        self.assertEqual(self.request(
            "POST", url, data=good, token=self.token, headers={"Host": "elsewhere.invalid"},
        )[0], 403)
        for invalid in (
            {}, good | {"other": True}, {"events": {}}, {"events": [self.event("one")] * 51},
            {"events": [self.event("one"), self.event("invalid", listened_ms=-1)]},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.post("telemetry", invalid)[0], 400)
        self.assertEqual(telemetry.recent_sessions(self.conn, self.upstream.server_key), [])
        _, headers, _ = self.get("home")
        scope = headers["X-Melo-Telemetry-Scope"]
        self.assertEqual(self.request(
            "POST", url, data=good, token=self.token, headers={"X-Melo-Telemetry-Scope": "obsolete"},
        )[0], 409)
        foreign = self.event("foreign", track_key=self.keys["foreign"], nav_id="foreign")
        self.assertEqual(self.success(self.request(
            "POST", url, data={"events": good["events"] + [foreign]}, token=self.token,
            headers={"X-Melo-Telemetry-Scope": scope},
        )), {"recorded": 1, "duplicate": 0, "skipped": 1})
        self.assertEqual(self.success(self.post("telemetry", good)),
                         {"recorded": 0, "duplicate": 1, "skipped": 0})
        self.assertEqual(telemetry.recent_sessions(self.conn, "foreign-server"), [])
        self.server.client = None
        self.assertEqual(self.post("telemetry", good)[0], 422)

    def test_telemetry_accepts_long_ids_and_reuses_event_ids_in_another_account(self):
        nav_id = "x" * 512
        for account in (self.upstream.server_key, "foreign-server"):
            with self.subTest(account=account):
                catalog.sync_tracks(self.conn, account, [child(nav_id, title=account)])
                track = next(row for row in catalog.tracks(self.conn, server_key=account) if row["nav_id"] == nav_id)
                client = InsightsUpstream()
                client.server_key = account
                self.server.client = client
                events = {"events": [self.event("same-id", track_key=track["key"], nav_id=nav_id)]}
                self.assertEqual(self.success(self.post("telemetry", events))["recorded"], 1)
                self.assertEqual(self.success(self.post("telemetry", events))["duplicate"], 1)
                self.assertEqual(telemetry.profile(self.conn, account)["sessions"], 1)

    def test_insights_reconcile_three_play_sources_and_sort_lists(self):
        self.assertEqual(self.request("GET", "/api/insights")[0], 401)
        storage = self.home / STORAGE
        storage.mkdir(mode=0o700, parents=True)
        at = int(datetime(2026, 1, 2, tzinfo=UTC).timestamp() * 1000)
        log = b"".join(record("scrobble", at + offset) for offset in range(5))
        (storage / "events-1.jsonl").write_bytes(log)
        listening.ingest(self.conn, self.home, self.upstream.server_key, self.upstream.username)
        key = self.keys["track"]
        mixes.feedback(self.conn, key, "like")
        mixes.feedback(self.conn, self.keys["third"], "dislike")
        mixes.annotate(self.conn, key, tags=["写代码"])
        collections.create(self.conn, "Reading", server_key=self.upstream.server_key)
        self.success(self.post("telemetry", {"events": [
            self.event("online"),
            self.event("offline", offline=True, source="offline"),
            self.event("recent", track_key=self.keys["second"], nav_id="second",
                       started_at="2026-01-06T12:00:00Z", ended_at="2026-01-06T12:01:00Z"),
        ]}))
        telemetry.record_batch(self.conn, "foreign-server", [
            self.event("foreign", track_key=self.keys["foreign"], nav_id="foreign", listened_ms=90_000),
        ])
        result = self.success(self.get("insights"))
        self.assertEqual(result["summary"], {
            "total_plays": 8, "total_listened_ms": 180_000, "offline_plays": 1,
            "liked_count": 2, "annotated_count": 1, "collections_count": 1,
            "avg_completion_rate": 1.0, "time_buckets": {"late_night": 3},
            "top_scenes": [{"scene": "coding", "plays": 3}],
        })
        second = self.keys["second"]
        self.assertEqual([row["key"] for row in result["liked_tracks"]], [second, key])
        self.assertEqual([row["key"] for row in result["recent_tracks"]], [second, key])
        self.assertEqual([(row["key"], row["play_count"]) for row in result["top_tracks"]], [(key, 6), (second, 2)])
        first = result["top_tracks"][0]
        self.assertEqual(first["last_played"], "2026-01-05T12:01:00+00:00")
        self.assertTrue(first["playable"])
        self.assertTrue(first["liked"])
        serialized = json.dumps(result)
        for private in ('"path"', "/private/", self.keys["foreign"], "foreign-server"):
            self.assertNotIn(private, serialized)

    def test_track_meta_and_annotation_add_disable_and_account_isolation(self):
        key = self.keys["track"]
        self.assertEqual(self.request("POST", "/api/track-meta", data={"keys": [key]})[0], 401)
        self.assertEqual(self.request("POST", "/api/annotations", data={"key": key, "note": "Reading"})[0], 401)
        for body in ({"keys": key}, {"keys": [4]}, {"keys": [key] * 101}, {"keys": [key], "scene": ""}):
            self.assertEqual(self.post("track-meta", body)[0], 400)
        self.assertEqual(self.post("track-meta", {"keys": [self.keys["foreign"]]})[0], 404)
        self.assertEqual(self.post("annotations", {"key": self.keys["foreign"], "tags": ["写代码"]})[0], 404)
        self.assertEqual(self.post("annotations", {"key": key, "tags": None})[0], 400)
        self.assertEqual(self.post("annotations", {"key": key, "unexpected": True})[0], 400)
        self.assertEqual(self.post("annotations", {"key": key})[0], 422)
        annotation = self.success(self.post("annotations", {
            "key": key, "tags": ["写代码"], "scene": "通勤", "note": "Focus",
        }))
        annotation_id, = annotation["annotation_ids"]
        disabled = {"key": key, "annotation_id": annotation_id, "enabled": False}
        self.assertEqual(self.post("annotations", disabled | {"enabled": 0})[0], 400)
        self.assertEqual(self.post("annotations", disabled | {"key": self.keys["second"]})[0], 404)
        self.assertEqual(self.post("annotations", disabled | {"key": self.keys["foreign"]})[0], 404)
        folder = collections.create(self.conn, "Reading", server_key=self.upstream.server_key)
        collections.add_track(self.conn, folder["collection_id"], key, server_key=self.upstream.server_key)
        self.success(self.post("telemetry", {"events": [self.event("offline", offline=True)]}))
        result = self.success(self.post("track-meta", {"keys": [key]}))["meta"][key]
        self.assertEqual(result, {
            "play_count": 5, "completion_rate": 1.0, "last_played": "2026-01-05T12:01:00+00:00", "liked": False,
            "annotations": [{"annotation_id": annotation_id, "tag": "写代码", "scene": "commute", "note": "Focus"}],
            "collections": [{"collection_id": folder["collection_id"], "name": "Reading"}],
        })
        self.assertFalse(self.success(self.post("annotations", disabled))["enabled"])
        self.assertEqual(self.success(self.post("track-meta", {"keys": [key]}))["meta"][key]["annotations"], [])
        self.assertEqual(self.success(self.get("insights"))["summary"]["annotated_count"], 0)
        self.assertTrue(self.success(self.post("annotations", disabled | {"enabled": True}))["enabled"])

    def test_collections_crud_and_account_scoped_members(self):
        self.assertEqual(self.request("GET", "/api/collections")[0], 401)
        self.assertEqual(self.request("POST", "/api/collections", data={"action": "create", "name": "R"})[0], 401)
        self.assertEqual(self.success(self.get("collections")), {"collections": []})
        for invalid in (
            {"action": "create"}, {"action": "create", "name": "Reading", "key": 4}, {"action": []},
        ):
            self.assertEqual(self.post("collections", invalid)[0], 400)
        first = self.success(self.post("collections", {"action": "create", "name": "Reading", "description": "Quiet"}))
        collection_id = first["collection_id"]
        folder = {"collection_id": collection_id}
        track = folder | {"key": self.keys["track"]}
        self.assertEqual(self.post("collections", {"action": "create", "name": "Reading"})[0], 422)
        self.assertEqual(self.post("collections/tracks", folder | {"key": "other"})[0], 400)
        self.assertEqual(self.post("collections/tracks", {"collection_id": "unknown"})[0], 404)
        renamed = self.success(self.post("collections", folder | {"action": "rename", "name": "Writing"}))
        self.assertEqual(renamed["collections"][0]["description"], "Quiet")
        self.assertEqual(renamed["collections"][0]["name"], "Writing")
        for action in ("add", "remove"):
            self.assertEqual(self.post("collections", folder | {"action": action, "key": self.keys["foreign"]})[0], 404)
        self.assertTrue(self.success(self.post("collections", track | {"action": "add", "note": "First cut"}))["added"])
        with db.transaction(self.conn):
            self.conn.execute(
                "INSERT INTO user_collection_item VALUES (?, ?, ?, ?)",
                (collection_id, self.keys["foreign"], "2026-01-05T12:00:00Z", "stale fixture"),
            )
        items = self.success(self.post("collections/tracks", folder))
        self.assertEqual(items["collection"]["name"], "Writing")
        listed, = self.success(self.get("collections"))["collections"]
        insight_folder, = self.success(self.get("insights"))["collections"]
        self.assertEqual(listed, insight_folder)
        self.assertEqual(listed, items["collection"])
        self.assertEqual(listed["track_count"], len(items["items"]))
        row, = items["items"]
        self.assertEqual((row["key"], row["note"], row["play_count"]), (self.keys["track"], "First cut", 4))
        self.assertNotIn("path", row)
        self.assertTrue(self.success(self.post("collections", track | {"action": "remove"}))["removed"])
        self.assertEqual(self.success(self.post("collections/tracks", folder))["items"], [])
        self.assertTrue(self.success(self.post("collections", folder | {"action": "delete"}))["deleted"])
        self.assertEqual(self.success(self.get("collections")), {"collections": []})

    def test_collection_owner_is_required_for_read_and_mutation(self):
        created = self.success(self.post("collections", {"action": "create", "name": "Shared name"}))
        collection = {"collection_id": created["collection_id"]}
        self.success(self.post("collections", collection | {"action": "add", "key": self.keys["track"]}))

        other = InsightsUpstream()
        other.server_key = "foreign-server"
        self.server.client = other
        self.assertEqual(self.success(self.get("collections")), {"collections": []})
        self.assertEqual(self.success(self.get("insights"))["collections"], [])
        self.assertEqual(self.post("collections/tracks", collection)[0], 404)
        for change in (
            {"action": "rename", "name": "Other"},
            {"action": "delete"},
            {"action": "add", "key": self.keys["foreign"]},
            {"action": "remove", "key": self.keys["foreign"]},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.post("collections", collection | change)[0], 404)
        same_name = self.success(self.post("collections", {"action": "create", "name": "Shared name"}))
        self.assertNotEqual(same_name["collection_id"], collection["collection_id"])
        self.server.client = self.upstream
        folder = self.success(self.post("collections/tracks", collection))
        self.assertEqual(folder["collection"]["name"], "Shared name")
        self.assertEqual([row["key"] for row in folder["items"]], [self.keys["track"]])

    def test_foreign_qq_alias_feedback_does_not_enter_owner_history_or_evidence(self):
        owner = self.upstream.server_key
        catalog.sync_tracks(self.conn, owner, [child("linked")])
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[song("shared")])))
        catalog.import_qq(self.conn, qq)
        key = "qq:shared"
        self.success(self.post("feedback", {"key": key, "action": "fit", "scene": "coding", "note": "Owner"}))
        other = InsightsUpstream()
        other.server_key = "foreign-server"
        self.server.client = other
        self.success(self.post("feedback", {"key": key, "action": "like", "scene": "commute", "note": "Other"}))
        self.assertEqual([row["note"] for row in mixes.feedback_history(self.conn, key, server_key=owner)], ["Owner"])
        self.assertEqual([row["note"] for row in mixes.feedback_history(self.conn, key, server_key=other.server_key)],
                         ["Other"])
        tracks = catalog.tracks(self.conn, server_key=owner)
        evidence = mixes.collect_evidence(self.conn, tracks, mixes.MixSpec(), datetime.now(UTC), server_key=owner)
        self.assertEqual(evidence[key].feedback_history_count, 1)

    def test_recycled_or_retired_upstream_id_keeps_local_feedback_and_star_untouched(self):
        for upstream_song in ({"id": "track", "title": "Different recording"}, None):
            with self.subTest(upstream_song=upstream_song):
                self.upstream.song = upstream_song
                key = self.keys["track"]
                for action, existing_star in (("like", 0), ("dislike", 1)):
                    with db.transaction(self.conn):
                        self.conn.execute("UPDATE nav_track SET starred = ? WHERE nav_key = ?", (existing_star, key))
                    self.upstream.calls.clear()
                    result = self.success(self.post("feedback", {"key": key, "action": action}))
                    self.assertEqual(result, {"ok": True})
                    self.assertEqual(self.upstream.calls, [("getSong", {"id": "track"})])
                    self.assertEqual(self.conn.execute(
                        "SELECT starred FROM nav_track WHERE nav_key = ?", (key,),
                    ).fetchone()[0], existing_star)
                    states = self.success(self.post("preferences", {"scene": "", "keys": [key]}))["states"]
                    self.assertEqual(states[key]["global"], [action])

    def test_global_feedback_syncs_stars_and_upstream_failure_keeps_local_feedback(self):
        key = self.keys["track"]

        def starred():
            return self.conn.execute("SELECT starred FROM nav_track WHERE nav_key = ?", (key,)).fetchone()[0]

        def feedback(action, **fields):
            return self.success(self.post("feedback", {"key": key, "action": action} | fields))

        self.assertEqual(feedback("like", scene="通勤"), {"ok": True})
        self.assertEqual(self.upstream.calls, [])
        self.assertEqual(feedback("like"), {"ok": True})
        self.assertEqual(self.upstream.calls[-1], ("star", {"id": "track"}))
        self.assertEqual(starred(), 1)
        self.assertEqual(feedback("like", enabled=False), {"ok": True, "removed": True})
        self.assertEqual(self.upstream.calls[-1], ("unstar", {"id": "track"}))
        self.assertEqual(starred(), 0)
        previous = self.upstream.calls[:]
        self.assertEqual(feedback("like", enabled=False), {"ok": True, "removed": False})
        self.assertEqual(self.upstream.calls, previous)
        feedback("like", enabled=True)
        feedback("dislike", enabled=True)
        self.assertEqual(self.upstream.calls[-1], ("unstar", {"id": "track"}))
        self.assertEqual(starred(), 0)
        self.upstream.fail = True
        self.assertEqual(feedback("like", enabled=True), {"ok": True, "removed": False})
        self.assertEqual(starred(), 0)
        states = self.success(self.post("preferences", {"scene": "", "keys": [key]}))["states"]
        self.assertEqual(states[key]["global"], ["like"])

    def test_telemetry_script_is_served_and_packaged_for_the_offline_shell(self):
        status, headers, script = self.request("GET", "/telemetry.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/javascript; charset=utf-8")
        self.assertIn(b"window.meloTelemetry", script)
        status, _, worker = self.request("GET", "/sw.js")
        self.assertEqual(status, 200)
        self.assertIn(b'"/telemetry.js"', worker)
        self.assertIn(b'"melo-shell-v8"', worker)
        root = Path(__file__).resolve().parents[1]
        with (root / "pyproject.toml").open("rb") as stream:
            data = tomllib.load(stream)["tool"]["setuptools"]["package-data"]["melo_vault"]
        self.assertIn("web/telemetry.js", data)

    def test_shared_qq_feedback_and_annotations_stay_isolated_across_accounts(self):
        owner = self.upstream.server_key
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[song("shared")])))
        catalog.import_qq(self.conn, qq)
        key = "qq:shared"

        self.assertEqual(self.success(self.post("feedback", {"key": key, "action": "like", "enabled": True})),
                         {"ok": True, "removed": False})
        created = self.success(self.post("annotations", {"key": key, "tags": ["写代码"], "note": "Owner secret"}))
        annotation_id = created["annotation_ids"][0]

        other = InsightsUpstream()
        other.server_key = "foreign-server"
        self.server.client = other
        self.assertEqual(self.success(self.post("feedback", {"key": key, "action": "like", "enabled": True})),
                         {"ok": True, "removed": False})
        self.assertEqual(len(mixes.feedback_history(self.conn, key, server_key=owner)), 1)
        self.assertEqual(len(mixes.feedback_history(self.conn, key, server_key=other.server_key)), 1)
        meta = self.success(self.post("track-meta", {"keys": [key]}))["meta"][key]
        self.assertEqual(meta["annotations"], [])
        self.assertEqual(
            self.post("annotations", {"key": key, "annotation_id": annotation_id, "enabled": False})[0], 404,
        )
        self.server.client = self.upstream
        owner_meta = self.success(self.post("track-meta", {"keys": [key]}))["meta"][key]
        self.assertEqual([row["annotation_id"] for row in owner_meta["annotations"]], [annotation_id])
        self.assertEqual(mixes.annotations(self.conn, key), [])
        with self.assertRaisesRegex(ValueError, "找不到此曲目的标注"):
            mixes.set_annotation_enabled(self.conn, key, annotation_id, enabled=False)
        self.assertEqual(len(mixes.annotations(self.conn, key, server_key=owner)), 1)

        nav_key = self.keys["track"]
        mixes.feedback(self.conn, nav_key, "like")
        self.assertEqual(
            self.success(self.post("preferences", {"keys": [nav_key], "scene": ""}))["states"][nav_key]["global"],
            ["like"],
        )
        self.assertEqual(
            self.success(self.post("feedback", {"key": nav_key, "action": "like", "enabled": False})),
            {"ok": True, "removed": True},
        )
        self.assertEqual(
            self.success(self.post("preferences", {"keys": [nav_key], "scene": ""}))["states"][nav_key]["global"],
            [],
        )

    def test_unconfigured_relay_mix_does_not_leak_another_accounts_collections_or_telemetry(self):
        owner = self.upstream.server_key
        qq = self.home / "qq.json"
        qq.write_text(json.dumps(snapshot(songs=[song("shared")])))
        catalog.import_qq(self.conn, qq)
        key = "qq:shared"
        folder = collections.create(self.conn, "写代码", server_key=owner)
        collections.add_track(self.conn, folder["collection_id"], key, server_key=owner)
        self.success(self.post("telemetry", {"events": [
            self.event("ev-owner", track_key=key, nav_id=None, scene="coding"),
            self.event("ev-owner-2", track_key=key, nav_id=None, scene="coding"),
        ]}))
        self.server.client = None
        result = self.success(self.post("mix", {"spec": {"scene": "coding", "limit": 5}}))
        row = next(item for item in result["items"] if item["key"] == key)
        self.assertFalse(any("写代码" in reason or "完整收听" in reason for reason in row["reasons"]))
