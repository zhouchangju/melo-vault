"""Loopback-only selection and browser handoff service.

CLI integration calls register() and packages web/index.html, app.css and app.js.
The listener password lives in HOME/listener.password, separate from Navidrome.
The optional HOME/runtime/private.url supplies the Tailscale host and scheme.
The optional HOME/runtime/public.url supplies one external HTTPS origin.
"""

import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import stat
import time
import unicodedata
from collections import deque
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from . import audio_index, catalog, collections, db, lyrics, mixes, relay_state, telemetry
from .mix_spec import (
    NO_RECORDING_YEARS,
    MixSpec,
    UnrecognizedSearchText,
    normalize,
    require_text,
)
from .mixes import _resolve_playlists
from .nav_transport import NavidromeError
from .relay_state import RequestError, boolean, integer, text

_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/lyrics.js": ("lyrics.js", "text/javascript; charset=utf-8"),
    "/offline.js": ("offline.js", "text/javascript; charset=utf-8"),
    "/telemetry.js": ("telemetry.js", "text/javascript; charset=utf-8"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
_WEB = Path(__file__).with_name("web")
_SESSION = "melo_relay_session"
_COOKIE_MAX_AGE = 400 * 24 * 60 * 60
_MAX_BODY = 64 * 1024
_MAX_TRANSPORT_BODY = 512 * 1024
_PLAYABLE_LIMIT = 100
_LOGIN_ATTEMPTS = 8
_TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PUBLIC_HTTPS_ORIGIN = re.compile(
    rf"https://((?:{_DNS_LABEL}\.)+{_DNS_LABEL})(?::443)?/?", re.ASCII | re.IGNORECASE,
)
_BYTE_RANGE = re.compile(r"bytes=(\d{0,18})-(\d{0,18})", re.ASCII)
_CONTENT_RANGE = re.compile(r"bytes (\d{1,18})-(\d{1,18})/(\d{1,18})", re.ASCII)
_UNSATISFIED_RANGE = re.compile(r"bytes \*/\d{1,18}", re.ASCII)

_COLLECTION_FIELDS = {
    "create": ({"name"}, {"description"}),
    "rename": ({"collection_id", "name"}, {"description"}),
    "delete": ({"collection_id"}, set()),
    "add": ({"collection_id", "key"}, {"note"}),
    "remove": ({"collection_id", "key"}, set()),
}


def _track_stats(track, global_actions, nav, sessions):
    online = max(track["play_count"] or 0, nav.get("plays", 0), sessions.get("online_plays", 0))
    dates = (track["last_played"], nav.get("last_seen"), sessions.get("last_played"))
    return {
        "play_count": online + sessions.get("offline_plays", 0),
        "last_played": max(filter(None, dates), key=datetime.fromisoformat, default=None),
        "completion_rate": sessions.get("completion_rate"),
        "liked": "like" in global_actions or (
            "dislike" not in global_actions and bool(track["liked"] or track["starred"])
        ),
    }


def _resolved_mix_spec(conn, raw):
    validated = MixSpec.validate(raw)
    spec = validated.json()
    for field, ids in _resolve_playlists(conn, validated).items():
        spec[field] = ["id:" + playlist_id for playlist_id in sorted(ids)]
    if not spec["seed"] and spec["mode"] in {"discover", "old", "random"}:
        spec["seed"] = datetime.now(UTC).date().isoformat()
    return spec


def _search_terms(value):
    return "".join(
        "" if char in "'’" else " " if unicodedata.category(char).startswith("P") else char
        for char in normalize(value)
    ).split()


def _search_mix(phrase, rows, limit, playable_only):
    terms = _search_terms(phrase)
    if not terms:
        raise RequestError(422, "没找到匹配的歌曲")
    needle = "".join(terms)
    matches = []
    for row in rows.values():
        if playable_only and not row["playable"]:
            continue
        fields = tuple("".join(_search_terms(field)) for field in (
            row["title"], *row["artists"], row["album"],
        ))
        title = fields[0]
        if not all(any(term in field for field in fields) for term in terms):
            continue
        rank = (
            not row["playable"], title != needle, needle not in title,
            not all(term in title for term in terms), len(title), row["key"],
        )
        matches.append((rank, row))
    if not matches:
        raise RequestError(422, "没找到匹配的歌曲")
    matches.sort(key=lambda match: match[0])
    items = [row for _, row in matches[:limit]]
    return {
        "kind": "search", "spec": None, "scene": "", "items": items, "warnings": [],
        "total": len(matches), "playable_count": sum(row["playable"] for row in items),
        "can_rerank": False,
    }


def _file_version(info):
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns


def _private_text(path, *, with_version=False, mode=None, strip=True):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077
            or (mode is not None and stat.S_IMODE(info.st_mode) != mode)
        ):
            raise ValueError("接力配置必须是当前用户独占的私有普通文件")
        data = handle.read(4097)
        version = _file_version(info)
        if with_version and version != _file_version(path.lstat()):
            raise ValueError("接力配置读取时已更改")
    if len(data) > 4096 or b"\0" in data:
        raise ValueError("接力配置内容无效")
    value = data.decode("utf-8")
    if strip:
        value = value.strip()
    return (value, version) if with_version else value


