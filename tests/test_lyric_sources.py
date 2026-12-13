import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from melo_vault import db, lyric_sources
from melo_vault.lyric_providers import (
    AMLL,
    AMLL_INDEX,
    LRCLIB,
    PublicHTTP,
    PublicSources,
)

TTML = b"""<?xml version="1.0" encoding="utf-8"?>
<tt xmlns="http://www.w3.org/ns/ttml"><body dur="1:00"><div>
<p begin="2.0" end="4.5"><span begin="2.0" end="4.5">Synthetic phrase</span></p>
</div></body></tt>
"""
A = "1767772103410-102236122-abcd1234.ttml"
B = "1767772203410-102236122-abcd1234.ttml"


def index_record(name=A, *, title="Example & Blue", artist="Fixture", album="Release", mid=None, ncm=None):
    fields = [["musicName", [title]], ["artists", [artist]], ["album", [album]]]
    if mid:
        fields.append(["qqMusicId", [mid]])
    if ncm:
        fields.append(["ncmMusicId", [ncm]])
    return json.dumps({"metadata": fields, "rawLyricFile": name}).encode() + b"\n"


def lrclib_record(**kwargs):
    return {
        "id": 62, "trackName": "Example & Blue", "artistName": "Fixture",
        "albumName": "Release", "duration": 60, "instrumental": False,
        "syncedLyrics": "[00:03.52]Synthetic phrase", "plainLyrics": "Synthetic phrase",
    } | kwargs


class FakeHTTP:
    def __init__(self, *, index=None, ttml=None, records=None):
        self.index = index or index_record(title="Other")
        self.ttml = ttml or {A: TTML}
        self.records = records or []
        self.urls = []

    def get(self, url, limit):
        self.urls.append(url)
        if url == AMLL_INDEX:
            return self.index
        if url.startswith(AMLL + "raw-lyrics/"):
            return self.ttml[url.rsplit("/", 1)[1]]
        if url.startswith(LRCLIB + "?"):
            query = parse_qs(urlsplit(url).query)
            if set(query) != {"track_name", "artist_name"}:
                raise AssertionError(query)
            return json.dumps(self.records).encode()
        raise AssertionError(url)


class LyricsSourcesTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.root = self.work / "music"
        self.root.mkdir()
        self.home = self.work / "home"
        self.conn = db.connect(self.home)
        self.addCleanup(self.conn.close)

    def track(self, key="song", name="track.flac", title="Example & Blue", artist="Fixture",
              album="Release", duration=60, nav_path=None):
        audio = self.root / name
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"synthetic audio")
        self.conn.execute(
            """INSERT INTO nav_track
               (nav_key, server_key, nav_id, title, artists, album, duration, path)
               VALUES (?, 'fixture', ?, ?, ?, ?, ?, ?)""",
            (key, key, title, json.dumps([artist]), album, duration,
             str(audio) if nav_path is None else nav_path),
        )
        return audio

    def link_qq(self, *, key="song", title="Example & Blue", album="Release"):
        self.conn.execute("INSERT INTO qq_snapshot VALUES ('snap', '2026-01-01', 'digest')")
        with db.transaction(self.conn):
            self.conn.execute("INSERT INTO qq_song VALUES ('GoodMID', 'snap')")
            self.conn.execute(
                "INSERT INTO qq_observation VALUES ('GoodMID', 'snap', ?, ?, ?)",
                (title, json.dumps(["Fixture"]), album),
            )
        self.conn.execute("INSERT INTO match_pair VALUES ('GoodMID', ?, 'confirm')", (key,))

    def fetch(self, http, **kwargs):
        return lyric_sources.scan(
            self.conn, self.root, clients=PublicSources(http, amll_index=kwargs.get("amll_index")),
            probe_audio=kwargs.pop("probe_audio", lambda fd: lyric_sources.Probe(60, False)), **kwargs,
        )

    def status(self):
        return lyric_sources.status(self.conn, self.root)

    def test_lyrics_only_use_the_selected_backend(self):
        self.track()
        self.track(key="old", name="old.flac", title="Other")
        self.conn.execute("UPDATE nav_track SET server_key='inactive' WHERE nav_key='old'")
        with patch.object(lyric_sources.nav_transport, "configured_account") as selected:
            selected.return_value.server_key = "fixture"
            self.assertEqual(self.status()["total"], 1)
            report = self.fetch(FakeHTTP(index=index_record()))
            self.assertEqual([r["key"] for r in report["results"]], ["song"])

    def test_amll_word_timeline_can_end_before_the_instrumental_outro(self):
        self.track()
        data = TTML.replace(b'1:00', b'0:55').replace(b'4.5', b'55.0').replace(b'<p ', b'<p xmlns="" ')
        report = self.fetch(FakeHTTP(index=index_record(), ttml={A: data}))
        self.assertEqual(report["counts"]["matched"], 1)

    def test_preview_amll_install_receipt_and_rerun(self):
        audio = self.track()
        http = FakeHTTP(index=index_record())
        report = self.fetch(http)
        self.assertEqual(report["counts"]["matched"], 1)
        self.assertFalse(audio.with_suffix(".ttml").exists())
        self.assertEqual(self.status()["results"][0]["state"], "pending")
        http.urls.clear()

        report = self.fetch(http, apply=True)
        row, = report["results"]
        self.assertEqual((row["source"], row["reference"], row["kind"]), ("amll", A, "word"))
        self.assertEqual(audio.with_suffix(".ttml").read_bytes(), TTML)
        self.assertEqual(audio.read_bytes(), b"synthetic audio")
        self.assertEqual(http.urls, [AMLL_INDEX, AMLL + "raw-lyrics/" + A])
        self.assertEqual(self.status()["results"][0]["sha256"], row["sha256"])

        http.urls.clear()
        self.assertEqual(self.fetch(http, apply=True)["counts"]["existing"], 1)
        self.assertEqual(http.urls, [])
        audio.with_suffix(".ttml").write_text("<manual />")
        self.assertEqual(self.status()["results"][0]["state"], "existing")

    def test_local_sidecar_embedded_and_bad_paths_never_query(self):
        local = self.track(key="1", name="local.flac", nav_path="local.flac")
        local.with_suffix(".elrc").write_text("manual")
        self.track(key="2", name="embedded.flac")
        self.track(key="3", name="traversal.flac", nav_path="../remote.flac")
        self.track(key="4", name="link.flac")
        outside = self.work / "external.flac"
        outside.write_bytes(b"outside")
        (self.root / "link.flac").unlink()
        (self.root / "link.flac").symlink_to(outside)
        self.track(key="5", name="outside.flac", nav_path=str(outside))
        self.track(key="6", name="sidecar.flac").with_suffix(".lrc").symlink_to(self.work / "missing")
        self.track(key="7", name="moved.flac", nav_path="escape/external.flac")
        (self.root / "escape").symlink_to(self.work, target_is_directory=True)
        http = FakeHTTP()
        result = self.fetch(http, apply=True, probe_audio=lambda fd: lyric_sources.Probe(60, True))
        self.assertEqual(result["counts"], {"existing": 1, "embedded": 1, "unsafe_or_missing": 5, "pending": 0})
        self.assertEqual(http.urls, [])
        self.assertEqual(local.with_suffix(".elrc").read_text(), "manual")
        self.assertEqual(self.status()["counts"]["embedded"], 1)

    def test_amll_exact_mid_uses_latest_revision_with_compatible_recording(self):
        audio = self.track()
        self.link_qq()
        http = FakeHTTP(index=index_record(mid="GoodMID") + index_record(B, mid="GoodMID"),
                        ttml={A: TTML, B: TTML.replace(b"phrase", b"updated phrase")})
        fetched = self.fetch(http, apply=True)["results"][0]
        self.assertEqual((fetched["evidence"], fetched["reference"]), ("qq_mid", B))
        self.assertIn(b"updated phrase", audio.with_suffix(".ttml").read_bytes())

    def test_qq_link_does_not_override_incompatible_versions(self):
        self.track(title="Example & Blue (Live)")
        self.link_qq()
        http = FakeHTTP(index=index_record(mid="GoodMID"), records=[lrclib_record()])
        row, = self.fetch(http, apply=True)["results"]
        self.assertEqual(row["state"], "unmatched")
        self.assertEqual(len(http.urls), 2)

    def test_amll_ambiguity_and_ttml_rejection_fall_back_to_lrclib(self):
        for bad_index, payload, diagnostic in (
            (index_record(ncm="1") + index_record(B, ncm="2"), TTML, "amll:ambiguous"),
            (index_record(), TTML.replace(b'1:00', b'1:20'), "amll:invalid_ttml"),
            (index_record(), b'<!DOCTYPE tt [<!ENTITY a SYSTEM "file:///secret">]>' + TTML[39:],
             "amll:invalid_ttml"),
            (index_record(), TTML.replace(b"<div>", b'<div src="https://evil.invalid/x">'), "amll:invalid_ttml"),
            (index_record(), TTML.replace(b' dur="1:00"', b''), "amll:invalid_ttml"),
        ):
            with self.subTest(diagnostic=diagnostic, index=bad_index):
                if not self.conn.execute("SELECT 1 FROM nav_track").fetchone():
                    self.track()
                http = FakeHTTP(index=bad_index, ttml={A: payload}, records=[lrclib_record()])
                row, = self.fetch(http)["results"]
                self.assertEqual(row["source"], "lrclib")
                self.assertIn(diagnostic, row["diagnostics"])
                self.assertNotIn("Synthetic phrase", json.dumps(row))

    def test_lrclib_checks_album_duration_artist_and_ambiguity(self):
        self.track()
        for options, expected in (
            ([lrclib_record(albumName="Release (Live)")], "unmatched"),
            ([lrclib_record(duration=75)], "unmatched"),
            ([lrclib_record(artistName="Fixture Cover Artist")], "unmatched"),
            ([lrclib_record(trackName="Example & Blue (Cover)")], "unmatched"),
            ([lrclib_record(), lrclib_record(id=63)], "unmatched"),
            ([lrclib_record(), lrclib_record(id=63, duration=90)], "matched"),
        ):
            with self.subTest(options=options):
                row, = self.fetch(FakeHTTP(records=options), source="lrclib")["results"]
                self.assertEqual(row["state"], expected)
        plain = lrclib_record(syncedLyrics="[01:25]Outside", plainLyrics="Plain fixture")
        report = self.fetch(FakeHTTP(records=[plain]), source="lrclib", apply=True)
        self.assertEqual(report["results"][0]["kind"], "plain")
        self.assertEqual((self.root / "track.lrc").read_text(), "Plain fixture\n")

    def test_cached_index_names_are_validated(self):
        self.track()
        path = self.work / "raw-lyrics-index.jsonl"
        path.write_bytes(index_record("../../../other.ttml") + index_record())
        http = FakeHTTP()
        report = self.fetch(http, source="amll", amll_index=path)
        self.assertEqual(report["counts"]["matched"], 1)
        self.assertEqual(http.urls, [AMLL + "raw-lyrics/" + A])

    def test_limit_progress_new_tracks_and_failures(self):
        self.track(key="a", name="a.flac")
        self.track(key="b", name="b.flac")
        http = FakeHTTP()
        first = self.fetch(http, apply=True, limit=1, source="lrclib")
        self.assertEqual(first["counts"], {"pending": 1, "unmatched": 1})
        checkpoint = self.status()["results"][0]
        self.assertEqual(checkpoint["state"], "unmatched")
        self.assertGreater(checkpoint["retry_at"], checkpoint["updated_at"])
        self.track(key="c", name="c.flac")
        second = self.fetch(http, apply=True, limit=1, source="lrclib", retry=True)
        self.assertEqual(second["results"][0]["key"], "b")
        third = self.fetch(http, apply=True, limit=1, source="lrclib")
        self.assertEqual(third["counts"]["checkpointed"], 2)
        self.assertEqual(third["results"][0]["key"], "c")

    def test_provider_outage_remembers_failures_and_cooldown(self):
        self.track(key="a", name="a.flac")
        self.track(key="b", name="b.flac")
        self.track(key="c", name="c.flac")
        http = FakeHTTP()
        with patch.object(http, "get", side_effect=lyric_sources.ProviderError("rate_limited", 120)) as get:
            result = self.fetch(http, apply=True, source="lrclib")
            self.assertEqual(get.call_count, 1)
        self.assertEqual(result["counts"]["provider_error"], 3)
        rows = self.status()["results"]
        self.assertEqual(rows[0]["diagnostics"], ["lrclib:rate_limited"])
        self.assertEqual(rows[1]["diagnostics"], ["lrclib:cooldown"])
        http.urls.clear()
        self.fetch(http, source="lrclib", apply=True, retry=True)
        self.assertEqual(http.urls, [])

    def test_audio_or_manual_sidecar_change_during_request_does_not_overwrite(self):
        audio = self.track()
        http = FakeHTTP(records=[lrclib_record()])
        probe = http.get

        def add_manually(url, cap):
            audio.with_suffix(".lrc").write_text("manual")
            return probe(url, cap)

        with patch.object(http, "get", side_effect=add_manually):
            result = self.fetch(http, apply=True, source="lrclib")
        self.assertEqual(audio.with_suffix(".lrc").read_text(), "manual")
        self.assertEqual(result["results"][0]["diagnostics"], ["existing_sidecar"])
        self.assertEqual(self.status()["results"][0]["state"], "existing")

    def test_changed_audio_is_not_published(self):
        audio = self.track()
        http = FakeHTTP(index=index_record())
        lookup = http.get

        def replace(url, cap):
            if url.endswith(A):
                audio.write_bytes(b"new recording")
            return lookup(url, cap)

        with patch.object(http, "get", side_effect=replace):
            result = self.fetch(http, apply=True)
        self.assertEqual(result["results"][0]["diagnostics"], ["audio_changed"])
        self.assertFalse(audio.with_suffix(".ttml").exists())

    def test_replaced_directory_cannot_redirect_publication(self):
        audio = self.track(name="album/track.flac")
        directory = audio.parent
        outside = self.work / "other"
        outside.mkdir()
        (outside / audio.name).write_bytes(audio.read_bytes())
        http = FakeHTTP(index=index_record())
        lookup = http.get

        def replace(url, cap):
            if url.endswith(A):
                directory.rename(self.root / "relocated")
                directory.symlink_to(outside, target_is_directory=True)
            return lookup(url, cap)

        with patch.object(http, "get", side_effect=replace):
            result = self.fetch(http, apply=True)
        self.assertEqual(result["results"][0]["diagnostics"], ["publish_failed"])
        self.assertFalse((outside / "track.ttml").exists())
        self.assertFalse((self.root / "relocated" / "track.ttml").exists())

    def test_interrupted_checkpoint_retains_provenance_after_publication(self):
        audio = self.track()
        save = lyric_sources._save

        def stop_after_install(conn, library, policy, track, result):
            if result["state"] == "installed":
                raise KeyboardInterrupt
            save(conn, library, policy, track, result)

        with patch.object(lyric_sources, "_save", side_effect=stop_after_install), self.assertRaises(KeyboardInterrupt):
            self.fetch(FakeHTTP(index=index_record()), apply=True)
        self.assertEqual(audio.with_suffix(".ttml").read_bytes(), TTML)
        row, = self.status()["results"]
        self.assertEqual((row["state"], row["reference"]), ("installed", A))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "local FFmpeg is unavailable")
    def test_actual_ffprobe_detects_fixture_embedded_lyrics(self):
        audio = self.track(name="embedded.flac", duration=1)
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc", "-t", "1",
             "-metadata", "LYRICS=Synthetic phrase", str(audio)], check=True,
        )
        http = FakeHTTP()
        report = lyric_sources.scan(self.conn, self.root, apply=True, clients=PublicSources(http))
        self.assertEqual(report["results"][0]["state"], "embedded")
        self.assertFalse(audio.with_suffix(".lrc").exists())
        self.assertEqual(http.urls, [])

    def test_cli_with_fixture_provider(self):
        from melo_vault.cli import main

        audio = self.track()
        output, diagnostics = io.StringIO(), io.StringIO()
        with (
            patch.object(lyric_sources, "PublicSources", return_value=PublicSources(FakeHTTP(index=index_record()))),
            patch.object(lyric_sources, "_inspect_audio", return_value=lyric_sources.Probe(60, False)),
            redirect_stdout(output), redirect_stderr(diagnostics),
        ):
            self.assertEqual(main(["--home", str(self.home), "--json", "lyrics", "fetch",
                                   "--music-dir", str(self.root), "--limit", "1", "--apply", "--verbose"]), 0)
        self.assertEqual(json.loads(output.getvalue())["counts"]["installed"], 1)
        self.assertNotIn("Synthetic phrase", diagnostics.getvalue())
        self.assertNotIn(str(audio), diagnostics.getvalue())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--home", str(self.home), "--json", "lyrics", "status",
                                   "--music-dir", str(self.root)]), 0)
        self.assertEqual(json.loads(output.getvalue())["counts"], {"installed": 1})


class PublicHTTPTests(unittest.TestCase):
    def test_limits_retry_after_and_rejects_unapproved_urls(self):
        class Response(io.BytesIO):
            def read1(self, size):
                return self.read(size)

        class Opener:
            def __init__(self):
                self.calls = []

            def open(self, request, timeout):
                self.calls.append((request.full_url, timeout))
                if len(self.calls) == 1:
                    raise HTTPError(request.full_url, 429, "fixture", {"Retry-After": "3"}, io.BytesIO())
                return Response(b"abcd")

        opener = Opener()
        sleeper = []
        client = PublicHTTP(opener=opener, monotonic=lambda: 0, sleep=sleeper.append)
        with self.assertRaisesRegex(lyric_sources.ProviderError, "invalid_endpoint"):
            client.get("https://other.invalid/lyrics", 20)
        with self.assertRaisesRegex(lyric_sources.ProviderError, "response_too_large"):
            client.get(LRCLIB + "?track_name=Example", 3)
        self.assertEqual(sleeper, [3])
        self.assertEqual(opener.calls, [(LRCLIB + "?track_name=Example", 8)] * 2)
