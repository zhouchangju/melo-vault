import json
from collections import defaultdict, deque

MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_TIME = 2**53 - 1


def _rows(container, key):
    rows = container.get(key, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid lyric rows")
    return rows


def _number(value):
    return type(value) is int and -_MAX_TIME <= value <= _MAX_TIME


def _time(value, offset):
    return min(_MAX_TIME, max(0, value - offset)) if _number(value) else None


def _end(value, start, offset):
    end = _time(value, offset)
    return end if start is not None and end is not None and end > start else None


def _cue_words(cue_line, offset):
    line_text = cue_line.get("value")
    encoded = line_text.encode("utf-8") if isinstance(line_text, str) else b""
    words = []
    for cue in _rows(cue_line, "cue"):
        start = _time(cue.get("start"), offset)
        if start is None:
            continue
        text = cue.get("value")
        left, right = cue.get("byteStart"), cue.get("byteEnd")
        if type(left) is int and type(right) is int and 0 <= left <= right < len(encoded):
            try:
                text = encoded[left:right + 1].decode("utf-8")
            except UnicodeDecodeError:
                pass
        if isinstance(text, str) and text:
            words.append({"start": start, "end": _end(cue.get("end"), start, offset), "text": text})
    return words


def _track_lines(track):
    offset = track.get("offset")
    if not _number(offset):
        offset = 0
    cues_by_index = defaultdict(list)
    for cue_line in _rows(track, "cueLine"):
        index = cue_line.get("index")
        if type(index) is int and index >= 0:
            cues_by_index[index].append(cue_line)

    lines = []
    for index, line in enumerate(_rows(track, "line")):
        text = line.get("value")
        if not isinstance(text, str):
            continue
        cue_lines = cues_by_index[index]
        cue_line = cue_lines[0] if cue_lines else {}
        start = _time(line.get("start"), offset)
        if start is None:
            start = _time(cue_line.get("start"), offset)
        end = _end(line.get("end"), start, offset)
        if end is None:
            end = _end(cue_line.get("end"), start, offset)
        normalized = {"start": start, "end": end, "text": text}
        if start is not None:
            words = [word for cues in cue_lines for word in _cue_words(cues, offset)]
            if words:
                normalized["words"] = sorted(words, key=lambda word: word["start"])
        lines.append(normalized)
    return lines


def _attach_translation(lines, translation):
    by_start = defaultdict(deque)
    for line in translation:
        if line["start"] is not None:
            by_start[line["start"]].append(line["text"])
    plain = [line for line in translation if line["start"] is None]
    main_plain = [line for line in lines if line["start"] is None]
    matches = [
        (line, by_start[line["start"]].popleft())
        for line in lines if by_start[line["start"]]
    ]
    if len(plain) == len(main_plain):
        matches.extend((line, translated["text"]) for line, translated in zip(main_plain, plain))
    for line, text in matches:
        if text:
            line["translation"] = line["translation"] + "\n" + text if "translation" in line else text


def encode(payload, recording):
    lyric_list = payload.get("lyricsList", {})
    if not isinstance(lyric_list, dict):
        raise TypeError("Invalid lyric list")
    tracks = _rows(lyric_list, "structuredLyrics")
    lines = []
    for track in tracks:
        if track.get("kind", "main") in ("", "main"):
            lines = _track_lines(track)
            if any(line["text"].strip() for line in lines):
                break
    else:
        lines = []

    for track in tracks:
        if lines and track.get("kind") == "translation":
            _attach_translation(lines, _track_lines(track))
    lines.sort(key=lambda line: (line["start"] is None, line["start"]))
    kind = "none"
    if lines:
        kind = "plain"
        if any("words" in line for line in lines):
            kind = "word"
        elif any(line["start"] is not None for line in lines):
            kind = "line"

    raw = json.dumps(
        {"recording": recording, "kind": kind, "lines": lines},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Lyrics response exceeds the size limit")
    return raw
