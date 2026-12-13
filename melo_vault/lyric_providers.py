from __future__ import annotations

import http.client
import json
import logging
import math
import os
import re
import stat
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .catalog import _normalized
from .lyric_ttml import normalize_amll

LOG = logging.getLogger(__name__)
AMLL = "https://raw.githubusercontent.com/amll-dev/amll-ttml-db/refs/heads/main/"
AMLL_INDEX = AMLL + "metadata/raw-lyrics-index.jsonl"
LRCLIB = "https://lrclib.net/api/search"
MAX_LYRIC = 1024 * 1024
MAX_INDEX = 16 * 1024 * 1024
_DURATION_TOLERANCE = 2
_RAW_FILE = re.compile(r"[0-9]{13}-[0-9]{1,20}-[a-zA-Z0-9]{4,32}\.ttml\Z")
_PLATFORM_IDS = ("qqMusicId", "ncmMusicId", "appleMusicId", "spotifyId", "isrc")
_VERSION = re.compile(
    r"\blive\b|\bconcert\b|\bcover\b|\bacoustic\b|\bremix\b|\bmix\b|"
    r"\bremaster(?:ed)?\b|\bdemo\b|\binstrumental\b|\bkaraoke\b|"
    r"\bradio edit\b|\bre[- ]?record(?:ed|ing)?\b|\bsped up\b|\bslowed\b|"
    r"\bversion\b|\bver\.?\b|现场|現場|演唱会|演唱會|翻唱|重制|重製|混音|伴奏|"
    r"纯音乐|純音樂|不插电|不插電|加速|慢速|版\b",
)
_TIMECODE = re.compile(r"(?:[0-9]{1,3}:){0,2}[0-9]{1,6}(?:\.[0-9]{1,3})?")
_LRC_MARKER = re.compile(r"\[((?:[0-9]{1,2}:){1,2}[0-9]{1,2}(?:\.[0-9]{1,3})?)\]")
_LRC_OFFSET = re.compile(r"\[offset:\s*([+-]?[0-9]{1,8})\s*\]", re.IGNORECASE)
_TT = "{http://www.w3.org/ns/ttml}"
_XML_DECLARATION = re.compile(r"""^<\?xml\s+version=(['"])1\.[01]\1(?:\s+encoding=(['"])(?i:utf-8)\2)?(?:\s+standalone=(['"])(?:yes|no)\3)?\s*\?>""")


@dataclass(frozen=True)
class Recording:
    title: str
    artists: tuple[str, ...]
    album: str
    duration: float
    qq_mid: str | None


@dataclass(frozen=True)
class Lyric:
    source: str
    reference: str
    match: str
    kind: str
    suffix: str
    content: bytes


@dataclass(frozen=True)
class AMLLRecord:
    filename: str
    albums: frozenset[str]
    ids: frozenset[tuple[str, str]]


