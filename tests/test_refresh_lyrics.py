import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "refresh_lyrics.py"
MELO = r'''
import hashlib
import json
import os
from pathlib import Path
import sys

fixture = Path(os.environ["REFRESH_FIXTURE"])
control = json.loads((fixture / "control.json").read_text())
args = sys.argv[1:]
assert args[:3] == ["--home", str(fixture / "home"), "--json"], args
args = args[3:]
command = " ".join(args[:2]) if args[0] != "search" else "search"
with (fixture / "calls").open("a") as log:
    log.write(command + "\n")
if command in control["fail"]:
    sys.exit(9)
rows = control["catalog"]
music = str(fixture / "library")
if command == "nav sync":
    assert args == ["nav", "sync"], args
    result = {"available": len(rows)}
elif command == "lyrics fetch":
    assert args[:5] == ["lyrics", "fetch", "--music-dir", music, "--apply"], args
    assert args[5:] and all(k.startswith("--recording=") for k in args[5:])
    result = {"applied": True}
elif command == "lyrics status":
    assert args == ["lyrics", "status", "--music-dir", music], args
    result = {"results": [
        {"key": row["nav_key"], "path_id": hashlib.sha256(os.fsencode(row["path"].removeprefix(music + "/"))).hexdigest(), "state": control["states"].get(row["nav_key"], "unmatched")}
        for row in rows
    ]}
else:
    raise AssertionError(args)
print(json.dumps(result))
'''
SYNC = r'''
import json
import os
from pathlib import Path
import sys

fixture = Path(os.environ["REFRESH_FIXTURE"])
assert sys.argv[1:] == [
    "--target", "private-storage", "--music-dir", str(fixture / "library"), "--apply",
], sys.argv
with (fixture / "calls").open("a") as log:
    log.write("sync originals\n")
if "sync originals" in json.loads((fixture / "control.json").read_text())["fail"]:
    sys.exit(1)
'''


class RefreshLyricsTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.library = self.root / "library"
        self.library.mkdir()
        self.home = self.root / "home"
        self.script = self.root / SCRIPT.name
        shutil.copyfile(SCRIPT, self.script)
        (self.root / "sync_originals.py").write_text(SYNC)
        self.melo = self.root / "melo"
        self.melo.write_text(f"#!{sys.executable}\n" + MELO)
        self.melo.chmod(0o700)
        self.calls_file = self.root / "calls"
        self.control = self.root / "control.json"
        self.configure()

    def configure(self, rows=(), states=None, fail=()):
        catalog = [
            {"title": title, "path": path, "nav_id": key, "nav_key": key, "missing": False}
            for key, title, path in rows
        ]
        self.control.write_text(json.dumps({"catalog": catalog, "states": states or {}, "fail": fail}))

    def invoke(self, *args, exit_code=0):
        result = subprocess.run(
            [sys.executable, str(self.script), "--home", str(self.home),
             "--music-dir", str(self.library), "--melo", str(self.melo),
             "--settle-seconds", "0", *args],
            check=False, env=dict(os.environ, REFRESH_FIXTURE=str(self.root)),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return result

    def take_calls(self):
        if not self.calls_file.exists():
            return []
        calls = self.calls_file.read_text().splitlines()
        self.calls_file.unlink()
        return calls

    def track(self, name, data=b"synthetic audio"):
        path = self.library / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
        return path

    def test_preview_and_baseline_make_no_external_calls(self):
        self.track("Old.mp3")
        self.assertIn("changed=1", self.invoke().stdout)
        self.assertFalse(self.home.exists())
        self.assertIn("baseline=1", self.invoke("--baseline").stdout)
        self.invoke("--baseline", exit_code=1)
        self.invoke("--apply")
        self.assertEqual(self.take_calls(), [])
        self.assertEqual((self.home / "lyrics-refresh.json").stat().st_mode & 0o777, 0o600)

    def test_new_files_use_paths_and_misses_checkpoint(self):
        self.invoke("--baseline")
        new_file = self.track("子目录/audiobytes.FLAC")
        # A same-title item with the wrong path cannot make this file visible.
        self.configure([("wrong", "Track", "other.flac")])
        self.invoke("--apply")
        self.invoke("--apply", exit_code=1)
        self.assertEqual(self.take_calls()[:2], ["nav sync", "lyrics status"])
        self.configure([
            ("wrong", "Track", "other.flac"), ("right", "Track", str(new_file)),
        ], states={"wrong": "provider_error"})
        self.assertIn("processed=1", self.invoke("--apply").stdout)
        self.assertEqual(self.take_calls(), [
            "nav sync", "lyrics status", "lyrics fetch", "lyrics status",
        ])
        self.invoke("--apply")
        self.assertEqual(self.take_calls(), [])

    def test_waits_for_quiet_file_and_ignores_partial_and_symlink_files(self):
        self.invoke("--baseline")
        self.track("Growing.mp3")
        self.track("Empty.FLAC", b"")
        self.track("Other.mp3.partial")
        self.track("._Other.mp3")
        outside = self.root / "Outside.mp3"
        outside.touch()
        (self.library / "Link.mp3").symlink_to(outside)
        (self.library / "Folder").symlink_to(self.root, target_is_directory=True)
        self.configure([("new", "Growing", "Growing.mp3")])
        self.invoke("--apply")
        self.track("Growing.mp3", b"longer audio")
        self.invoke("--apply")
        self.invoke("--apply", "--settle-seconds", "999999")
        self.assertEqual(self.take_calls(), [])
        self.assertIn("processed=1 deferred=1", self.invoke("--apply").stdout)
        self.assertEqual(self.take_calls().count("lyrics fetch"), 1)
        self.invoke("--apply")
        self.assertEqual(self.take_calls(), [])

    def test_replacement_retries_nav_and_lyric_failures(self):
        self.track("Track.mp3")
        self.invoke("--baseline")
        self.track("Track.mp3", b"new synthetic bytes")
        row = ("key", "Track", "Track.mp3")
        self.invoke("--apply")
        self.configure([row], fail=["nav sync"])
        self.invoke("--apply", exit_code=1)
        self.assertEqual(self.take_calls(), ["nav sync"])
        self.configure([row], fail=["lyrics fetch"])
        self.invoke("--apply", exit_code=1)
        self.assertEqual(self.take_calls(), ["nav sync", "lyrics status", "lyrics fetch"])
        self.configure([row], states={"key": "provider_error"})
        self.invoke("--apply", exit_code=1)
        self.assertIn("lyrics status", self.take_calls())
        self.configure([row], states={"key": "installed"})
        self.invoke("--apply")
        self.assertIn("lyrics status", self.take_calls())
        self.invoke("--apply")
        self.assertEqual(self.take_calls(), [])

    def test_remote_needs_explicit_matching_target_and_retries_only_remote(self):
        target = ("--target", "private-storage")
        self.invoke("--apply", *target, exit_code=1)
        self.invoke("--baseline", *target)
        self.invoke("--apply", *target)
        self.assertEqual(self.take_calls(), [])
        self.track("New.mp3")
        row = ("new", "New", "New.mp3")
        self.configure([row], fail=["sync originals"])
        self.invoke("--apply", *target)
        self.assertEqual(self.take_calls(), [])
        self.invoke("--apply", *target, exit_code=1)
        self.assertEqual(self.take_calls(), [
            "nav sync", "lyrics status", "lyrics fetch", "lyrics status", "sync originals",
        ])
        self.invoke("--apply")
        self.invoke("--apply", "--target", "different-storage", exit_code=1)
        self.assertEqual(self.take_calls(), [])
        self.configure([row])
        self.invoke("--apply", *target)
        self.assertEqual(self.take_calls(), ["sync originals"])
        self.invoke("--apply", *target)
        self.assertEqual(self.take_calls(), [])

    def test_rejects_replacing_the_baselined_source(self):
        self.track("Old.mp3")
        target = ("--target", "private-storage")
        self.invoke("--baseline", *target)
        self.library.rename(self.root / "former")
        self.library.mkdir()
        self.track("New.mp3")
        self.invoke("--apply", *target, exit_code=1)
        self.assertEqual(self.take_calls(), [])


if __name__ == "__main__":
    unittest.main()
