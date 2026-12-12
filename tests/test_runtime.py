import contextlib
import io
import json
import os
import plistlib
import stat
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from melo_vault import cli

LABEL = "local.melo-vault.navidrome"


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = Path(temp) / "home with spaces"
        self.music = Path(temp) / "本地音乐"
        self.music.mkdir()
        self.binary = Path(temp) / "navidrome"
        self.binary.write_bytes(b"synthetic binary")
        self.binary.chmod(0o700)
        self.runtime = self.home / "runtime"
        self.plist = self.runtime / f"{LABEL}.plist"
        self.config = self.home / "navidrome.json"
        self.domain = f"gui/{os.getuid()}"
        self.target = f"{self.domain}/{LABEL}"
        self.launch_state = None
        self.loaded_binary = self.runtime / "bin/navidrome"
        self.loaded_config = self.runtime / "navidrome.toml"
        self.loaded_plist = self.plist
        self.launch_environment = ""
        self.calls = []
        self.enterContext(patch("melo_vault.runtime.sys.platform", "darwin"))
        self.enterContext(patch("melo_vault.runtime.subprocess.run", side_effect=self.macos))

    def macos(self, argv, **kwargs):
        self.calls.append((argv, kwargs.get("input")))
        if argv == ["/usr/bin/pbcopy"]:
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        command = argv[1]
        output = b""
        if command == "print":
            if self.launch_state is None:
                return subprocess.CompletedProcess(argv, 113, b"", b"Could not find service")
            output = (
                f"{self.target} = {{\n\tactive count = 1\n\tpath = {self.loaded_plist}\n"
                f"\tstate = {self.launch_state}\n\tprogram = {self.loaded_binary}\n"
                f"\targuments = {{\n\t\t{self.loaded_binary}\n\t\t--configfile\n"
                f"\t\t{self.loaded_config}\n\t}}\n{self.launch_environment}}}\n"
            ).encode()
        elif command == "bootstrap":
            self.launch_state = "not running"
        elif command == "kickstart":
            self.launch_state = "running"
        elif command == "bootout":
            self.launch_state = None
        else:
            self.fail(f"Unexpected macOS command {command}")
        return subprocess.CompletedProcess(argv, 0, output, b"")

    def invoke(self, *args, home=True, as_json=True):
        opts = ["--home", str(self.home)] if home else []
        if as_json:
            opts.append("--json")
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = cli.main([*opts, *args])
        return status, stdout.getvalue(), stderr.getvalue()

    def setup_runtime(self):
        status, out, error = self.invoke(
            "server", "setup", "--binary", str(self.binary), "--music", str(self.music)
        )
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(out)["state"], "configured")

    def write_private(self, path, value):
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(value, encoding="utf-8")

    def test_setup_provisions_loopback_without_starting_or_touching_secrets(self):
        self.setup_runtime()
        self.assertEqual(self.calls, [])
        self.assertFalse((self.home / "catalog.sqlite3").exists())
        config = tomllib.loads(self.loaded_config.read_text())
        self.assertEqual(config["Address"], "127.0.0.1")
        self.assertEqual(config["Port"], 4533)
        self.assertEqual(config["MusicFolder"], str(self.music.resolve()))
        self.assertFalse(config["EnableExternalServices"])
        self.assertFalse(config["EnableSharing"])
        self.assertTrue(config["EnableScrobbleHistory"])
        self.assertTrue(config["Plugins"]["Enabled"])
        plist = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(
            plist["ProgramArguments"], [str(self.loaded_binary), "--configfile", str(self.loaded_config)]
        )
        self.assertFalse(set(plist) & {"RunAtLoad", "KeepAlive", "StartCalendarInterval"})
        self.assertEqual(self.loaded_binary.read_bytes(), self.binary.read_bytes())
        for directory in (self.home, self.runtime, self.runtime / "data"):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for file in (self.config, self.plist, self.loaded_config, self.runtime / "private.url"):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        player = self.runtime / "player.password"
        owner = self.runtime / "admin.password"
        self.assertFalse(player.exists())
        self.assertFalse(owner.exists())
        self.write_private(player, "playback-test")
        self.write_private(owner, "owner-test")
        self.assertEqual(self.invoke(
            "server", "setup", "--binary", str(self.binary), "--music", str(self.music)
        )[0], 1)
        self.assertEqual(player.read_text(), "playback-test")
        self.assertEqual(owner.read_text(), "owner-test")

    def test_setup_rolls_back_created_files_on_write_error(self):
        with patch("melo_vault.runtime.shutil.copyfileobj", side_effect=OSError):
            self.assertEqual(self.invoke(
                "server", "setup", "--binary", str(self.binary), "--music", str(self.music)
            )[0], 1)
        self.assertFalse(self.runtime.exists())
        self.assertFalse(self.config.exists())
        self.setup_runtime()

    def test_existing_layout_controls_only_registered_launch_agent(self):
        self.setup_runtime()
        expected = (
            ("status", "stopped"), ("start", "running"), ("start", "running"),
            ("restart", "running"), ("stop", "stopped"), ("stop", "stopped"),
        )
        for action, state in expected:
            with self.subTest(action=action, state=state):
                status, out, error = self.invoke("server", action)
                self.assertEqual((status, error), (0, ""))
                self.assertEqual(json.loads(out)["state"], state)
        self.assertEqual([argv for argv, _ in self.calls if argv[1] != "print"], [
            ["/bin/launchctl", "bootstrap", self.domain, str(self.plist)],
            ["/bin/launchctl", "kickstart", self.target],
            ["/bin/launchctl", "kickstart", "-k", self.target],
            ["/bin/launchctl", "bootout", self.target],
        ])

    def test_foreign_loaded_service_cannot_be_stopped_or_restarted(self):
        self.setup_runtime()
        self.launch_state = "running"
        for attribute in ("loaded_binary", "loaded_config", "loaded_plist"):
            with self.subTest(attribute=attribute), patch.object(self, attribute, Path("/other/service")):
                for action in ("stop", "restart"):
                    status, out, error = self.invoke("server", action)
                    self.assertEqual((status, out), (1, ""))
                    self.assertNotIn("/other/", error)
        self.assertTrue(self.calls)
        self.assertTrue(all(argv[1] == "print" for argv, _ in self.calls))

    def test_unsafe_service_configuration_never_calls_launchctl(self):
        self.setup_runtime()
        original = self.loaded_config.read_text()
        self.loaded_config.write_text(original.replace("127.0.0.1", "0.0.0.0"))
        self.assertEqual(self.invoke("server", "stop")[0], 1)
        self.loaded_config.write_text(original)
        self.plist.write_bytes(b"<?xml version='1.0'?><plist><dict>")
        self.assertEqual(self.invoke("server", "start")[0], 1)
        self.assertEqual(self.calls, [])

    def test_launchd_environment_cannot_override_the_loopback_binding(self):
        self.setup_runtime()
        self.launch_environment = "\tinherited environment = {\n\t\tND_ADDRESS => 0.0.0.0\n\t}\n"
        status, out, error = self.invoke("server", "start")
        self.assertEqual((status, out), (1, ""))
        self.assertNotIn("0.0.0.0", error)
        self.assertFalse(any(argv[1] == "kickstart" for argv, _ in self.calls))

    def test_connect_masks_secrets_and_copies_only_player_password(self):
        self.setup_runtime()
        origin = "http://test-private.example:4533"
        (self.runtime / "private.url").write_text(origin + "\n")
        self.write_private(self.runtime / "admin.password", "synthetic-owner\n")
        self.write_private(self.runtime / "player.password", "synthetic-playback\n")
        status, out, error = self.invoke("connect")
        self.assertEqual((status, error, self.calls), (0, "", []))
        self.assertEqual(json.loads(out), {"url": origin, "username": "melo", "password_copied": False})
        status, out, error = self.invoke("connect", "--copy-password", as_json=False)
        self.assertEqual((status, error), (0, ""))
        self.assertNotIn("synthetic-", out)
        self.assertEqual(self.calls, [(["/usr/bin/pbcopy"], b"synthetic-playback")])

    def test_connect_rejects_credentials_embedded_in_origin_or_substituted_files(self):
        self.setup_runtime()
        private_url = self.runtime / "private.url"
        private_url.write_text("http://sensitive:secret@test-private.example\n")
        status, out, error = self.invoke("connect")
        self.assertEqual((status, out), (1, ""))
        self.assertNotIn("sensitive", error)
        private_url.write_text("http://test-private.example\n")
        admin = self.runtime / "admin.password"
        self.write_private(admin, "synthetic-owner")
        (self.runtime / "player.password").symlink_to(admin)
        self.assertEqual(self.invoke("connect", "--copy-password")[0], 1)
        self.assertEqual(self.calls, [])

    def test_root_resolves_environment_and_explicit_home_before_handler(self):
        self.setup_runtime()
        relative = os.path.relpath(self.home)
        with patch.dict(os.environ, MELO_HOME=relative):
            status, out, error = self.invoke("server", "status", home=False)
            self.assertEqual((status, error, json.loads(out)["state"]), (0, "", "stopped"))
            status, out, error = self.invoke("stats", home=False)
            self.assertEqual((status, error, json.loads(out)["tracks"]), (0, "", 0))
            self.assertTrue((self.home / "catalog.sqlite3").is_file())
        with patch.dict(os.environ, MELO_HOME=str(self.home / "other")):
            self.assertEqual(self.invoke("connect")[0], 0)
            self.assertFalse((self.home / "other").exists())

    def test_root_handles_interrupt_and_broken_pipe(self):
        self.setup_runtime()
        for exception, expected, notice in (
            (KeyboardInterrupt, 130, "已取消。\n"), (BrokenPipeError, 1, ""),
        ):
            with patch("melo_vault.runtime._run_macos", side_effect=exception):
                self.assertEqual(self.invoke("server", "status"), (expected, "", notice))