class ProviderError(Exception):
    def __init__(self, reason, retry_after=0):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _retry_after(header):
    if header:
        try:
            return int(header)
        except ValueError:
            try:
                date = parsedate_to_datetime(header)
                if date.tzinfo:
                    return math.ceil((date - datetime.now(UTC)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return 5


class PublicHTTP:

    def __init__(self, *, opener=None, sleep=time.sleep, monotonic=time.monotonic):
        self.opener = opener or build_opener(_NoRedirect())
        self.sleep = sleep
        self.monotonic = monotonic
        self.next_request = {}

    def get(self, url, cap):
        if url == AMLL_INDEX or (
            url.startswith(AMLL + "raw-lyrics/")
            and _RAW_FILE.fullmatch(url.removeprefix(AMLL + "raw-lyrics/"))
        ):
            source, interval = "amll", 0.25
        elif url.startswith(LRCLIB + "?") and len(url) <= 8192:
            source, interval = "lrclib", 2
        else:
            raise ProviderError("invalid_endpoint")

        for attempt in range(2):
            delay = self.next_request.get(source, 0) - self.monotonic()
            if delay > 0:
                self.sleep(delay)
            self.next_request[source] = self.monotonic() + interval
            started = self.monotonic()
            request = Request(url, headers={
                "User-Agent": "MeloVault/0.5 (personal music library; lyrics lookup)",
                "Accept-Encoding": "identity",
            })
            try:
                with self.opener.open(request, timeout=8) as response:
                    chunks = []
                    size = 0
                    while chunk := response.read1(64 * 1024):
                        size += len(chunk)
                        if size > cap:
                            raise ProviderError("response_too_large")
                        if self.monotonic() - started > 25:
                            raise ProviderError("timeout")
                        chunks.append(chunk)
                    return b"".join(chunks)
            except HTTPError as exc:
                with exc:
                    code = exc.code
                    retry_after = max(1, _retry_after(exc.headers.get("Retry-After"))) if code == 429 else 0
                if code == 404:
                    return None
                if code == 429:
                    if attempt == 0 and retry_after <= 15:
                        LOG.warning("lyrics source=%s rate limited retry_in=%ss", source, retry_after)
                        self.next_request[source] = self.monotonic() + max(interval, retry_after)
                        continue
                    raise ProviderError("rate_limited", min(max(60, retry_after), 86400)) from None
                raise ProviderError("http_" + str(code)) from None
            except (TimeoutError, URLError, http.client.HTTPException, OSError):
                raise ProviderError("network_error") from None


def _decode_json(data):
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProviderError("invalid_json") from None


def _metadata(value):
    if not isinstance(value, str) or len(value) > 256:
        return ""
    if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        return ""
    return _normalized(value)


def _artists(values):
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 12:
        return ()
    result = tuple(sorted(_metadata(value) for value in values))
    return result if all(result) else ()


def _lrclib_artists(value, local):
    candidate = _metadata(value)
    if not candidate:
        return ()
    for separator in (", ", " / ", "、", " & ", " feat. ", " featuring ", "; "):
        if candidate == separator.join(local):
            return local
    if len(local) > 1:
        return _artists(re.split(r",\s+|\s+[/&;]\s+|、|\s+feat\.\s+|\s+featuring\s+", candidate))
    return (candidate,)


def _times(value):
    if not isinstance(value, str) or not _TIMECODE.fullmatch(value):
        raise ValueError("invalid_clock")
    parts = [float(part) for part in value.split(":")]
    if len(parts) > 1 and (parts[-1] >= 60 or len(parts) == 3 and parts[-2] >= 60):
        raise ValueError("invalid_clock")
    return sum(part * (60 ** index) for index, part in enumerate(reversed(parts)))


def _version_album(local, other):
    return local == other or not (_VERSION.search(local) or _VERSION.search(other))


def _valid_ttml(payload, duration, *, exact_id):
    if not 0 < len(payload) <= MAX_LYRIC:
        raise ValueError("ttml_size")
    text = payload.decode("utf-8-sig")
    document = _XML_DECLARATION.sub("", text, count=1)
    if "<?" in document or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", document, re.IGNORECASE):
        raise ValueError("ttml_active_markup")
    root = ET.fromstring(document)
    body = root.find(_TT + "body")
    if root.tag != _TT + "tt" or body is None:
        raise ValueError("ttml_structure")
    body_duration = body.get("dur")
    if body_duration is None:
        if not exact_id:
            raise ValueError("ttml_duration_unverified")
        timeline_limit = duration + _DURATION_TOLERANCE
    else:
        declared_duration = _times(body_duration)
        if declared_duration > duration + _DURATION_TOLERANCE:
            raise ValueError("ttml_duration")
        timeline_limit = min(declared_duration, duration + _DURATION_TOLERANCE)
    latest = 0.0
    words = False
    has_line = False
    for tag in root.iter():
        if any(
            name.rsplit("}", 1)[-1].lower() in ("src", "href", "base", "backgroundimage")
            for name in tag.attrib
        ):
            raise ValueError("ttml_external_reference")
    for tag in body.iter():
        begin = _times(tag.get("begin")) if "begin" in tag.attrib else None
        end = _times(tag.get("end")) if "end" in tag.attrib else None
        if begin is not None and end is not None and begin > end:
            raise ValueError("ttml_order")
        latest = max(latest, begin or 0, end or 0)
        if tag.tag in (_TT + "p", "p") and begin is not None and any(
            part.strip() for part in tag.itertext()
        ):
            has_line = True
        if tag.tag in (_TT + "span", "span") and begin is not None and tag.text and tag.text.strip():
            words = True
    if body_duration and duration - declared_duration > _DURATION_TOLERANCE:
        ends_with_last_cue = words and abs(latest - declared_duration) < 0.1
        outro_limit = 25 if exact_id else min(20, duration * 0.10)
        if not ends_with_last_cue or duration - declared_duration > outro_limit:
            raise ValueError("ttml_duration")
    if not has_line or latest > timeline_limit:
        raise ValueError("ttml_timeline")
    return ("word" if words else "line"), text.encode("utf-8")


def _lyric_text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_LYRIC:
        return None
    if any(ord(char) < 32 and char not in "\r\n\t" for char in value):
        return None
    try:
        data = (value.strip("\r\n") + "\n").encode("utf-8")
    except UnicodeEncodeError:
        return None
    return data if len(data) <= MAX_LYRIC else None


def _valid_lrc(data, duration):
    found = False
    for line in data.decode("utf-8").splitlines():
        line = line.lstrip()
        if line.lower().startswith("[offset:"):
            offset = _LRC_OFFSET.fullmatch(line.rstrip())
            if not offset or abs(int(offset[1])) > 2000:
                return False
        markers = []
        while match := _LRC_MARKER.match(line):
            markers.append(match[1])
            line = line[match.end():].lstrip()
        try:
            if any(_times(marker) > duration + _DURATION_TOLERANCE for marker in markers):
                return False
        except ValueError:
            return False
        if markers and line:
            found = True
    return found


class PublicSources:
    def __init__(self, http=None, *, amll_index: Path | None = None):
        self.http = http if http is not None else PublicHTTP()
        self.index_path = amll_index
        self.index = None

    def _amll_index(self):
        if self.index is None:
            if self.index_path is None:
                data = self.http.get(AMLL_INDEX, MAX_INDEX)
            else:
                try:
                    fd = os.open(self.index_path, os.O_RDONLY | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as handle:
                        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                            raise ProviderError("index_unreadable")
                        data = handle.read(MAX_INDEX + 1)
                except OSError:
                    raise ProviderError("index_unreadable") from None
            if not data or len(data) > MAX_INDEX:
                raise ProviderError("invalid_index")
            index = defaultdict(list)
            for line in data.splitlines():
                if not line.strip():
                    continue
                entry = _decode_json(line)
                if not isinstance(entry, dict):
                    continue
                name, metadata = entry.get("rawLyricFile"), entry.get("metadata")
                if not isinstance(name, str) or not _RAW_FILE.fullmatch(name) or not isinstance(metadata, list):
                    continue
                fields = {
                    field[0]: field[1] for field in metadata
                    if isinstance(field, list) and len(field) == 2
                    and isinstance(field[0], str) and isinstance(field[1], list)
                }
                names = [_metadata(value) for value in fields.get("musicName", ())]
                artists = _artists(fields.get("artists", []))
                albums = frozenset(filter(None, map(_metadata, fields.get("album", ()))))
                ids = frozenset(
                    (field, value) for field in _PLATFORM_IDS for value in fields.get(field, ())
                    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9]{1,64}", value)
                )
                if artists:
                    for title in dict.fromkeys(filter(None, names)):
                        index[title, artists].append(AMLLRecord(name, albums, ids))
            if not index:
                raise ProviderError("invalid_index")
            self.index = index
        return self.index

    def amll(self, recording):
        title, artists, album = _metadata(recording.title), _artists(recording.artists), _metadata(recording.album)
        if not title or not artists:
            return None
        matches = self._amll_index().get((title, artists), ())
        qq = ("qqMusicId", recording.qq_mid)
        exact = [
            row for row in matches if recording.qq_mid and qq in row.ids
            and (not row.albums or any(_version_album(album, value) for value in row.albums))
        ]
        if exact:
            selected, evidence = max(exact, key=lambda row: row.filename), "qq_mid"
        else:
            acceptable = [
                row for row in matches if album and album in row.albums
                and (not recording.qq_mid or not any(key == "qqMusicId" for key, _ in row.ids))
            ]
            if not acceptable:
                return None
            if len({row.filename for row in acceptable}) > 1 and not set.intersection(
                *(set(row.ids) for row in acceptable)
            ):
                raise ProviderError("ambiguous")
            selected, evidence = max(acceptable, key=lambda row: row.filename), "title_artists_album"
        payload = self.http.get(AMLL + "raw-lyrics/" + selected.filename, MAX_LYRIC)
        if payload is None:
            raise ProviderError("lyric_unavailable")
        try:
            kind, content = _valid_ttml(normalize_amll(payload), recording.duration, exact_id=bool(exact))
        except (ValueError, ET.ParseError, RecursionError):
            raise ProviderError("invalid_ttml") from None
        return Lyric("amll", selected.filename, evidence, kind, ".ttml", content)

    def lrclib(self, recording):
        title, artists, album = _metadata(recording.title), _artists(recording.artists), _metadata(recording.album)
        if not title or not artists:
            return None
        artists_query = ", ".join(recording.artists)
        if len(artists_query) > 256:
            return None
        params = urlencode({"track_name": recording.title, "artist_name": artists_query})
        payload = self.http.get(f"{LRCLIB}?{params}", 8 * MAX_LYRIC)
        if payload is None:
            return None
        rows = _decode_json(payload)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ProviderError("invalid_response")
        candidates = {}
        for row in rows:
            if not isinstance(row, dict) or _metadata(row.get("trackName")) != title:
                continue
            if _lrclib_artists(row.get("artistName"), artists) != artists:
                continue
            other_album = _metadata(row.get("albumName"))
            if (album and other_album and album != other_album) or not _version_album(album, other_album):
                continue
            seconds, reference = row.get("duration"), row.get("id")
            if (type(seconds) not in (int, float) or not 0 < seconds <= 86400
                    or abs(seconds - recording.duration) > _DURATION_TOLERANCE
                    or type(reference) is not int or not 0 < reference < 2**63):
                continue
            if reference in candidates and candidates[reference] != row:
                raise ProviderError("ambiguous")
            candidates[reference] = row
        if not candidates:
            return None
        if len(candidates) > 1:
            raise ProviderError("ambiguous")
        reference, row = next(iter(candidates.items()))
        if row.get("instrumental") is True:
            return None
        synced = _lyric_text(row.get("syncedLyrics"))
        if synced and _valid_lrc(synced, recording.duration):
            kind, data = "line", synced
        elif plain := _lyric_text(row.get("plainLyrics")):
            if any(_LRC_MARKER.match(line.lstrip()) for line in plain.decode("utf-8").splitlines()):
                raise ProviderError("invalid_lrc")
            kind, data = "plain", plain
        else:
            raise ProviderError("invalid_lrc")
        return Lyric("lrclib", str(reference), "title_artists_duration", kind, ".lrc", data)