def _private_origin(home, port):
    try:
        value = _private_text(home / "runtime" / "private.url")
    except FileNotFoundError:
        return None
    origin = urlsplit(value)
    hostname = origin.hostname
    if (
        origin.scheme not in ("http", "https") or not hostname
        or origin.username is not None or origin.password is not None
        or origin.path not in ("", "/") or origin.query or origin.fragment
        or any(ord(char) < 33 or ord(char) == 127 or char in "?#\\" for char in value)
        or origin.netloc.endswith(":")
        or origin.port not in (None, 443, 4533, port)
    ):
        raise ValueError("私网接力地址无效")
    if hostname in {"localhost", "127.0.0.1", "::1"}:
        return None
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.){2,}ts\.net", hostname):
            raise ValueError("私网接力地址必须属于 Tailscale") from None
        if origin.scheme == "https" and origin.port in (None, 443):
            return (f"{hostname}:443" if origin.port else hostname), "https"
        host = hostname
    else:
        if ip not in _TAILSCALE_V4 and ip not in _TAILSCALE_V6:
            raise ValueError("私网接力地址必须属于 Tailscale")
        host = f"[{ip}]" if ip.version == 6 else str(ip)
    if origin.port == 443 and port != 443:
        raise ValueError("私网接力地址无效")
    return f"{host}:{port}", origin.scheme


def _public_https_host(home):
    try:
        value = _private_text(home / "runtime" / "public.url", mode=0o600, strip=False)
    except FileNotFoundError:
        return None
    match = _PUBLIC_HTTPS_ORIGIN.fullmatch(value.removesuffix("\n"))
    if match:
        hostname = match[1].lower()
        suffix = hostname.rsplit(".", 1)[1]
        if len(hostname) <= 253 and suffix != "localhost" and not re.fullmatch(r"[0-9]+|0x[0-9a-f]*", suffix):
            return hostname
    raise ValueError("公开 HTTPS 接力地址无效")


def _media_error():
    return RequestError(502, "无法连接音乐服务或音乐服务请求失败")


class Sessions:
    def __init__(self, home, password_file, account):
        self.home = home
        self.password_file = password_file
        self.account = account
        with closing(db.connect(self.home)) as conn, db.transaction(conn):
            self.credential = self._read_credential()
            if self.credential is None:
                raise ValueError("无法读取私有听众口令文件")
            relay_state.initialize(conn)
            relay_state.clear_sessions(conn, keep_fingerprint=self.credential[2])
        self.failures = deque()
        self.lock = Lock()

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode("utf-8")).digest()

    @staticmethod
    def _fingerprint(digest, version):
        return hashlib.sha256(json.dumps([digest.hex(), *version]).encode("ascii")).hexdigest()

    def _read_credential(self):
        try:
            password, version = _private_text(self.password_file, with_version=True)
        except (OSError, ValueError):
            return None
        if password:
            digest = self.digest(password)
            return digest, version, self._fingerprint(digest, version)
        return None

    def _current_credential(self):
        with self.lock:
            credential = self._read_credential()
            changed = credential != self.credential
            self.credential = credential
        if changed:
            with closing(db.connect(self.home)) as conn:
                relay_state.clear_sessions(conn, keep_fingerprint=credential[2] if credential else None)
        return credential

    def login(self, password, previous, host):
        credential = self._current_credential()
        if credential is None:
            raise RequestError(401, "听众口令暂不可用")
        now = time.monotonic()
        with self.lock:
            while self.failures and self.failures[0] <= now - 60:
                self.failures.popleft()
            if len(self.failures) >= _LOGIN_ATTEMPTS:
                raise RequestError(429, "登录尝试过多，请稍后再试")
            if not secrets.compare_digest(credential[0], self.digest(password)):
                self.failures.append(now)
                raise RequestError(401, "口令不正确")
        token = secrets.token_urlsafe(32)
        with closing(db.connect(self.home)) as conn:
            relay_state.create_session(
                conn, self.digest(token).hex(), self.account, host, credential[2],
                previous_hash=self.digest(previous).hex() if previous else "",
            )
        return token

    def authorized(self, token, host):
        credential = self._current_credential()
        if credential is None or not token:
            return False
        with closing(db.connect(self.home)) as conn:
            return relay_state.has_session(conn, self.digest(token).hex(), self.account, host, credential[2])

    def renew(self, token, host, *, conn=None):
        credential = self._current_credential()
        if credential is None or not token:
            return False
        token_hash = self.digest(token).hex()
        if conn is not None:
            return relay_state.touch_session(conn, token_hash, self.account, host, credential[2])
        with closing(db.connect(self.home)) as connection:
            return relay_state.touch_session(connection, token_hash, self.account, host, credential[2])

    def logout(self, token, host):
        if token:
            with closing(db.connect(self.home)) as conn:
                relay_state.delete_session(conn, self.digest(token).hex(), self.account, host)


class RelayServer(ThreadingHTTPServer):
    request_timeout = 10
    audio_idle_timeout = 300.0
    audio_write_poll = 0.5

    def __init__(self, home, port):
        self.home = Path(home)
        self.stopping = Event()
        self.transport_lock = Lock()
        self.star_lock = Lock()
        self.client = self._client()
        identity = [self.client.server_key, self.client.username] if self.client else []
        self.account = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        self.sessions = Sessions(self.home, self.home / "listener.password", self.account)
        super().__init__(("127.0.0.1", port), RelayHandler)
        try:
            actual_port = self.server_port
            self.hosts = {
                f"127.0.0.1:{actual_port}": "http",
                f"localhost:{actual_port}": "http",
                f"[::1]:{actual_port}": "http",
            }
            private = _private_origin(self.home, actual_port)
            if private:
                authority, scheme = private
                self.hosts[authority] = scheme
                if scheme == "https" and authority.endswith(".ts.net:443"):
                    self.hosts[authority.removesuffix(":443")] = scheme
                elif scheme == "https" and authority.endswith(".ts.net"):
                    self.hosts[f"{authority}:443"] = scheme
                    self.hosts[f"{authority}:{actual_port}"] = scheme
            for authority, scheme in list(self.hosts.items()):
                if actual_port == (443 if scheme == "https" else 80):
                    self.hosts[authority.removesuffix(f":{actual_port}")] = scheme
        except (OSError, ValueError):
            self.server_close()
            raise ValueError("无法读取有效的私网接力地址") from None
        try:
            public = _public_https_host(self.home)
            if public:
                aliases = (public, f"{public}:443")
                if any(self.hosts.get(authority) == "http" for authority in aliases):
                    raise ValueError("公开 HTTPS 接力地址与现有 HTTP 地址冲突")
                self.hosts.update(dict.fromkeys(aliases, "https"))
        except (OSError, ValueError):
            self.server_close()
            raise ValueError("无法读取有效的公开 HTTPS 接力地址") from None

    def _client(self):
        try:
            (self.home / "navidrome.json").lstat()
        except FileNotFoundError:
            return None
        from . import navidrome

        try:
            return navidrome.Client.from_home(self.home)
        except (OSError, ValueError):
            raise ValueError("无法读取音乐服务配置") from None

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(self.request_timeout)
        return sock, address

    def shutdown(self):
        self.stopping.set()
        super().shutdown()

    def handle_error(self, request, client_address):
        pass


class RelayHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", (
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "img-src 'self'; media-src 'self' blob:; connect-src 'self'; "
            "worker-src 'self'; manifest-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        ))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        self._json({"error": "HTTP 请求无效"}, code)

    def _start(self, status, headers):
        self._responded = True
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()

    def _send(self, status, raw, content_type, headers):
        self._start(status, {"Content-Type": content_type, "Content-Length": str(len(raw)), **headers})
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _json(self, payload, status=200, **headers):
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, raw, "application/json; charset=utf-8", headers)

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        self._responded = False
        try:
            self._route()
        except RequestError as exc:
            if not self._responded:
                self._json(exc.payload, exc.status)
        except (OSError, ValueError, sqlite3.Error):
            if not self._responded:
                self._json({"error": "接力服务暂时无法处理请求"}, 500)

    def _check_origin(self, *, required):
        origins = self.headers.get_all("Origin", [])
        scheme = self.server.hosts[self.host]
        expected = {f"{scheme}://{self.host}"}
        explicit_https = f"{self.host}:443"
        if scheme == "https" and self.server.hosts.get(explicit_https) == "https":
            expected.add(f"https://{explicit_https}")
        if (required or origins) and (len(origins) != 1 or origins[0] not in expected):
            raise RequestError(403, "请求来源不受信任")

    def _route(self):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self.server.hosts:
            raise RequestError(403, "接力地址不受信任")
        self.host = hosts[0].lower()
        if self.server.hosts[self.host] == "https":
            canonical = self.host.removesuffix(":443")
            if self.server.hosts.get(canonical) == "https":
                self.host = canonical
        try:
            url = urlsplit(self.path)
        except ValueError:
            raise RequestError(400, "请求地址无效") from None
        if (url.scheme or url.netloc or url.fragment
                or (url.query and url.path not in ("/api/audio", "/api/lyrics"))):
            raise RequestError(400, "请求地址无效")
        method, path = self.command, url.path

        if path in _STATIC and method in ("GET", "HEAD"):
            filename, content_type = _STATIC[path]
            try:
                raw = (_WEB / filename).read_bytes()
            except FileNotFoundError:
                raise RequestError(404, "页面资源不存在") from None
            self._send(200, raw, content_type, {})
            return
        if not path.startswith("/api/"):
            raise RequestError(404, "请求地址不存在")

        self._check_origin(required=method == "POST")
        token = self._token()
        if method == "POST" and path == "/api/login":
            password = text(self._body(), "password", 4096)
            token = self.server.sessions.login(password, token, self.host)
            self._json({"ok": True}, **self._cookie(token))
            return
        if not self.server.sessions.authorized(token, self.host):
            raise RequestError(401, "请先登录")
        if method == "POST" and path == "/api/logout":
            self._body()
            self.server.sessions.logout(token, self.host)
            self._json({"ok": True}, **self._cookie(""))
            return
        if method in ("GET", "HEAD") and path == "/api/audio":
            self._audio(url.query)
            return
        if method == "GET" and path == "/api/lyrics":
            self._lyrics(url.query)
            return

        operations = {
            ("GET", "/api/cache-index"): self._cache_index,
            ("GET", "/api/home"): self._home,
            ("GET", "/api/insights"): self._insights,
            ("GET", "/api/collections"): self._list_collections,
            ("GET", "/api/state"): self._state,
            ("POST", "/api/mix"): self._mix,
            ("POST", "/api/mixes/save"): self._save_mix,
            ("POST", "/api/preferences"): self._preferences,
            ("POST", "/api/feedback"): self._feedback,
            ("POST", "/api/telemetry"): self._record_telemetry,
            ("POST", "/api/track-meta"): self._track_meta,
            ("POST", "/api/annotations"): self._annotations,
            ("POST", "/api/collections"): self._change_collection,
            ("POST", "/api/collections/tracks"): self._collection_tracks,
            ("POST", "/api/sync"): self._sync,
            ("POST", "/api/transport"): self._transport,
        }
        operation = operations.get((method, path))
        if operation is None:
            raise RequestError(404, "请求地址不存在")
        max_bytes = _MAX_TRANSPORT_BODY if path == "/api/transport" else _MAX_BODY
        body = self._body(max_bytes=max_bytes) if method == "POST" else {}
        if method == "POST" and not self.server.sessions.authorized(token, self.host):
            raise RequestError(401, "请先登录")
        headers = {}
        with closing(db.connect(self.server.home)) as conn:
            if path == "/api/mix" and self.server.client is not None:
                from . import listening

                listening.catch_up(conn, self.server.home, self.server.client)
            result = operation(conn, body)
            if path == "/api/home":
                if not self.server.sessions.renew(token, self.host, conn=conn):
                    raise RequestError(401, "请先登录")
                headers.update(self._cookie(token))
                if self.server.client is not None:
                    headers["X-Melo-Telemetry-Scope"] = self.server.account
        self._json(result, **headers)

    def _token(self):
        cookies = self.headers.get_all("Cookie", [])
        if len(cookies) == 1:
            jar = SimpleCookie()
            try:
                jar.load(cookies[0])
            except CookieError:
                return ""
            if _SESSION in jar:
                return jar[_SESSION].value
        return ""

    def _cookie(self, token):
        secure = "; Secure" if self.server.hosts[self.host] == "https" else ""
        age = _COOKIE_MAX_AGE if token else 0
        return {"Set-Cookie": f"{_SESSION}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{secure}"}

    def _body(self, *, max_bytes=_MAX_BODY):
        if self.headers.get_all("Transfer-Encoding"):
            raise RequestError(400, "请求编码无效")
        if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
            raise RequestError(415, "请求必须使用 JSON")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise RequestError(400, "请求长度无效")
        length = int(lengths[0])
        if length > max_bytes:
            raise RequestError(413, "请求内容过长")
        try:
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            raise RequestError(400, "请求 JSON 无效") from None
        if len(raw) != length or not isinstance(body, dict):
            raise RequestError(400, "请求 JSON 无效")
        return body

    def _catalog(self, conn, *, playback_keys=False, tracks=None):
        client = self.server.client
        if tracks is None:
            tracks = catalog.tracks(conn, server_key=client.server_key if client else "")
        rows = {}
        for track in tracks:
            own = bool(client and track["server_key"] == client.server_key)
            if not own and not track["qq_mid"]:
                continue
            playable = bool(own and track["nav_id"] and not track["missing"])
            row = {
                "key": track["key"],
                "title": track["title"],
                "artists": track["artists"],
                "album": track["album"] or "",
                "duration": (track["duration"] or 0) if own else 0,
                "playable": playable,
                "reasons": [],
            }
            if own and track["nav_id"]:
                row["nav_id"] = track["nav_id"]
            if track["qq_mid"]:
                row["qq_mid"] = track["qq_mid"]
            rows[row["key"]] = row
            if playback_keys and own and track["nav_key"] != row["key"]:
                rows[track["nav_key"]] = row | {"key": track["nav_key"]}
        return rows

    def _home(self, conn, body):
        from . import mixes

        rows = self._catalog(conn)
        playable = [row for row in rows.values() if row["playable"]]
        return {
            "tracks": len(rows), "playable": len(playable), "mixes": mixes.names(conn),
            "items": playable[:_PLAYABLE_LIMIT],
        }

    def _cache_index(self, conn, body):
        client = self.server.client
        scope = audio_index.scope_for(client)
        if client is None:
            return {"scope": scope, "items": []}
        tracks = catalog.tracks(conn, server_key=client.server_key)
        entries = audio_index.current_entries(self.server.home, client, tracks)
        items = []
        if entries:
            tracks = [track for track in tracks if track["nav_key"] in entries]
            by_id = {track["nav_id"]: entries[track["nav_key"]] for track in tracks}
            fields = ("key", "nav_id", "title", "artists", "album", "duration", "playable")
            for row in self._catalog(conn, playback_keys=True, tracks=tracks).values():
                if row["playable"]:
                    items.append({field: row[field] for field in fields} | by_id[row["nav_id"]])
        return {"scope": scope, "items": items}

    def _mix(self, conn, body):
        source = body.keys() & {"text", "name", "spec"}
        if len(source) > 1 or body.keys() - {"text", "name", "spec", "limit", "playable_only", "offset"}:
            raise RequestError(400, "请选择一种选歌条件")
        limit = integer(body, "limit", 1, _PLAYABLE_LIMIT, default=_PLAYABLE_LIMIT if source else 20)
        playable_only = boolean(body, "playable_only", default=False)
        if not (source or playable_only):
            raise RequestError(400, "请输入选歌条件或选择已保存的规则")
        if source and "offset" in body:
            raise RequestError(400, "仅列出可播曲目时可指定分页偏移")
        offset = integer(body, "offset", default=0)
        with db.transaction(conn, write=False):
            client = self.server.client
            tracks = catalog.tracks(conn, server_key=client.server_key if client else "")
            rows = self._catalog(conn, tracks=tracks)
            if not source:
                end = offset + limit
                items = []
                total = 0
                for row in rows.values():
                    if row["playable"]:
                        if offset <= total < end:
                            items.append(row)
                        total += 1
                return {
                    "items": items, "warnings": [], "scene": "", "playable_count": len(items),
                    "offset": offset, "total": total, "tracks": len(rows),
                }
            return self._rule_mix(conn, body, tracks, rows, limit, playable_only)

    def _rule_mix(self, conn, body, tracks, rows, limit, playable_only):
        from . import mixes

        try:
            if "text" in body:
                phrase = text(body, "text", 500)
                try:
                    raw = mixes.parse(conn, phrase, tracks=tracks)
                except UnrecognizedSearchText:
                    return _search_mix(phrase, rows, limit, playable_only)
            elif "name" in body:
                raw = mixes.load(conn, text(body, "name", 120))
            else:
                raw = body["spec"]
            spec = _resolved_mix_spec(conn, raw)
            spec["limit"] = min(limit, spec["limit"])
            spec["playable_only"] = playable_only or spec["playable_only"]
            client = self.server.client
            result = mixes.generate(conn, spec, tracks=tracks, server_key=client.server_key if client else "")
        except RequestError:
            raise
        except ValueError as error:
            if str(error) == NO_RECORDING_YEARS:
                raise RequestError(422, NO_RECORDING_YEARS) from None
            raise RequestError(422, "无法生成歌单，请检查选歌条件或规则名称") from None
        items = []
        for match in result["items"]:
            row = rows.get(match["key"])
            if row is None or (spec["playable_only"] and not row["playable"]):
                continue
            details = {}
            if not match.get("nav_id") or match["nav_id"] == row.get("nav_id"):
                details = {key: match[key] for key in ("reasons", "score") if key in match}
            items.append(row | details)
        items = items[:spec["limit"]]
        playable_count = sum(row["playable"] for row in items)
        missing = len(items) - playable_count
        warnings = list(result["warnings"])
        if not items and result["items"]:
            warnings.append("当前曲库没有可用的匹配曲目")
        return {
            "items": items, "warnings": warnings, "scene": spec["scene"], "spec": spec,
            "playable_count": playable_count, "can_rerank": bool(missing and not spec["playable_only"]),
        }

    def _save_mix(self, conn, body):
        from . import mixes

        if body.keys() != {"name", "spec"}:
            raise RequestError(400, "请提供歌单名称和选歌规则")
        try:
            name = require_text(text(body, "name", 120), "歌单名称", maximum=120)
        except RequestError:
            raise
        except ValueError:
            raise RequestError(400, "歌单名称无效") from None
        with db.transaction(conn):
            try:
                spec = _resolved_mix_spec(conn, body["spec"])
                if name in mixes.names(conn):
                    raise RequestError(409, "这个歌单名称已存在，请换一个名称")
                saved = mixes.save(conn, name, spec)
            except RequestError:
                raise
            except ValueError:
                raise RequestError(422, "选歌规则无效，请重新选歌") from None
            return saved | {"mixes": mixes.names(conn)}

    def _feedback_tracks(self, conn, keys, *, account_only=False):
        if not keys:
            return {}
        client = self.server.client
        server_key = client.server_key if client else ""
        load = catalog.account_recordings if account_only else catalog.tracks
        tracks = load(conn, server_key=server_key)
        by_key = {}
        for track in tracks:
            by_key[track["key"]] = track
            if track["nav_key"]:
                by_key[track["nav_key"]] = track
        if any(key not in by_key for key in keys):
            raise RequestError(404, "找不到曲目")
        return {key: by_key[key] for key in keys}

    def _preferences(self, conn, body):
        from . import mixes

        keys = body.get("keys")
        if body.keys() != {"keys", "scene"} or not isinstance(keys, list) or len(keys) > _PLAYABLE_LIMIT:
            raise RequestError(400, "请提供场景和最多 100 个曲目标识")
        keys = [text({"key": key}, "key", 256) for key in keys]
        scene = text(body, "scene", 120, empty=True)
        try:
            scene = require_text(scene, "场景", maximum=120, empty=True)
        except ValueError:
            raise RequestError(400, "请求场景无效") from None
        with db.transaction(conn, write=False):
            client = self.server.client
            tracks = self._feedback_tracks(conn, keys)
            return {"states": mixes.preferences(conn, tracks, scene=scene, server_key=client.server_key if client else "")}

    def _feedback(self, conn, body):
        from . import mixes

        key = text(body, "key", 256)
        action = text(body, "action", 16)
        if action not in ("like", "dislike", "avoid", "fit", "snooze", "reset"):
            raise RequestError(400, "反馈操作无效")
        enabled = boolean(body, "enabled") if "enabled" in body else None
        if action == "reset" and enabled is not None:
            raise RequestError(400, "重置反馈不接受 enabled")
        scene = text(body, "scene", 120, default="", empty=True)
        note = text(body, "note", 500, default="", empty=True)
        days = integer(body, "days", 1, 365) if "days" in body else None
        client = self.server.client
        sync_star = bool(client and not normalize(scene) and action in ("like", "dislike"))
        with self.server.star_lock if sync_star else nullcontext():
            with db.transaction(conn):
                track = self._feedback_tracks(conn, [key])[key]
                options = {"server_key": client.server_key if client else ""}
                if enabled is not None:
                    options["enabled"] = enabled
                if track["qq_mid"] is not None:
                    options["track"] = track
                try:
                    result = mixes.feedback(conn, key, action, scene=scene, note=note, days=days, **options)
                except ValueError:
                    raise RequestError(422, "无法保存反馈，请检查反馈条件") from None
            if sync_star and track["nav_id"] and not track["missing"]:
                if action == "like" and enabled is not False:
                    self._sync_star(conn, client, track, starred=True)
                elif (action == "like" and result.get("removed")) or (action == "dislike" and enabled is not False):
                    self._sync_star(conn, client, track, starred=False)
        if enabled is not None:
            return result
        return {"ok": True}

    def _sync_star(self, conn, client, track, *, starred):
        from .navidrome import _get_song

        nav_id = track["nav_id"]
        recording = catalog.publication_recordings(conn, client.server_key, (nav_id,)).get(nav_id)
        if recording is None or recording["nav_key"] != track["nav_key"]:
            return
        try:
            song = _get_song(client, nav_id, expected=recording, allow_retired=True)
            if song is None or not catalog.publication_identity_matches(recording, song):
                return
            client.call("star" if starred else "unstar", id=nav_id)
        except (OSError, ValueError):
            return
        with db.transaction(conn):
            conn.execute("""
                UPDATE nav_track SET starred = ? WHERE server_key = ? AND nav_id = ? AND nav_key = ?
            """, (starred, client.server_key, track["nav_id"], track["nav_key"]))

    def _record_telemetry(self, conn, body):
        events = body.get("events")
        if body.keys() != {"events"} or not isinstance(events, list) or len(events) > 50:
            raise RequestError(400, "请提供最多 50 条播放会话")
        client = self.server.client
        if client is None:
            raise RequestError(422, "请先配置音乐服务")
        scopes = self.headers.get_all("X-Melo-Telemetry-Scope", [])
        if scopes and scopes != [self.server.account]:
            raise RequestError(409, "播放会话所属的音乐账号已变更")
        try:
            with db.transaction(conn):
                return telemetry.record_batch(conn, client.server_key, events)
        except ValueError:
            raise RequestError(400, "播放会话数据无效") from None

    def _recording_stats(self, conn, tracks):
        from . import listening

        client = self.server.client
        server_key = client.server_key if client else ""
        nav = listening.signals(conn, client.server_key) if client else {}
        sessions = telemetry.signals(conn, client.server_key) if client else {}
        preferences = mixes.preferences(conn, tracks, server_key=server_key)
        return {
            key: _track_stats(track, preferences[key]["global"], nav.get(track["nav_id"], {}), sessions.get(key, {}))
            for key, track in tracks.items()
        }

    def _active_annotations(self, conn, tracks):
        client = self.server.client
        server_key = client.server_key if client else ""
        aliases = catalog.recording_aliases(conn, tracks.values())
        notes = {}
        for alias, rows in mixes._annotation_rows(conn, datetime.now(UTC), server_key=server_key).items():
            if (track := aliases.get(alias)) is not None:
                notes.setdefault(track["key"], []).extend(
                    {field: row[field] for field in ("annotation_id", "tag", "scene", "note")}
                    for row in rows if row["enabled"]
                )
        return notes

    def _insights(self, conn, body):
        client = self.server.client
        server_key = client.server_key if client else ""
        with db.transaction(conn, write=False):
            tracks = catalog.account_recordings(conn, server_key)
            rows = self._catalog(conn, tracks=tracks)
            stats = self._recording_stats(conn, {track["key"]: track for track in tracks})
            items = [row | stats[key] for key, row in rows.items()]
            annotated = self._active_annotations(conn, {track["key"]: track for track in tracks})
            profile = telemetry.profile(conn, server_key)
            folders = collections.list_collections(conn, server_key=server_key, tracks=tracks)

        def recency(row):
            return -datetime.fromisoformat(row["last_played"]).timestamp() if row["last_played"] else float("inf")

        liked = sorted((row for row in items if row["liked"]),
                       key=lambda row: (recency(row), -row["play_count"], row["key"]))
        recent = sorted((row for row in items if row["last_played"]),
                        key=lambda row: (recency(row), row["key"]))
        top = sorted((row for row in items if row["play_count"] > 0),
                     key=lambda row: (-row["play_count"], recency(row), row["key"]))
        summary = {field: profile[field] for field in (
            "total_listened_ms", "offline_plays", "avg_completion_rate", "time_buckets", "top_scenes",
        )}
        summary.update(total_plays=sum(row["play_count"] for row in items), liked_count=len(liked),
                       annotated_count=sum(bool(rows) for rows in annotated.values()), collections_count=len(folders))
        return {
            "summary": summary, "liked_tracks": liked[:100], "recent_tracks": recent[:50],
            "top_tracks": top[:50], "collections": folders,
        }

    def _track_meta(self, conn, body):
        keys = body.get("keys")
        if body.keys() != {"keys"} or not isinstance(keys, list) or len(keys) > _PLAYABLE_LIMIT:
            raise RequestError(400, "请提供最多 100 个曲目标识")
        keys = [text({"key": key}, "key", 256) for key in keys]
        if not keys:
            return {"meta": {}}
        with db.transaction(conn, write=False):
            requested = self._feedback_tracks(conn, keys, account_only=True)
            tracks = {row["key"]: row for row in requested.values()}
            stats = self._recording_stats(conn, tracks)
            notes = self._active_annotations(conn, tracks)
            client = self.server.client
            memberships = collections.track_memberships(conn, tracks, server_key=client.server_key if client else "")
            return {"meta": {
                key: stats[row["key"]] | {
                    "annotations": notes.get(row["key"], []),
                    "collections": memberships.get(row["key"], []),
                }
                for key, row in requested.items()
            }}

    def _annotations(self, conn, body):
        key = text(body, "key", 256)
        client = self.server.client
        server_key = client.server_key if client else ""
        if body.keys() == {"key", "annotation_id", "enabled"}:
            annotation_id = integer(body, "annotation_id", 1, 2**63 - 1)
            enabled = boolean(body, "enabled")
            with db.transaction(conn):
                track = self._feedback_tracks(conn, [key], account_only=True)[key]
                notes = mixes._annotation_rows(conn, datetime.now(UTC), server_key=server_key)
                if not any(row["annotation_id"] == annotation_id
                           for alias in (track["key"], track["nav_key"]) for row in notes[alias]):
                    raise RequestError(404, "找不到此曲目的标注")
                return mixes.set_annotation_enabled(
                    conn, key, annotation_id, enabled=enabled, server_key=server_key,
                )
        if body.keys() - {"key", "tags", "scene", "note"}:
            raise RequestError(400, "标注请求字段无效")
        tags = body.get("tags", [])
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise RequestError(400, "标签需要文字数组")
        scene = text(body, "scene", 120, default="", empty=True)
        note = text(body, "note", 1000, default="", empty=True)
        with db.transaction(conn):
            self._feedback_tracks(conn, [key], account_only=True)
            try:
                return mixes.annotate(conn, key, tags=tags, scene=scene, note=note, server_key=server_key)
            except ValueError:
                raise RequestError(422, "无法保存标注，请检查标签或备注") from None

    def _list_collections(self, conn, body):
        client = self.server.client
        server_key = client.server_key if client else ""
        with db.transaction(conn, write=False):
            tracks = catalog.account_recordings(conn, server_key)
            return {"collections": collections.list_collections(conn, server_key=server_key, tracks=tracks)}

    def _change_collection(self, conn, body):
        action = text(body, "action", 16)
        if action not in _COLLECTION_FIELDS:
            raise RequestError(400, "收藏夹操作无效")
        required, optional = _COLLECTION_FIELDS[action]
        fields = body.keys() - {"action"}
        if not required <= fields <= required | optional:
            raise RequestError(400, "收藏夹请求字段无效")
        client = self.server.client
        server_key = client.server_key if client else ""
        with db.transaction(conn):
            collection_id = text(body, "collection_id", 200) if "collection_id" in required else None
            if collection_id is not None:
                self._get_collection(conn, collection_id, server_key=server_key)
            try:
                if action in ("create", "rename"):
                    name = text(body, "name", 200)
                    description = {"description": text(body, "description", 1000, empty=True)} if "description" in fields else {}
                    if action == "create":
                        result = collections.create(conn, name, server_key=server_key, **description)
                    else:
                        result = collections.rename(conn, collection_id, name, server_key=server_key, **description)
                    if result["items"]:
                        entries = self._collection_entries(conn, result, server_key)
                        result["items"] = [entry for _, entry in entries.values()]
                        result["track_count"] = len(entries)
                elif action == "delete":
                    result = collections.delete(conn, collection_id, server_key=server_key)
                else:
                    key = text(body, "key", 256)
                    self._feedback_tracks(conn, [key], account_only=True)
                    if action == "add":
                        note = text(body, "note", 1000, default="", empty=True)
                        result = collections.add_track(conn, collection_id, key, note=note, server_key=server_key)
                    else:
                        result = collections.remove_track(conn, collection_id, key, server_key=server_key)
            except RequestError:
                raise
            except ValueError:
                raise RequestError(422, "无法更新收藏夹，请检查名称或内容") from None
            return result | self._list_collections(conn, {})

    def _get_collection(self, conn, collection_id, *, server_key):
        try:
            return collections.get(conn, collection_id, server_key=server_key)
        except ValueError:
            raise RequestError(404, "找不到收藏夹") from None

    def _collection_entries(self, conn, folder, server_key):
        tracks = catalog.account_recordings(conn, server_key)
        aliases = catalog.recording_aliases(conn, tracks)
        entries = {}
        for entry in folder["items"]:
            if (track := aliases.get(entry["track_key"])) is not None:
                entries.setdefault(track["key"], (track, entry))
        return entries

    def _collection_tracks(self, conn, body):
        if body.keys() != {"collection_id"}:
            raise RequestError(400, "请提供收藏夹标识")
        collection_id = text(body, "collection_id", 200)
        client = self.server.client
        server_key = client.server_key if client else ""
        with db.transaction(conn, write=False):
            folder = self._get_collection(conn, collection_id, server_key=server_key)
            entries = self._collection_entries(conn, folder, server_key)
            del folder["items"]
            folder["track_count"] = len(entries)
            roster = {key: track for key, (track, _) in entries.items()}
            rows = self._catalog(conn, tracks=roster.values())
            stats = self._recording_stats(conn, roster)
            return {"collection": folder, "items": [
                rows[key] | stats[key] | {"added_at": entry["added_at"], "note": entry["note"]}
                for key, (_, entry) in entries.items()
            ]}

    def _sync(self, conn, body):
        from . import listening, navidrome

        client = self.server.client
        if client is None:
            raise RequestError(422, "请先配置音乐服务")
        try:
            navidrome.sync(conn, client)
            listening.ingest(conn, self.server.home, client.server_key, client.username)
        except (OSError, ValueError, sqlite3.Error):
            raise _media_error() from None
        return self._home(conn, body)

    def _queue_response(self, playback):
        known = self.headers.get("X-Melo-Queue")
        if known is None:
            return playback
        raw = json.dumps(playback["items"], ensure_ascii=False, allow_nan=False, sort_keys=True)
        revision = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if known == revision:
            del playback["items"]
        playback["queue_revision"] = revision
        return playback

    def _state(self, conn, body):
        return self._queue_response(relay_state.read(conn, self.server.account).public())

    def _playback_lookup(self, conn, queued_ids):
        rows = self._catalog(conn, playback_keys=True)
        recordings = None

        def lookup(key, nav_id=None):
            nonlocal recordings
            track = rows.get(key)
            if not track or not track["playable"]:
                return None
            if nav_id is None or nav_id == track["nav_id"]:
                return track
            if recordings is None:
                recordings = catalog.publication_recordings(conn, self.server.client.server_key, queued_ids)
            recording = recordings.get(nav_id)
            if recording is not None and recording["nav_id"] == track["nav_id"]:
                return track
            return None

        return lookup

    def _transport(self, conn, body):
        request = relay_state.Transport.parse(body)

        with self.server.transport_lock:
            playback, events = relay_state.apply(
                conn, self.server.account, request, lambda nav_ids: self._playback_lookup(conn, nav_ids),
            )
            for nav_id, state, position in events:
                try:
                    self.server.client.call(
                        "reportPlayback", mediaId=nav_id, mediaType="song",
                        state=state, positionMs=position,
                    )
                except (OSError, ValueError):
                    playback["reporting_warning"] = "接力状态已保存，音乐服务的播放记录上报失败。"
        return self._queue_response(playback)

    def _media_track(self, query, *, require_nav_id=False):
        try:
            params = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=2)
            if set(params) - {"key", "nav_id"} or any(len(values) != 1 for values in params.values()):
                raise ValueError
            fields = {name: values[0] for name, values in params.items()}
            key = text(fields, "key", 256)
            nav_id = text(fields, "nav_id", 256) if require_nav_id else fields.get("nav_id")
        except (KeyError, ValueError):
            raise RequestError(400, "播放曲目键无效") from None
        with closing(db.connect(self.server.home)) as conn, db.transaction(conn, write=False):
            track = self._playback_lookup(conn, (nav_id,))(key, nav_id)
            if require_nav_id and track:
                recordings = catalog.publication_recordings(
                    conn, self.server.client.server_key, (track["nav_id"],)
                )
                track = recordings.get(track["nav_id"])
        if not track:
            raise RequestError(404, "找不到可播放的曲目")
        return track

    def _lyrics(self, query):
        from .navidrome import _get_song

        track = self._media_track(query, require_nav_id=True)
        client = self.server.client
        nav_id = track["nav_id"]
        try:
            song = _get_song(client, nav_id, allow_retired=True)
            if song is None or not catalog.publication_identity_matches(track, song):
                raise RequestError(404, "找不到可播放的曲目")
            payload = client.call("getLyricsBySongId", id=nav_id, enhanced="true")
            raw = lyrics.encode(payload, track["nav_key"])
        except NavidromeError as error:
            if error.code == 70:
                raise RequestError(404, "找不到可播放的曲目") from None
            raise RequestError(502, "暂时无法读取歌词") from None
        except RequestError:
            raise
        except (OSError, TypeError, ValueError):
            raise RequestError(502, "暂时无法读取歌词") from None
        self._send(200, raw, "application/json; charset=utf-8", {})

    def _audio(self, query):
        track = self._media_track(query)
        ranges = self.headers.get_all("Range", [])
        match = _BYTE_RANGE.fullmatch(ranges[0]) if len(ranges) == 1 else None
        if ranges and not _valid_range(match):
            self._unsatisfied()
            return

        try:
            response = self.server.client.stream(track["nav_id"], range_header=ranges[0] if ranges else None)
        except HTTPError as exc:
            if exc.code == 416 and match:
                with closing(exc):
                    self._unsatisfied(exc.headers.get("Content-Range"))
                return
            exc.close()
            raise _media_error() from None
        except (OSError, ValueError):
            raise _media_error() from None

        with closing(response):
            if response.status == 416 and match:
                self._unsatisfied(response.headers.get("Content-Range"))
                return
            try:
                headers, remaining = _audio_headers(response, match)
                if self.command == "HEAD":
                    self._start(response.status, headers)
                    return
                chunk = _audio_chunk(response, remaining)
                if not chunk and remaining:
                    raise ValueError
            except (OSError, ValueError):
                raise _media_error() from None
            self._start(response.status, headers)
            self.wfile.flush()
            try:
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                pass
            self.connection.settimeout(min(self.server.audio_write_poll, self.server.audio_idle_timeout))
            while chunk:
                self._write_audio(chunk)
                if remaining is not None:
                    remaining -= len(chunk)
                chunk = _audio_chunk(response, remaining)

    def _write_audio(self, chunk):
        idle_timeout = self.server.audio_idle_timeout
        deadline = time.monotonic() + idle_timeout
        view = memoryview(chunk)
        while view:
            if self.server.stopping.is_set():
                raise BrokenPipeError
            try:
                sent = self.connection.send(view)
            except TimeoutError:
                if time.monotonic() >= deadline:
                    raise
                continue
            if not sent:
                raise BrokenPipeError
            view = view[sent:]
            deadline = time.monotonic() + idle_timeout

    def _unsatisfied(self, content_range=None):
        headers = {"Accept-Ranges": "bytes"}
        if content_range and _UNSATISFIED_RANGE.fullmatch(content_range):
            headers["Content-Range"] = content_range
        self._json({"error": "音频范围无效或超出文件"}, 416, **headers)


