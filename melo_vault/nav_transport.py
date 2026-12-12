"""Private configuration and direct OpenSubsonic transport."""

import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import stat
from contextlib import contextmanager
from hashlib import md5, sha256
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode, urlsplit, urlunsplit


class NavidromeError(ValueError):
    """An expected failure with a message safe to print."""

    def __init__(self, message: str, *, code: int | None = None):
        super().__init__(message)
        self.code = code


_CLIENT = "melo-vault"
_MAX_JSON = 32 * 1024 * 1024
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException, UnicodeError, ValueError)
_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_HOST = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.?")
_PATH = re.compile(r"(?:/[A-Za-z0-9._~-]+)*/?")
_RANGE = re.compile(r"bytes=(?:([0-9]{1,19})-([0-9]{0,19})|-([0-9]{1,19}))")
_CONTENT_RANGE = re.compile(r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})")
_METHOD = re.compile(r"[A-Za-z][A-Za-z0-9]{0,63}")


def clean_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and all(
        char.isprintable() for char in value
    )


def username_key(username: str) -> str:
    # Navidrome looks up usernames with SQLite's ASCII NOCASE collation.
    return username.translate(str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"))


def _endpoint(value: str):
    if not clean_text(value) or "?" in value or "#" in value or "\\" in value:
        raise NavidromeError("Navidrome 服务地址无效")
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        raise NavidromeError("Navidrome 服务地址无效") from None
    if (url.scheme not in ("http", "https") or not host or "@" in url.netloc
            or "%" in host or port == 0 or not _PATH.fullmatch(url.path)
            or any(part in (".", "..") for part in url.path.split("/"))):
        raise NavidromeError("Navidrome 服务地址无效")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
        if not _HOST.fullmatch(host):
            raise NavidromeError("Navidrome 服务地址无效") from None
    if url.scheme == "http":
        private_link = address is not None and (
            address.is_loopback or address in _TAILSCALE_V4 or address in _TAILSCALE_V6
        )
        if not private_link and host != "localhost":
            raise NavidromeError("Navidrome 明文 HTTP 仅支持本机回环或 Tailscale 地址")
    if address is not None:
        host = str(address)
    else:
        host = host.rstrip(".")
    port = port or (443 if url.scheme == "https" else 80)
    authority = f"[{host}]" if ":" in host else host
    if (url.scheme, port) not in (("http", 80), ("https", 443)):
        authority += f":{port}"
    path = url.path.rstrip("/")
    return url.scheme, host, port, path, urlunsplit((url.scheme, authority, path, "", ""))


def _check_private(fd: int, *, directory: bool = False) -> None:
    info = os.fstat(fd)
    valid = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    if not valid or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise NavidromeError("Navidrome 配置和口令须由当前用户独占并使用私有权限")


@contextmanager
def _directory(path: Path | str, *, parent: int | None = None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        _check_private(fd, directory=True)
        yield fd
    finally:
        os.close(fd)


def _read_private(parent: int, name: str, limit: int) -> str:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    with os.fdopen(fd, "rb") as file:
        _check_private(file.fileno())
        data = file.read(limit + 1)
    if len(data) > limit:
        raise NavidromeError("Navidrome 配置或口令文件过大")
    return data.decode("utf-8")


def _read_password(parent: int, parts: tuple[str, ...]) -> str:
    if len(parts) == 1:
        return _read_private(parent, parts[0], 4096)
    with _directory(parts[0], parent=parent) as child:
        return _read_password(child, parts[1:])


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(_value):
    raise ValueError


class Account(NamedTuple):
    server_key: str
    username: str


def _server_key(identity, username):
    value = json.dumps([identity, username_key(username)], ensure_ascii=False)
    return "navidrome-" + sha256(value.encode("utf-8")).hexdigest()


def _read_config(directory):
    config = json.loads(
        _read_private(directory, "navidrome.json", 16_384),
        object_pairs_hook=_unique_object,
    )
    if (not isinstance(config, dict) or set(config) != {"url", "username", "password_file"}
            or not all(clean_text(value) for value in config.values())):
        raise NavidromeError("Navidrome 配置需要 url、username 和 password_file")
    return config


def configured_account(home: Path) -> Account | None:
    """Resolve offline selection scope without opening the playback password."""
    try:
        with _directory(home) as directory:
            config = _read_config(directory)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise NavidromeError("无法读取私有 Navidrome 配置") from None
    identity = _endpoint(config["url"])[-1]
    return Account(_server_key(identity, config["username"]), config["username"])


class Client:
    """A Navidrome endpoint and signed-auth account."""

    def __init__(self, url: str, username: str, password: str, *, timeout: float = 10):
        if (not clean_text(username) or not clean_text(password) or
                type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise NavidromeError("Navidrome 账号、口令或超时设置无效")
        self._scheme, self._host, self._port, self._path, identity = _endpoint(url)
        self.username = username
        self._password = password
        self._timeout = timeout
        self.server_key = _server_key(identity, username)

    @classmethod
    def from_home(cls, home: Path) -> "Client":
        try:
            with _directory(Path(home).expanduser()) as directory:
                config = _read_config(directory)
                parts = tuple(config["password_file"].split("/"))
                if (len(parts) > 16 or "\\" in config["password_file"]
                        or any(part in ("", ".", "..") for part in parts)):
                    raise NavidromeError("Navidrome 口令文件须位于数据目录中")
                password = _read_password(directory, parts).removesuffix("\n").removesuffix("\r")
            return cls(config["url"], config["username"], password)
        except NavidromeError:
            raise
        except (OSError, ValueError, RecursionError):
            raise NavidromeError("无法读取私有 Navidrome 配置或口令") from None

    def _open(self, method: str, params: dict, headers: dict | None = None):
        if (not isinstance(method, str) or not _METHOD.fullmatch(method)
                or {"u", "p", "s", "t", "v", "c", "f"} & params.keys()):
            raise NavidromeError("OpenSubsonic 请求参数无效")
        salt = secrets.token_hex(16)
        token = md5((self._password + salt).encode("utf-8"), usedforsecurity=False).hexdigest()
        try:
            body = urlencode(
                params | {"u": self.username, "s": salt, "t": token,
                          "v": "1.16.1", "c": _CLIENT, "f": "json"},
                doseq=True,
            ).encode("ascii")
        except (ValueError, TypeError):
            raise NavidromeError("OpenSubsonic 请求参数无效") from None
        connection_type = (
            http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
        )
        host = "127.0.0.1" if self._scheme == "http" and self._host == "localhost" else self._host
        connection = connection_type(host, self._port, timeout=self._timeout)
        try:
            connection.request(
                "POST", f"{self._path}/rest/{method}.view", body,
                {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": _CLIENT}
                | (headers or {}),
            )
            response = connection.getresponse()
        except _TRANSPORT_ERRORS:
            connection.close()
            raise NavidromeError("无法连接 Navidrome 或读取响应") from None
        return connection, response

    def call(self, method: str, **params) -> dict:
        connection, response = self._open(method, params)
        try:
            with response:
                if response.status != 200:
                    raise NavidromeError("Navidrome 返回 HTTP 错误")
                data = response.read(_MAX_JSON + 1)
                if len(data) > _MAX_JSON:
                    raise NavidromeError("Navidrome 响应过大")
                return _envelope(data)
        except NavidromeError:
            raise
        except (*_TRANSPORT_ERRORS, RecursionError):
            raise NavidromeError("无法读取或解析 Navidrome 响应") from None
        finally:
            connection.close()

    def stream(self, id: str, range_header: str | None = None) -> "AudioResponse":
        if not clean_text(id):
            raise NavidromeError("音频 ID 无效")
        headers = {}
        if range_header is not None:
            match = _RANGE.fullmatch(range_header) if isinstance(range_header, str) else None
            if not match:
                raise NavidromeError("音频读取只接受一个字节范围")
            start, end, tail = match.groups()
            if (any(value and int(value) > 2**63 - 1 for value in match.groups())
                    or (tail is not None and int(tail) == 0)
                    or (end and start is not None and int(end) < int(start))):
                raise NavidromeError("音频字节范围无效")
            headers["Range"] = range_header
        connection, response = self._open("stream", {"id": id, "format": "raw"}, headers)
        try:
            if range_header and response.status == 416:
                return AudioResponse(connection, response)
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            if response.status != (206 if range_header else 200):
                raise NavidromeError("Navidrome 未返回请求的音频范围")
            if range_header:
                content_range = _CONTENT_RANGE.fullmatch(response.getheader("Content-Range", ""))
                if not content_range:
                    raise NavidromeError("Navidrome 音频范围响应无效")
                first, last, total = map(int, content_range.groups())
                expected_first = max(0, total - int(tail)) if tail else int(start)
                expected_last = min(int(end), total - 1) if end else total - 1
                if (first, last) != (expected_first, expected_last) or not 0 <= first <= last < total:
                    raise NavidromeError("Navidrome 音频范围响应与请求不同")
            if not (content_type.startswith("audio/") or content_type == "application/octet-stream"):
                raise NavidromeError("Navidrome 未返回音频")
            return AudioResponse(connection, response)
        except BaseException:
            response.close()
            connection.close()
            raise


def _envelope(data: bytes) -> dict:
    payload = json.loads(data, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    response = payload.get("subsonic-response") if isinstance(payload, dict) else None
    if isinstance(response, dict) and response.get("status") == "ok" and "error" not in response:
        return response
    if isinstance(response, dict) and response.get("status") == "failed":
        error = response.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if type(code) is not int or code not in (0, 10, 20, 30, 40, 41, 42, 43, 44, 50, 60, 70):
            code = None
        raise NavidromeError("Navidrome 拒绝请求", code=code)
    raise NavidromeError("Navidrome 响应缺少有效状态")


class AudioResponse:
    """An audio response that owns its HTTP connection."""

    def __init__(self, connection, response):
        self._connection = connection
        self._response = response
        self.status = response.status
        self.headers = response.headers

    def read(self, size: int = -1) -> bytes:
        try:
            return self._response.read(None if size < 0 else size)
        except _TRANSPORT_ERRORS:
            self.close()
            raise NavidromeError("无法读取 Navidrome 音频") from None

    def close(self) -> None:
        try:
            self._response.close()
        finally:
            self._connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
