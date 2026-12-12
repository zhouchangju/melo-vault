"""Provision and control the on-demand music services."""

import argparse
import fcntl
import http.client
import json
import os
import plistlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from xml.parsers.expat import ExpatError

from . import relay
from .nav_transport import Client, NavidromeError

LABEL = "local.melo-vault.navidrome"
RELAY_LABEL = "local.melo-vault.relay"
CONSOLE = "http://127.0.0.1:4533"
RELAY_PORT = 4534
RELAY_URL = f"http://127.0.0.1:{RELAY_PORT}"
PLAYER = "melo"
PLAYER_PASSWORD = "runtime/player.password"
LISTENER_PASSWORD = "listener.password"
_LOCAL_NAV_URLS = (CONSOLE, "http://localhost:4533", "http://[::1]:4533")
_READY_TIMEOUT = 15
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
class LaunchJob:
    label: str
    name: str
    plist: Path
    arguments: tuple[str, ...]

    @property
    def domain(self):
        return f"gui/{os.getuid()}"

    @property
    def target(self):
        return f"{self.domain}/{self.label}"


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

    @property
    def nav_job(self):
        return LaunchJob(LABEL, "Navidrome", self.plist, tuple(self.arguments))

    @property
    def relay_job(self):
        arguments = (
            os.path.abspath(sys.executable), "-m", "melo_vault",
            "--home", str(self.home), "relay", "serve", "--port", str(RELAY_PORT),
        )
        return LaunchJob(RELAY_LABEL, "Melo 接力服务", self.root / f"{RELAY_LABEL}.plist", arguments)

    @property
    def relay_log(self):
        return self.root / "log/relay.log"

    @property
    def listener_password(self):
        return self.home / LISTENER_PASSWORD

    def check_root(self):
        if not os.path.lexists(self.root):
            raise ValueError("缺少本机运行目录，请核对 --home 或运行 melo server setup。")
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
        if not isinstance(plist, dict) or not plist:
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

    def relay_plist(self):
        job = self.relay_job
        return {
            "Label": job.label,
            "ProgramArguments": list(job.arguments),
            "WorkingDirectory": str(self.root),
            "StandardOutPath": str(self.relay_log),
            "StandardErrorPath": str(self.relay_log),
            "Umask": 0o077,
            "EnvironmentVariables": {
                "HOME": str(Path.home()),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "en_US.UTF-8",
            },
        }

    def check_relay(self, state, *, provision=False):
        if os.path.lexists(self.relay_log):
            _check_owned(self.relay_log)
        path = self.relay_job.plist
        if not os.path.lexists(path):
            if state != "stopped":
                raise ValueError("已加载的接力服务缺少本库 LaunchAgent 文件。")
            if provision:
                _write_atomic(path, plistlib.dumps(self.relay_plist()))
            return
        _check_owned(path)
        try:
            plist = plistlib.loads(path.read_bytes())
        except (ValueError, plistlib.InvalidFileException, OverflowError, ExpatError):
            raise ValueError("接力服务 LaunchAgent 配置无效。") from None
        if plist != self.relay_plist() or type(plist["Umask"]) is not int:
            raise ValueError("接力服务 LaunchAgent 配置与当前 Melo 安装不匹配。")


def _private_output(cleanup, path: Path, mode=0o600):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    cleanup.callback(path.unlink, missing_ok=True)
    return os.fdopen(fd, "wb")


def _write_private(cleanup, path: Path, content: bytes):
    with _private_output(cleanup, path) as file:
        file.write(content)


def _write_atomic(path: Path, content: bytes):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            temp.rename(path)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def _lifecycle_lock(runtime):
    if sys.platform != "darwin":
        raise ValueError("此操作需要 macOS。")
    path = runtime.root / ".lifecycle.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as file:
        _check_owned(path, private=True)
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)
        yield


def _new_listener_password():
    return (secrets.token_urlsafe(32) + "\n").encode()