def _valid_range(match):
    if not match:
        return False
    start, end = match.groups()
    if not start:
        return bool(end and int(end) > 0)
    return not end or int(start) <= int(end)


def _audio_headers(response, match):
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if not re.fullmatch(r"audio/[a-z0-9.+_-]+|application/(?:octet-stream|ogg)", content_type):
        raise ValueError
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError
    length = response.headers.get("Content-Length")
    remaining = None
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,18}", length):
            raise ValueError
        remaining = int(length)
    headers = {"Content-Type": content_type, "Accept-Ranges": "bytes"}
    if match:
        raw_range = response.headers.get("Content-Range", "")
        content_range = _CONTENT_RANGE.fullmatch(raw_range)
        if response.status != 206 or not content_range:
            raise ValueError
        start, end, total = map(int, content_range.groups())
        first, last = match.groups()
        expected_start = int(first) if first else max(0, total - int(last))
        expected_end = min(int(last), total - 1) if first and last else total - 1
        if not 0 <= start <= end < total or (start, end) != (expected_start, expected_end):
            raise ValueError
        if remaining is not None and remaining != end - start + 1:
            raise ValueError
        remaining = end - start + 1
        headers["Content-Range"] = raw_range
    elif response.status != 200:
        raise ValueError
    if remaining is not None:
        headers["Content-Length"] = str(remaining)
    return headers, remaining


