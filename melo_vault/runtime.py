"""Provision and control the on-demand Navidrome LaunchAgent."""

import argparse
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from xml.parsers.expat import ExpatError

LABEL = "local.melo-vault.navidrome"
CONSOLE = "http://127.0.0.1:4533"
PLAYER = "melo"
PLAYER_PASSWORD = "runtime/player.password"
_PLIST_KEYS = {
    "Label", "ProgramArguments", "WorkingDirectory", "StandardOutPath",
    "StandardErrorPath", "Umask", "RunAtLoad", "KeepAlive", "ProcessType",
    "EnvironmentVariables",
}


def _check_owned(path: Path, *, directory=False, private=False):
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("运行目录缺少所需文件，请核对本机 Navidrome 配置。") from None
    right_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    forbidden_mode = 0o077 if private else 0o022
    if (not right_type or info.st_uid != os.getuid() or info.st_mode & forbidden_mode
            or (not directory and info.st_nlink != 1)):
        raise ValueError("运行目录和配置必须由当前用户独占，且使用普通文件和目录。")


@dataclass(frozen=True)
class Runtime:
    home: Path

    @property
    def root(self):
        return self.home / "runtime"

    @property
    def binary(self):
        return self.root / "bin/navidrome"

    @property
    def config(self):
        return self.root / "navidrome.toml"

    @property
    def plist(self):
        return self.root / f"{LABEL}.plist"

    @property
    def log(self):
        return self.root / "log/navidrome.log"

    @property
    def arguments(self):
        return [str(self.binary), "--configfile", str(self.config)]

    def check_root(self):
        _check_owned(self.home, directory=True, private=True)
        _check_owned(self.root, directory=True, private=True)

    def check_service(self):
        self.check_root()
        for name in ("bin", "data", "log"):
            _check_owned(self.root / name, directory=True)
        for path in (self.binary, self.config, self.plist):
            _check_owned(path)
        if os.path.lexists(self.log):
            _check_owned(self.log)
        if not os.access(self.binary, os.X_OK):
            raise ValueError("Navidrome 文件不可执行。")
        try:
            plist = plistlib.loads(self.plist.read_bytes())
            toml = tomllib.loads(self.config.read_text(encoding="utf-8"))
        except (ValueError, plistlib.InvalidFileException, OverflowError, ExpatError):
            raise ValueError("Navidrome TOML 或 LaunchAgent 配置无效。") from None
        if not isinstance(plist, dict):
            raise ValueError("LaunchAgent 配置无效。")
        env = plist.get("EnvironmentVariables", {})
        if (
            plist.keys() - _PLIST_KEYS
            or plist.get("Label") != LABEL
            or plist.get("ProgramArguments") != self.arguments
            or plist.get("RunAtLoad", False) is not False
            or plist.get("KeepAlive", False) is not False
            or plist.get("WorkingDirectory", str(self.root)) not in (
                str(self.home), str(self.root), str(self.root / "data"), str(self.root / "bin")
            )
            or any(plist.get(key, str(self.log)) != str(self.log)
                   for key in ("StandardOutPath", "StandardErrorPath"))
            or not isinstance(env, dict)
            or env.keys() - {"HOME", "PATH", "LANG", "LC_ALL", "TMPDIR"}
        ):
            raise ValueError("LaunchAgent 与本机按需服务配置不匹配。")

        config = {key.casefold(): value for key, value in toml.items()}
        port = config.get("port", 4533)
        if (
            len(config) != len(toml)
            or config.get("address") not in ("127.0.0.1", "::1", "localhost")
            or type(port) is not int or port != 4533
            or config.get("datafolder") != str(self.root / "data")
        ):
            raise ValueError("Navidrome 必须使用本地回环地址、端口 4533 和本库的数据目录。")