def _listener_password(runtime):
    try:
        password = relay._private_text(runtime.listener_password)
    except (OSError, ValueError):
        raise ValueError("无法读取私有听众口令，请检查 listener.password 的文件和权限。") from None
    if not password or "\n" in password or "\r" in password:
        raise ValueError("listener.password 必须包含一行听众口令。")
    return password.encode()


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
        if os.path.lexists(runtime.listener_password):
            _listener_password(runtime)
        else:
            _write_private(cleanup, runtime.listener_password, _new_listener_password())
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
    executable = {"launchctl": "/bin/launchctl", "pbcopy": "/usr/bin/pbcopy", "open": "/usr/bin/open"}[program]
    try:
        return subprocess.run(
            [executable, *args],
            input=input_data, capture_output=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(f"无法完成 macOS {program} 操作。") from None


def _service_state(job, *, starting=False):
    result = _run_macos("launchctl", "print", job.target)
    if result.returncode:
        if result.returncode == 113 and b"Could not find service" in result.stderr:
            return "stopped"
        raise ValueError(f"无法查询当前图形登录会话中的 {job.name}。")
    output = result.stdout.decode("utf-8", errors="replace")
    if not output.startswith(f"{job.target} = {{\n"):
        raise ValueError(f"无法确认已加载的 {job.name} 归属。")

    fields = dict(re.findall(r"(?m)^\t([a-z ]+) = ([^\n]+)$", output))
    arguments = re.search(r"(?m)^\targuments = \{\n((?:\t\t[^\n]+\n)+)\t\}$", output)
    if (
        fields.get("path") != str(job.plist)
        or fields.get("program") != job.arguments[0]
        or not arguments
        or tuple(line[2:] for line in arguments[1].splitlines()) != job.arguments
        or "state" not in fields
    ):
        raise ValueError(f"当前同名服务与本库的 {job.name} LaunchAgent 不匹配。")
    if starting and job.label == LABEL and re.search(r"(?m)^\t\tND_[A-Z0-9_]+ => ", output):
        raise ValueError("当前图形登录会话的 Navidrome 环境变量会覆盖本库配置。")
    return "running" if fields["state"] == "running" else "loaded"


def _launch(job, *args):
    if _run_macos("launchctl", *args).returncode:
        raise ValueError(f"{job.name} 操作失败，请检查当前图形登录会话和本机日志。")


def _start_job(job, state, *, restart=False):
    if state == "stopped":
        _launch(job, "bootstrap", job.domain, str(job.plist))
        state = _service_state(job, starting=True)
        if state == "stopped":
            raise ValueError(f"{job.name} LaunchAgent 未加载，请检查当前图形登录会话。")
    if state != "running" or restart:
        flags = ("-k",) if restart and state == "running" else ()
        _launch(job, "kickstart", *flags, job.target)
        state = _service_state(job, starting=True)
    return state


def _stop_job(job, state):
    if state != "stopped":
        _launch(job, "bootout", job.target)
    return "stopped"


def _server(args, conn):
    runtime = Runtime(args.home)
    runtime.check_service()
    action = args.server_action
    job = runtime.nav_job
    if action == "status":
        state = _service_state(job)
    else:
        with _lifecycle_lock(runtime):
            starting = action in ("start", "restart")
            state = _service_state(job, starting=starting)
            if starting:
                state = _start_job(job, state, restart=action == "restart")
            else:
                state = _stop_job(job, state)
    return {"state": state, "console": CONSOLE}


def _player_config(runtime):
    path = runtime.home / "navidrome.json"
    try:
        _check_owned(path, private=True)
        client = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        raise ValueError("无法读取私有 navidrome.json，请检查 Navidrome 客户端配置。") from None
    if (
        not isinstance(client, dict)
        or client.get("username") != PLAYER
        or client.get("password_file") != PLAYER_PASSWORD
        or client.get("url") not in _LOCAL_NAV_URLS
    ):
        raise ValueError("播放器配置必须使用本机的 melo 账号。")
    return client


def _player_password(runtime):
    path = runtime.home / PLAYER_PASSWORD
    try:
        _check_owned(path, private=True)
        password = path.read_bytes().rstrip(b"\r\n")
    except (OSError, ValueError):
        raise ValueError("无法读取私有播放器口令，请检查 runtime/player.password。") from None
    if not password or any(byte in password for byte in (b"\r", b"\n", b"\x00")):
        raise ValueError("播放器口令文件必须包含一行口令。")
    return password


def _local_client(runtime):
    runtime.check_root()
    client = _player_config(runtime)
    if set(client) != {"url", "username", "password_file"}:
        raise ValueError("navidrome.json 仅需 url、username 和 password_file。")
    try:
        password = _player_password(runtime).decode()
    except UnicodeError:
        raise ValueError("runtime/player.password 必须使用 UTF-8 编码。") from None
    return Client(client["url"], PLAYER, password, timeout=1.0)


def _relay_origin(runtime):
    try:
        private = relay._private_origin(runtime.home, RELAY_PORT)
    except (OSError, ValueError):
        raise ValueError("请在 runtime/private.url 中填写不含凭证的 Tailscale 地址。") from None
    if private:
        authority, scheme = private
        return f"{scheme}://{authority}"
    return None


def _nav_ready(client):
    try:
        client.call("ping")
    except NavidromeError as error:
        if error.code is not None:
            raise ValueError("Navidrome 拒绝 melo 账号请求，请检查账号和播放器口令。") from None
        return False
    return True


def _relay_ready():
    with closing(http.client.HTTPConnection("127.0.0.1", RELAY_PORT, timeout=1)) as conn:
        try:
            for path, expected_status, media_type in (
                ("/", 200, "text/html"),
                ("/app.css", 200, "text/css"),
                ("/app.js", 200, "text/javascript"),
                ("/api/state", 401, "application/json"),
            ):
                conn.request("HEAD", path)
                with conn.getresponse() as response:
                    if (response.status != expected_status
                            or response.getheader("Content-Type", "").split(";")[0] != media_type):
                        return False
        except (OSError, http.client.HTTPException):
            return False
    return True


def _wait_ready(job, probe, log):
    deadline = time.monotonic() + _READY_TIMEOUT
    while True:
        if probe() and _service_state(job) == "running":
            return
        if time.monotonic() >= deadline:
            raise ValueError(f"{job.name} 未就绪，请检查 melo doctor 和 runtime/log/{log}。")
        time.sleep(0.25)


def _up(args, conn):
    runtime = Runtime(args.home)
    runtime.check_service()
    nav, handoff = runtime.nav_job, runtime.relay_job
    with _lifecycle_lock(runtime):
        nav_state = _service_state(nav, starting=True)
        relay_state = _service_state(handoff)
        runtime.check_relay(relay_state)
        client = _local_client(runtime)
        _relay_origin(runtime)
        if os.path.lexists(runtime.listener_password):
            _listener_password(runtime)
        _start_job(nav, nav_state)
        _wait_ready(nav, lambda: _nav_ready(client), "navidrome.log")
        relay_state = _service_state(handoff)
        runtime.check_relay(relay_state, provision=True)
        if not os.path.lexists(runtime.listener_password):
            relay_state = _stop_job(handoff, relay_state)
            _write_atomic(runtime.listener_password, _new_listener_password())
        _listener_password(runtime)
        _start_job(handoff, relay_state)
        _wait_ready(handoff, _relay_ready, "relay.log")
        if args.open and _run_macos("open", RELAY_URL).returncode:
            raise ValueError("服务已就绪，但系统无法打开接力页。")
    return {"navidrome": "ready", "relay": "ready", "url": RELAY_URL, "opened": args.open}


def _down(args, conn):
    runtime = Runtime(args.home)
    runtime.check_service()
    nav, handoff = runtime.nav_job, runtime.relay_job
    with _lifecycle_lock(runtime):
        nav_state = _service_state(nav)
        relay_state = _service_state(handoff)
        runtime.check_relay(relay_state)
        _stop_job(handoff, relay_state)
        _stop_job(nav, nav_state)
    return {"navidrome": "stopped", "relay": "stopped"}


def _diagnose_job(job, prepare_probe):
    state = None
    try:
        state = _service_state(job)
        probe = prepare_probe(state)
        if not job.plist.exists():
            return {"state": "unconfigured", "detail": "运行 melo up 生成接力服务配置。"}
        if state != "running":
            return {"state": state, "detail": "运行 melo up 启动本机服务。"}
        if not probe():
            return {"state": state, "detail": "本机响应尚未就绪，请检查 runtime/log/ 中的对应日志。"}
    except (ValueError, OSError) as error:
        detail = str(error) if isinstance(error, ValueError) else "无法读取服务配置，请核对本地文件。"
        return {"state": state or "unknown", "detail": detail}
    return {"state": "ready"}


def _doctor(args, conn):
    runtime = Runtime(args.home)

    def check_nav(_state):
        runtime.check_service()
        client = _local_client(runtime)
        return lambda: _nav_ready(client)

    def check_relay(state):
        runtime.check_root()
        runtime.check_relay(state)
        _listener_password(runtime)
        _relay_origin(runtime)
        return _relay_ready

    nav = _diagnose_job(runtime.nav_job, check_nav)
    handoff = _diagnose_job(runtime.relay_job, check_relay)
    return {"ok": nav["state"] == handoff["state"] == "ready", "navidrome": nav, "relay": handoff}


def _player_origin(runtime):
    private_url = runtime.root / "private.url"
    _check_owned(private_url, private=True)
    try:
        origin = private_url.read_text(encoding="utf-8").strip()
        target = urlsplit(origin)
        port = target.port
    except ValueError:
        raise ValueError("播放器连接配置无效。") from None
    if (
        target.scheme not in ("http", "https")
        or not target.hostname
        or not re.fullmatch(r"[a-zA-Z0-9.:-]+", target.hostname)
        or target.netloc.endswith(":")
        or port == 0
        or target.path not in ("", "/")
        or any(char in origin for char in "@?#\\")
        or any(ord(char) < 33 or ord(char) == 127 for char in origin)
    ):
        raise ValueError("播放器配置必须使用无凭证的私有访问地址。")
    return origin


def _connect(args, conn):
    runtime = Runtime(args.home)
    runtime.check_root()
    if args.relay:
        result = {"url": RELAY_URL, "private_url": _relay_origin(runtime)}
    else:
        client = _player_config(runtime)
        result = {"url": _player_origin(runtime), "username": client["username"]}
    if args.copy_password:
        password = _listener_password(runtime) if args.relay else _player_password(runtime)
        if _run_macos("pbcopy", input_data=password).returncode:
            raise ValueError("无法复制口令。")
    return result | {"password_copied": args.copy_password}


_STATE_LABELS = {
    "configured": "已准备配置，可按需启动",
    "unconfigured": "未配置",
    "stopped": "未加载",
    "loaded": "已加载，未运行",
    "running": "正在运行",
    "ready": "已就绪",
    "unknown": "状态待核对",
}


def _render_server(result):
    return f"Navidrome {_STATE_LABELS[result['state']]}\n本机控制台  {result['console']}"


def _render_connect(result):
    password = "已复制到剪贴板" if result["password_copied"] else "已隐藏"
    if "private_url" in result:
        private = result["private_url"] or "未配置"
        return f"本机接力地址  {result['url']}\nTailscale 接力地址  {private}\n听众口令  {password}"
    return f"私有访问地址  {result['url']}\n用户名  {result['username']}\n口令  {password}"


def _render_doctor(result):
    lines = []
    for name, service in (("Navidrome", result["navidrome"]), ("Melo 接力服务", result["relay"])):
        lines.append(f"{name} {_STATE_LABELS[service['state']]}")
        if "detail" in service:
            lines.append(f"  {service['detail']}")
    return "\n".join(lines)


def register(subparsers: argparse._SubParsersAction) -> None:
    up = subparsers.add_parser("up", help="启动并验证本机音乐服务")
    up.add_argument("--open", action="store_true", help="就绪后打开本机接力页")
    up.set_defaults(
        handler=_up, renderer=lambda result: f"Navidrome 和接力服务已就绪\n本机接力地址  {result['url']}",
        requires_db=False,
    )
    subparsers.add_parser("down", help="停止本机音乐服务").set_defaults(
        handler=_down, renderer=lambda result: "Navidrome 和接力服务已卸载", requires_db=False,
    )
    subparsers.add_parser("doctor", help="诊断本机音乐服务").set_defaults(
        handler=_doctor, renderer=_render_doctor, requires_db=False,
    )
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
    connect = subparsers.add_parser("connect", help="查看播放器或接力页的私有连接信息")
    connect.set_defaults(handler=_connect, renderer=_render_connect, requires_db=False)
    connect.add_argument("--relay", action="store_true", help="显示接力页的本机和 Tailscale 地址")
    connect.add_argument("--copy-password", action="store_true", help="复制当前连接所用的口令")