def _audio_chunk(response, remaining):
    size = 64 * 1024
    return response.read(size if remaining is None else min(remaining, size))


def _serve(args, conn):
    if not 1 <= args.port <= 65535:
        raise ValueError("接力端口无效")
    try:
        with RelayServer(args.home, args.port) as server:
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    except OSError:
        raise ValueError("无法启动本地接力服务") from None
    return {"ok": True}


def _rotate_password(args, conn):
    password_file = args.home / "listener.password"
    try:
        if stat.S_ISDIR(password_file.lstat().st_mode):
            raise ValueError("听众口令路径不能是目录")
    except FileNotFoundError:
        pass

    temp = args.home / f".listener.password.{secrets.token_hex(16)}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write((secrets.token_urlsafe(32) + "\n").encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, password_file)
        try:
            password, version = _private_text(password_file, with_version=True)
            fingerprint = Sessions._fingerprint(Sessions.digest(password), version)
            relay_state.initialize(conn)
            relay_state.clear_sessions(conn, keep_fingerprint=fingerprint)
        except (OSError, ValueError, sqlite3.Error):
            pass
    finally:
        temp.unlink(missing_ok=True)
    return {"rotated": True}


def register(subparsers):
    group = subparsers.add_parser("relay", help="浏览器播放接力")
    commands = group.add_subparsers(required=True)
    serve = commands.add_parser("serve", help="运行本地接力服务")
    serve.add_argument("--port", type=int, default=4534, help="本地端口")
    serve.set_defaults(handler=_serve, renderer=lambda result: "接力服务已停止")
    rotate = commands.add_parser("rotate-password", help="重新生成听众口令并撤销旧会话")
    rotate.set_defaults(handler=_rotate_password, renderer=lambda result: "已重新生成听众口令，所有旧登录会话已失效")
