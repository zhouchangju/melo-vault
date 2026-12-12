import contextlib
import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from melo_vault import cli

LABEL = "local.melo-vault.navidrome"
RELAY_LABEL = "local.melo-vault.relay"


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
        self.relay_state = None
        self.relay_target = f"{self.domain}/{RELAY_LABEL}"
        self.relay_plist = self.runtime / f"{RELAY_LABEL}.plist"
        self.relay_output_path = self.relay_plist
        self.relay_arguments = [
            os.path.abspath(sys.executable), "-m", "melo_vault",
            "--home", str(self.home), "relay", "serve", "--port", "4534",
        ]
        self.calls = []
        self.enterContext(patch("melo_vault.runtime.sys.platform", "darwin"))
        self.enterContext(patch("melo_vault.runtime.subprocess.run", side_effect=self.macos))

    def macos(self, argv, **kwargs):
        self.calls.append((argv, kwargs.get("input")))
        if argv in (["/usr/bin/pbcopy"], ["/usr/bin/open", "http://127.0.0.1:4534"]):
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        command = argv[1]
        is_relay = argv[-1] in (self.relay_target, str(self.relay_plist))
        attribute = "relay_state" if is_relay else "launch_state"
        output = b""
        if command == "print":
            state = getattr(self, attribute)
            if state is None:
                label = RELAY_LABEL if is_relay else LABEL
                error = f'Bad request.\nCould not find service "{label}" in domain for user gui: {os.getuid()}\n'
                return subprocess.CompletedProcess(argv, 113, b"", error.encode())
            target = self.relay_target if is_relay else self.target
            plist = self.relay_output_path if is_relay else self.loaded_plist
            program = self.relay_arguments[0] if is_relay else self.loaded_binary
            arguments = self.relay_arguments if is_relay else [str(program), "--configfile", str(self.loaded_config)]
            arguments_block = "".join(f"\t\t{arg}\n" for arg in arguments)
            output = (
                f"{target} = {{\n\tactive count = 1\n\tpath = {plist}\n"
                f"\tstate = {state}\n\tprogram = {program}\n"
                f"\targuments = {{\n{arguments_block}\t}}\n{self.launch_environment}}}\n"
            ).encode()
        elif command == "bootstrap":
            setattr(self, attribute, "not running")
        elif command == "kickstart":
            setattr(self, attribute, "running")
        elif command == "bootout":
            setattr(self, attribute, None)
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

    def simulate_http(self, *, nav_failures=0, relay_failures=0):
        self.http_calls = []
        checks = {
            "POST /rest/ping.view": (4533, 200, "application/json"),
            "HEAD /": (4534, 200, "text/html"),
            "HEAD /app.css": (4534, 200, "text/css"),
            "HEAD /app.js": (4534, 200, "text/javascript"),
            "HEAD /api/state": (4534, 401, "application/json"),
        }
        remaining = {4533: nav_failures, 4534: relay_failures}

        def connection(host, port, *, timeout):
            self.assertEqual(host, "127.0.0.1")
            self.assertGreater(timeout, 0)
            conn = MagicMock()

            def request(method, path, *data):
                check = f"{method} {path}"
                expected_port, status, media_type = checks[check]
                self.assertEqual(port, expected_port)
                state = self.launch_state if port == 4533 else self.relay_state
                self.assertEqual(state, "running")
                self.http_calls.append(check)
                if remaining[port]:
                    remaining[port] -= 1
                    raise ConnectionRefusedError
                if port == 4533:
                    self.assertIn(b"u=melo", data[0])
                    self.assertNotIn(b"playback-test", data[0])
                else:
                    self.assertEqual(data, ())
                response = MagicMock(status=status)
                response.__enter__.return_value = response
                response.getheader.return_value = media_type
                response.read.return_value = b'{"subsonic-response":{"status":"ok"}}'
                conn.getresponse.return_value = response

            conn.request.side_effect = request
            return conn

        self.enterContext(patch("http.client.HTTPConnection", side_effect=connection))
        self.enterContext(patch("melo_vault.runtime.time.sleep"))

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
        listener = self.home / "listener.password"
        self.assertEqual(stat.S_IMODE(listener.stat().st_mode), 0o600)
        self.assertRegex(listener.read_text(), r"^[A-Za-z0-9_-]{43}\n$")
        self.write_private(player, "playback-test")
        self.write_private(owner, "owner-test")
        self.assertEqual(self.invoke(
            "server", "setup", "--binary", str(self.binary), "--music", str(self.music)
        )[0], 1)
        self.assertEqual(player.read_text(), "playback-test")
        self.assertEqual(owner.read_text(), "owner-test")

    def test_setup_preserves_existing_listener_and_generates_independent_passwords(self):
        original_home = self.home
        self.write_private(self.home.parent / "preserved", "listener-from-local-setup")
        self.home.mkdir(mode=0o700)
        (self.home.parent / "preserved").rename(self.home / "listener.password")
        self.setup_runtime()
        self.assertEqual((self.home / "listener.password").read_text(), "listener-from-local-setup")
        passwords = []
        for name in ("first", "second"):
            self.home = original_home.parent / name
            self.setup_runtime()
            passwords.append((self.home / "listener.password").read_text())
        self.assertNotEqual(*passwords)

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

    def test_up_waits_for_local_services_and_opens_only_when_requested(self):
        self.setup_runtime()
        listener = self.home / "listener.password"
        listener.unlink()
        self.write_private(self.runtime / "player.password", "playback-test")
        self.simulate_http(nav_failures=1, relay_failures=1)

        status, out, error = self.invoke("up")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(out), {
            "navidrome": "ready", "relay": "ready", "url": "http://127.0.0.1:4534", "opened": False,
        })
        self.assertEqual(self.http_calls, [
            "POST /rest/ping.view", "POST /rest/ping.view",
            "HEAD /", "HEAD /", "HEAD /app.css", "HEAD /app.js", "HEAD /api/state",
        ])
        self.assertEqual([argv for argv, _ in self.calls if argv[1] != "print"], [
            ["/bin/launchctl", "bootstrap", self.domain, str(self.plist)],
            ["/bin/launchctl", "kickstart", self.target],
            ["/bin/launchctl", "bootstrap", self.domain, str(self.relay_plist)],
            ["/bin/launchctl", "kickstart", self.relay_target],
        ])
        plist = plistlib.loads(self.relay_plist.read_bytes())
        self.assertEqual(plist, {
            "Label": RELAY_LABEL, "ProgramArguments": self.relay_arguments,
            "WorkingDirectory": str(self.runtime),
            "StandardOutPath": str(self.runtime / "log/relay.log"),
            "StandardErrorPath": str(self.runtime / "log/relay.log"),
            "Umask": 63,
            "EnvironmentVariables": {
                "HOME": str(Path.home()), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
            },
        })
        secret = listener.read_text()
        self.assertEqual(stat.S_IMODE(listener.stat().st_mode), 0o600)
        self.assertNotEqual(secret.strip(), "playback-test")
        self.assertNotIn(secret.strip(), out)

        self.calls.clear()
        status, out, error = self.invoke("up", "--open")
        self.assertEqual((status, error, json.loads(out)["opened"]), (0, "", True))
        self.assertEqual([argv for argv, _ in self.calls if argv[1] != "print"], [
            ["/usr/bin/open", "http://127.0.0.1:4534"],
        ])
        self.assertEqual(listener.read_text(), secret)

        listener.unlink()
        self.calls.clear()
        self.assertEqual(self.invoke("up")[0], 0)
        self.assertNotEqual(listener.read_text(), secret)
        self.assertEqual([argv for argv, _ in self.calls if argv[1] != "print"], [
            ["/bin/launchctl", "bootout", self.relay_target],
            ["/bin/launchctl", "bootstrap", self.domain, str(self.relay_plist)],
            ["/bin/launchctl", "kickstart", self.relay_target],
        ])

    def test_up_rejects_unrelated_relay_before_starting_navidrome(self):
        self.setup_runtime()
        self.relay_output_path = self.home / "other-relay.plist"
        self.relay_state = "running"
        self.assertEqual(self.invoke("up")[0], 1)
        self.assertFalse(self.relay_plist.exists())
        self.assertTrue(all(argv[1] == "print" for argv, _ in self.calls))

    def test_up_reports_missing_password_and_never_opens_unready_relay(self):
        self.setup_runtime()
        status, out, error = self.invoke("up", "--open")
        self.assertEqual((status, out), (1, ""))
        self.assertIn("runtime/player.password", error)
        self.assertIsNone(self.launch_state)

        self.write_private(self.runtime / "player.password", "playback-test")
        self.simulate_http(nav_failures=1, relay_failures=1)
        with patch("melo_vault.runtime._READY_TIMEOUT", 0):
            status, out, error = self.invoke("up", "--open")
            self.assertEqual((status, out), (1, ""))
            self.assertIn("navidrome.log", error)
            self.assertIsNone(self.relay_state)

            status, out, error = self.invoke("up", "--open")
            self.assertEqual((status, out), (1, ""))
            self.assertIn("relay.log", error)
        self.assertFalse(any(argv[0] == "/usr/bin/open" for argv, _ in self.calls))
        self.assertEqual(self.invoke("up")[0], 0)

    def test_relay_uses_unresolved_python_path(self):
        self.setup_runtime()
        self.write_private(self.runtime / "player.password", "playback-test")
        alias = self.home.parent / "editable venv python"
        alias.symlink_to(sys.executable)
        self.relay_arguments[0] = str(alias)
        self.simulate_http()
        with patch("melo_vault.runtime.sys.executable", str(alias)):
            self.assertEqual(self.invoke("up")[0], 0)
        self.assertEqual(plistlib.loads(self.relay_plist.read_bytes())["ProgramArguments"][0], str(alias))

    def test_down_preflights_both_loaded_jobs_and_disk_files(self):
        self.setup_runtime()
        self.write_private(self.runtime / "player.password", "playback-test")
        self.simulate_http()
        self.assertEqual(self.invoke("up")[0], 0)
        saved_plist = self.relay_plist.read_bytes()

        self.calls.clear()
        with patch.object(self, "relay_arguments", [*self.relay_arguments[:-1], "5050"]):
            self.assertEqual(self.invoke("down")[0], 1)
        with patch.object(self, "loaded_plist", self.home / "foreign.plist"):
            self.assertEqual(self.invoke("down")[0], 1)
        self.relay_plist.unlink()
        self.assertEqual(self.invoke("down")[0], 1)
        self.write_private(self.relay_plist, plistlib.dumps(
            plistlib.loads(saved_plist) | {"RunAtLoad": True}
        ).decode())
        self.assertEqual(self.invoke("down")[0], 1)
        self.assertTrue(all(argv[1] == "print" for argv, _ in self.calls))

        self.relay_plist.write_bytes(saved_plist)
        for _ in range(2):
            status, out, error = self.invoke("down")
            self.assertEqual((status, error), (0, ""))
            self.assertEqual(json.loads(out), {"navidrome": "stopped", "relay": "stopped"})
        self.assertEqual([argv for argv, _ in self.calls if argv[1] != "print"], [
            ["/bin/launchctl", "bootout", self.relay_target],
            ["/bin/launchctl", "bootout", self.target],
        ])

    def test_doctor_reports_missing_pieces_and_readiness_without_mutations(self):
        self.setup_runtime()
        self.simulate_http()
        status, out, error = self.invoke("doctor")
        self.assertEqual((status, error), (0, ""))
        result = json.loads(out)
        self.assertFalse(result["ok"])
        self.assertIn("runtime/player.password", result["navidrome"]["detail"])
        self.assertIn("melo up", result["relay"]["detail"])
        self.assertFalse(self.relay_plist.exists())
        self.assertFalse((self.runtime / ".lifecycle.lock").exists())
        self.assertEqual(self.http_calls, [])

        self.write_private(self.runtime / "player.password", "playback-test")
        self.assertEqual(self.invoke("up")[0], 0)
        self.calls.clear()
        status, out, error = self.invoke("doctor")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(out), {
            "ok": True, "navidrome": {"state": "ready"}, "relay": {"state": "ready"},
        })
        self.assertTrue(all(argv[1] == "print" for argv, _ in self.calls))
        self.assertNotIn("playback-test", out)
        self.assertNotIn(str(self.home), out)

    def test_connect_relay_derives_tailnet_url_and_copies_only_listener(self):
        self.setup_runtime()
        private = self.runtime / "private.url"
        private.write_text("http://100.77.22.11:4533\n")
        listener = self.home / "listener.password"
        listener.write_text("synthetic-listener\n")
        self.write_private(self.runtime / "player.password", "synthetic-player\n")
        status, out, error = self.invoke("connect", "--relay", "--copy-password")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(out), {
            "url": "http://127.0.0.1:4534", "private_url": "http://100.77.22.11:4534",
            "password_copied": True,
        })
        self.assertEqual(self.invoke("connect", "--copy-password")[0], 0)
        self.assertEqual(self.calls, [
            (["/usr/bin/pbcopy"], b"synthetic-listener"), (["/usr/bin/pbcopy"], b"synthetic-player"),
        ])
        private.write_text("http://[fd7a:115c:a1e0::42]:4533\n")
        self.assertEqual(json.loads(self.invoke("connect", "--relay")[1])["private_url"],
                         "http://[fd7a:115c:a1e0::42]:4534")
        private.write_text("http://127.0.0.1:4533\n")
        self.assertIsNone(json.loads(self.invoke("connect", "--relay")[1])["private_url"])
        private.write_text("http://hidden:secret@100.77.22.11:4533\n")
        status, out, error = self.invoke("connect", "--relay")
        self.assertEqual((status, out), (1, ""))
        self.assertNotIn("hidden:secret", error)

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
