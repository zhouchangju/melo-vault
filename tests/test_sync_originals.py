import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import sync_originals as original

SCRIPT = Path(original.__file__).resolve()
SSH_STUB = r"""
import os
import runpy
import sys
from pathlib import Path

root = Path(os.environ["SYNC_FIXTURE"])
helper = runpy.run_path(os.environ["SYNC_SCRIPT"])
args = sys.argv[1:]
assert {"-T", "BatchMode=yes", "StrictHostKeyChecking=yes", "ClearAllForwardings=yes",
        "ForwardAgent=no", "ForwardX11=no", "Tunnel=no"} <= set(args)
assert args[-3:-1] == ["--", "test-user@music-storage"]
command = args[-1]
assert command.startswith(helper["REMOTE_RECEIVER"])
flags = command.removeprefix(helper["REMOTE_RECEIVER"]).split()
assert flags in ([], ["--apply"], ["--apply", "--retry-refresh"])

def refresh():
    with (root / "hook-log").open("a") as log:
        log.write("refresh\n")
    if (root / "fail-refresh").exists():
        raise helper["SyncError"]("fixture refresh failed. Retry with --apply --retry-refresh")

try:
    helper["receive"](
        sys.stdin.buffer, sys.stdout.buffer, root_path=root / "remote",
        owner=(os.getuid(), os.getgid()), apply="--apply" in flags,
        retry="--retry-refresh" in flags, refresh=refresh, reserve=65536,
    )
except (ValueError, OSError, helper["SyncError"]) as exc:
    sys.exit(str(exc))
"""


class SyncOriginalsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.fixture = Path(temp.name).resolve()
        self.source = self.fixture / "local"
        self.source.mkdir()
        self.remote = self.fixture / "remote"
        self.remote.mkdir()
        self.remote.chmod(original.DIRECTORY_MODE)
        self.owner = (os.getuid(), os.getgid())
        self.hook_log = self.fixture / "hook-log"
        stub = self.fixture / "ssh"
        stub.write_text(f"#!{sys.executable}\n{SSH_STUB}", encoding="utf-8")
        stub.chmod(0o700)
        self.env = {
            **os.environ,
            "PATH": f"{self.fixture}{os.pathsep}{os.environ['PATH']}",
            "SYNC_FIXTURE": str(self.fixture),
            "SYNC_SCRIPT": str(SCRIPT),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def command(self, *flags):
        return [sys.executable, str(SCRIPT), "--target", "test-user@music-storage",
                "--music-dir", str(self.source), *flags]

    def sync(self, *flags):
        return subprocess.run(
            self.command(*flags), env=self.env, capture_output=True, text=True, timeout=15, check=False
        )

    def assert_success(self, run):
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_same_stem_lyric_sidecars_transfer_without_overwriting_manual_lyrics(self):
        name = "白昼"
        tracks = {
            f"{name}.flac": b"fixture audio",
            f"{name}.ttml": "<p>云 开</p>".encode(),
            f"{name}.elrc": "[00:01]<00:01>云 <00:02>开".encode(),
            f"{name}.lrc": "[00:01]云 开".encode(),
        }
        for filename, content in tracks.items():
            (self.source / filename).write_bytes(content)
        (self.source / "orphan.lrc").write_text("no matching audio")
        manual = self.remote / f"{name}.lrc"
        manual.write_text("manual lyric")

        preview = self.sync()
        self.assertEqual(preview.returncode, 1, preview.stderr)
        self.assertIn("missing=3 identical=0 conflict=1 added=0", preview.stdout)
        self.assertFalse(self.hook_log.exists())

        applied = self.sync("--apply")
        self.assertEqual(applied.returncode, 1, applied.stderr)
        self.assertIn("missing=0 identical=0 conflict=1 added=3", applied.stdout)
        self.assertEqual(set(os.listdir(self.remote)), set(tracks))
        for filename, content in tracks.items():
            if filename != manual.name:
                self.assertEqual((self.remote / filename).read_bytes(), content)
        self.assertEqual(manual.read_text(), "manual lyric")
        self.assertEqual(self.hook_log.read_text(), "refresh\n")

    def test_audio_conflict_does_not_install_lyrics_for_a_different_recording(self):
        (self.source / "demo.flac").write_bytes(b"local")
        (self.remote / "demo.flac").write_bytes(b"other")
        (self.source / "demo.lrc").write_text("[00:01]Local")
        result = self.sync("--apply")
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.remote / "demo.lrc").exists())
        self.assertFalse(self.hook_log.exists())

    def test_receiver_rejects_non_utf8_lyric_sidecar(self):
        content = b"[00:01]\xe4\xb8"
        request = {"path": "title.ttml", "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        with self.assertRaisesRegex(original.SyncError, "lyric sidecar is not UTF-8"):
            self.receive(request, content, reserve=0)
        self.assertEqual(os.listdir(self.remote), [])

    def test_preview_apply_and_repeat_preserve_names_and_bytes(self):
        album_name = "现场 Cafe\u0301"
        track_name = "白昼 '01' #1.FLAC"
        album = self.source / album_name
        album.mkdir()
        track = album / track_name
        content = bytes(range(256)) * 5000
        track.write_bytes(content)
        (album / "cover.JPEG").write_bytes(b"cover")
        (album / "concert photo.jpg").write_bytes(b"unrelated")
        (album / "lyrics.txt").write_text("lyrics")
        (album / "._duplicate.flac").write_bytes(b"AppleDouble")
        (self.remote / "other.wav").write_bytes(b"other")
        original_mtime = track.stat().st_mtime_ns

        preview = self.sync()
        self.assert_success(preview)
        self.assertIn("missing=2", preview.stdout)
        self.assertEqual(os.listdir(self.remote), ["other.wav"])
        self.assertFalse(self.hook_log.exists())

        applied = self.sync("--apply")
        self.assert_success(applied)
        self.assertIn("added=2", applied.stdout)
        self.assertIn("library refreshed", applied.stdout)
        self.assertIn(album_name, os.listdir(self.remote))
        synced_album = self.remote / album_name
        self.assertCountEqual(os.listdir(synced_album), [track_name, "cover.JPEG"])
        self.assertEqual((synced_album / track_name).read_bytes(), content)
        self.assertEqual((synced_album / "cover.JPEG").read_bytes(), b"cover")
        self.assertEqual(stat.S_IMODE(synced_album.stat().st_mode), 0o2750)
        info = (synced_album / track_name).stat()
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o640)
        self.assertEqual((info.st_uid, info.st_gid), self.owner)
        self.assertEqual((self.remote / "other.wav").read_bytes(), b"other")
        self.assertEqual(track.read_bytes(), content)
        self.assertEqual(track.stat().st_mtime_ns, original_mtime)

        repeat = self.sync("--apply")
        self.assert_success(repeat)
        self.assertIn("identical=2", repeat.stdout)
        self.assertEqual((synced_album / track_name).stat().st_ino, info.st_ino)
        self.assertEqual(self.hook_log.read_text(), "refresh\n")

    def test_conflict_leaves_existing_content_and_adds_other_tracks(self):
        (self.source / "a.m4a").write_bytes(b"old")
        (self.source / "b.alac").write_bytes(b"new")
        conflict = self.remote / "a.m4a"
        conflict.write_bytes(b"now")

        run = self.sync("--apply")

        self.assertEqual(run.returncode, 1)
        self.assertIn('conflict: "a.m4a"', run.stdout)
        self.assertEqual(conflict.read_bytes(), b"now")
        self.assertEqual((self.remote / "b.alac").read_bytes(), b"new")
        self.assertEqual(self.hook_log.read_text(), "refresh\n")

    def test_empty_or_growing_song_is_never_installed(self):
        track = self.source / "still-writing.mp3"
        track.touch()
        self.assertNotEqual(self.sync("--apply").returncode, 0)
        self.assertFalse((self.remote / track.name).exists())
        track.write_bytes(b"first")
        command = [str(self.fixture / "ssh"), *original.ssh_command(
            "test-user@music-storage", apply=True, retry=False
        )[1:]]
        send = original.send_message

        def grow(stream, message):
            with track.open("ab") as f:
                f.write(b"second")
            send(stream, message)

        with (
            patch.dict(os.environ, self.env), patch.object(original, "send_message", grow),
            self.assertRaisesRegex(original.SyncError, "changed"),
        ):
            original.sync(command, self.source, apply=True, retry=False)
        self.assertFalse((self.remote / track.name).exists())
        self.assertFalse(self.hook_log.exists())

    def test_normal_apply_recovers_failed_refresh(self):
        (self.source / "track.flac").write_bytes(b"audio")
        fail = self.fixture / "fail-refresh"
        fail.touch()
        self.assertNotEqual(self.sync("--apply").returncode, 0)
        fail.unlink()
        self.assert_success(self.sync())
        self.assertEqual(self.hook_log.read_text(), "refresh\n")
        again = self.sync("--apply")
        self.assert_success(again)
        self.assertIn("identical=1", again.stdout)
        self.assertIn("library refreshed", again.stdout)
        self.assert_success(self.sync("--apply"))
        self.assertEqual(self.hook_log.read_text(), "refresh\nrefresh\n")

    def test_failed_refresh_keeps_install_and_can_retry_without_source(self):
        (self.source / "track.aac").write_bytes(b"track")
        failed = self.fixture / "fail-refresh"
        failed.touch()

        run = self.sync("--apply")

        self.assertEqual(run.returncode, 1)
        self.assertIn("--apply --retry-refresh", run.stderr)
        self.assertEqual((self.remote / "track.aac").read_bytes(), b"track")
        inode = (self.remote / "track.aac").stat().st_ino
        failed.unlink()
        self.source.rename(self.fixture / "unmounted")
        retry = self.sync("--apply", "--retry-refresh")
        self.assert_success(retry)
        self.assertIn("library refreshed", retry.stdout)
        self.assertEqual((self.remote / "track.aac").stat().st_ino, inode)
        self.assertEqual(self.hook_log.read_text(), "refresh\nrefresh\n")

    def test_partial_run_refreshes_tracks_already_installed(self):
        (self.source / "a.wav").write_bytes(b"safe")
        (self.source / "b.wav").symlink_to(self.source / "a.wav")

        run = self.sync("--apply")

        self.assertEqual(run.returncode, 1)
        self.assertIn("symbolic link", run.stderr)
        self.assertEqual(os.listdir(self.remote), ["a.wav"])
        self.assertEqual(self.hook_log.read_text(), "refresh\n")

    def test_source_and_destination_symlinks_are_rejected(self):
        outside = self.fixture / "outside"
        outside.mkdir()
        (outside / "title.ogg").write_bytes(b"outside")
        link = self.source / "album"
        link.symlink_to(outside, target_is_directory=True)

        self.assertNotEqual(self.sync("--apply").returncode, 0)
        self.assertEqual(os.listdir(self.remote), [])
        link.unlink()
        link.mkdir()
        (link / "title.ogg").write_bytes(b"inside")

        remote_link = self.remote / "album"
        remote_link.symlink_to(outside, target_is_directory=True)
        self.assertNotEqual(self.sync("--apply").returncode, 0)
        remote_link.unlink()
        remote_link.mkdir()
        remote_link.chmod(original.DIRECTORY_MODE)
        (remote_link / "title.ogg").symlink_to(outside / "title.ogg")
        self.assertNotEqual(self.sync("--apply").returncode, 0)
        self.assertEqual((outside / "title.ogg").read_bytes(), b"outside")
        self.assertFalse(self.hook_log.exists())

    def receive(self, request, content=b"", **options):
        source = io.BytesIO()
        original.send_message(source, request)
        source.write(content)
        source.seek(0)
        target = io.BytesIO()
        self.addCleanup(source.close)
        self.addCleanup(target.close)
        original.receive(
            source, target, root_path=self.remote, owner=self.owner, apply=True, retry=False,
            refresh=lambda: self.fail("invalid upload triggered a refresh"), **options,
        )
        return target.getvalue()

    def test_receiver_rejects_traversal_and_non_assets(self):
        for path in ("../escape.wav", "/escape.wav", "folder//escape.wav",
                     "folder/./escape.wav", "folder/../escape.wav", "bad\0name.wav",
                     "bad\udcff.wav", "photo.png", "folder/", "other.exe",
                     "../escape.ttml", "folder/../escape.elrc", "/escape.lrc"):
            with self.subTest(path=path), self.assertRaises((original.SyncError, UnicodeError)):
                self.receive({"path": path, "size": 0, "sha256": hashlib.sha256(b"").hexdigest()})
        self.assertEqual(os.listdir(self.remote), [])

    def test_receiver_cleans_up_invalid_uploads(self):
        payload = b"good"
        request = {"path": "title.opus", "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
        for content, error in ((b"bad!", "SHA-256 mismatch"), (b"go", "stream ended")):
            with self.subTest(content=content), self.assertRaisesRegex(original.SyncError, error):
                self.receive(request, content, reserve=0)
            self.assertEqual(os.listdir(self.remote), [])

    def test_receiver_checks_free_bytes_before_and_after_upload(self):
        content = b"track"
        request = {"path": "title.wav", "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}

        def space(available):
            return os.statvfs_result((1, 1, 1000, available, available, 0, 0, 0, 0, 255))

        for readings in ([100], [105, 99]):
            with self.subTest(readings=readings):
                with (
                    patch.object(original.os, "fstatvfs", side_effect=map(space, readings)),
                    self.assertRaisesRegex(original.SyncError, "less than 100 bytes free"),
                ):
                    self.receive(request, content, reserve=100)
                self.assertEqual(os.listdir(self.remote), [])

    def test_install_handles_destination_created_after_check(self):
        content = b"track"
        request = {"path": "title.mp3", "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
        destination = self.remote / "title.mp3"
        link = os.link

        def collide(src, dst, **kwargs):
            destination.write_bytes(b"other")
            return link(src, dst, **kwargs)

        with patch.object(original.os, "link", side_effect=collide):
            output = self.receive(request, content, reserve=0)

        statuses = [json.loads(line)["status"] for line in output.splitlines()]
        self.assertEqual(statuses, ["ready", "upload", "conflict", "finished"])
        self.assertEqual(destination.read_bytes(), b"other")
        self.assertEqual(os.listdir(self.remote), ["title.mp3"])

    def test_target_cannot_add_ssh_arguments(self):
        for target in ("-A", "storage -R", "user@-V", "ssh://storage", "storage\nother"):
            with self.subTest(target=target), self.assertRaises(original.SyncError):
                original.ssh_command(target, apply=False, retry=False)


if __name__ == "__main__":
    unittest.main()