def _private_output(cleanup, path: Path, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    cleanup.callback(path.unlink, missing_ok=True)
    return os.fdopen(fd, "wb")


def _write_private(cleanup, path: Path, content: bytes):
    with _private_output(cleanup, path) as file:
        file.write(content)


def _setup(args, conn):
    runtime = Runtime(args.home)
    binary = args.binary
    music = args.music.expanduser().resolve()
    if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("--binary 必须是已解压的 Navidrome 可执行文件的绝对路径。")
    if not music.is_dir():
        raise ValueError("--music 必须是现有的音乐目录。")
    if any(ord(char) < 32 or ord(char) == 127 for char in str(music) + str(runtime.root)):
        raise ValueError("运行目录和音乐目录名不能包含控制字符。")

    runtime.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_owned(runtime.home, directory=True, private=True)
    client_config = runtime.home / "navidrome.json"
    if os.path.lexists(client_config):
        raise ValueError("Navidrome 客户端配置已存在，请使用现有运行目录。")
    try:
        runtime.root.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("Navidrome 运行目录已存在，请使用现有运行目录。") from None

    with ExitStack() as cleanup:
        cleanup.callback(runtime.root.rmdir)
        _provision(runtime, binary, music, client_config, cleanup)
        cleanup.pop_all()
    return {"state": "configured", "console": CONSOLE}


def _provision(runtime, binary, music, client_config, cleanup):
    for name in ("bin", "data", "log"):
        directory = runtime.root / name
        directory.mkdir(mode=0o700)
        cleanup.callback(directory.rmdir)
    with _private_output(cleanup, runtime.binary, 0o700) as dest, binary.open("rb") as source:
        shutil.copyfileobj(source, dest)
    settings = {
        "Address": "127.0.0.1",
        "Port": 4533,
        "DataFolder": str(runtime.root / "data"),
        "MusicFolder": str(music),
        "LogLevel": "warn",
        "EnableExternalServices": False,
        "EnableInsightsCollector": False,
        "EnableLogRedacting": True,
        "EnableGravatar": False,
        "EnableSharing": False,
        "EnableScrobbleHistory": True,
        "AutoImportPlaylists": False,
        "Scanner.Schedule": "0",
        "Scanner.WatcherWait": "5s",
        "Plugins.Enabled": True,
    }
    toml = "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in settings.items())
    _write_private(cleanup, runtime.config, toml.encode())
    _write_private(cleanup, runtime.log, b"")
    plist = {
        "Label": LABEL,
        "ProgramArguments": runtime.arguments,
        "WorkingDirectory": str(runtime.root),
        "StandardOutPath": str(runtime.log),
        "StandardErrorPath": str(runtime.log),
        "Umask": 0o077,
    }
    _write_private(cleanup, runtime.plist, plistlib.dumps(plist))
    _write_private(cleanup, runtime.root / "private.url", (CONSOLE + "\n").encode())
    config = {"url": CONSOLE, "username": PLAYER, "password_file": PLAYER_PASSWORD}
    _write_private(cleanup, client_config, (json.dumps(config, indent=2) + "\n").encode())


def _run_macos(program, *args, input_data=None):
    if sys.platform != "darwin":
        raise ValueError("此操作需要 macOS。")
    executable = "/bin/launchctl" if program == "launchctl" else "/usr/bin/pbcopy"
    try:
        return subprocess.run(
            [executable, *args],
            input=input_data, capture_output=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("无法完成 macOS 服务或剪贴板操作。") from None


def _service_state(runtime, target, *, starting=False):
    result = _run_macos("launchctl", "print", target)
    if result.returncode:
        if result.returncode == 113 and b"Could not find service" in result.stderr:
            return "stopped"
        raise ValueError("无法查询当前图形登录会话中的 Navidrome 服务。")
    output = result.stdout.decode("utf-8", errors="replace")
    if not output.startswith(f"{target} = {{\n"):
        raise ValueError("无法确认已加载的 Navidrome 服务归属。")

    fields = dict(re.findall(r"(?m)^\t([a-z ]+) = ([^\n]+)$", output))
    arguments = re.search(r"(?m)^\targuments = \{\n((?:\t\t[^\n]+\n)+)\t\}$", output)
    if (
        fields.get("path") != str(runtime.plist)
        or fields.get("program") != str(runtime.binary)
        or not arguments
        or [line[2:] for line in arguments[1].splitlines()] != runtime.arguments
        or "state" not in fields
    ):
        raise ValueError("当前同名服务与本库的 Navidrome LaunchAgent 不匹配。")
    if starting and re.search(r"(?m)^\t\tND_[A-Z0-9_]+ => ", output):
        raise ValueError("当前图形登录会话的 Navidrome 环境变量会覆盖本库配置。")
    return "running" if fields["state"] == "running" else "loaded"


def _launch(*args):
    if _run_macos("launchctl", *args).returncode:
        raise ValueError("Navidrome 服务操作失败，请检查当前图形登录会话和本机日志。")


def _server(args, conn):
    runtime = Runtime(args.home)
    runtime.check_service()
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    action = args.server_action
    starting = action in ("start", "restart")
    state = _service_state(runtime, target, starting=starting)
    if action == "stop" and state != "stopped":
        _launch("bootout", target)
        state = "stopped"
    if starting and (action == "restart" or state != "running"):
        if state == "stopped":
            _launch("bootstrap", domain, str(runtime.plist))
            state = _service_state(runtime, target, starting=True)
            if state == "stopped":
                raise ValueError("LaunchAgent 未加载，请检查当前图形登录会话。")
        flags = ("-k",) if action == "restart" and state == "running" else ()
        _launch("kickstart", *flags, target)
        state = _service_state(runtime, target)
    return {"state": state, "console": CONSOLE}


def _connect(args, conn):
    runtime = Runtime(args.home)
    runtime.check_root()
    config = runtime.home / "navidrome.json"
    private_url = runtime.root / "private.url"
    for file in (config, private_url):
        _check_owned(file, private=True)
    try:
        client = json.loads(config.read_text(encoding="utf-8"))
        origin = private_url.read_text(encoding="utf-8").strip()
        target = urlsplit(origin)
        port = target.port
    except ValueError:
        raise ValueError("播放器连接配置无效。") from None
    if (
        not isinstance(client, dict)
        or client.get("username") != PLAYER
        or client.get("password_file") != PLAYER_PASSWORD
        or client.get("url") not in (CONSOLE, "http://localhost:4533", "http://[::1]:4533")
        or target.scheme not in ("http", "https")
        or not target.hostname
        or not re.fullmatch(r"[a-zA-Z0-9.:-]+", target.hostname)
        or target.netloc.endswith(":")
        or port == 0
        or target.path not in ("", "/")
        or any(char in origin for char in "@?#\\")
        or any(ord(char) < 33 or ord(char) == 127 for char in origin)
    ):
        raise ValueError("播放器配置必须使用本机的 melo 账号和无凭证的私有访问地址。")
    if args.copy_password:
        password_file = runtime.home / PLAYER_PASSWORD
        _check_owned(password_file, private=True)
        password = password_file.read_bytes().rstrip(b"\r\n")
        if not password or any(byte in password for byte in (b"\r", b"\n", b"\x00")):
            raise ValueError("播放器口令文件必须包含一行口令。")
        if _run_macos("pbcopy", input_data=password).returncode:
            raise ValueError("无法复制播放器口令。")
    return {"url": origin, "username": client["username"], "password_copied": args.copy_password}


def _render_server(result):
    labels = {
        "configured": "已准备配置，可按需启动",
        "stopped": "未加载",
        "loaded": "已加载，未运行",
        "running": "正在运行",
    }
    return f"Navidrome {labels[result['state']]}\n本机控制台  {result['console']}"


def _render_connect(result):
    password = "已复制到剪贴板" if result["password_copied"] else "已隐藏"
    return f"私有访问地址  {result['url']}\n用户名  {result['username']}\n口令  {password}"


def register(subparsers: argparse._SubParsersAction) -> None:
    server = subparsers.add_parser("server", help="配置或控制本机 Navidrome")
    actions = server.add_subparsers(dest="server_action", required=True)
    setup = actions.add_parser("setup", help="准备私有运行目录")
    setup.set_defaults(handler=_setup, renderer=_render_server, requires_db=False)
    setup.add_argument("--binary", type=Path, required=True, metavar="PATH")
    setup.add_argument("--music", type=Path, required=True, metavar="DIR")
    for name, help_text in (
        ("status", "查询本机服务状态"), ("start", "按需启动本机服务"),
        ("stop", "停止并卸载本机服务"), ("restart", "重启本机服务"),
    ):
        actions.add_parser(name, help=help_text).set_defaults(
            handler=_server, renderer=_render_server, requires_db=False,
        )
    connect = subparsers.add_parser("connect", help="查看播放器的私有连接信息")
    connect.set_defaults(handler=_connect, renderer=_render_connect, requires_db=False)
    connect.add_argument("--copy-password", action="store_true", help="将 melo 口令复制到剪贴板")
