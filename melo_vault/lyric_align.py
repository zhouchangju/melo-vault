import difflib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

AUDIO_SUFFIXES = {".aac", ".aif", ".aiff", ".alac", ".ape", ".flac", ".m4a", ".mp3",
                  ".ogg", ".opus", ".wav", ".wma", ".wv"}
MODEL_CACHE = "models--mlx-community--whisper-large-v3-turbo/snapshots"
LRC_TIME = re.compile(r"\[(\d{1,4}):([0-5]?\d)(?:[.:](\d{1,3}))?\]")
LRC_META = re.compile(r"\[([A-Za-z][A-Za-z0-9_-]*):([^\]]*)\]")
LRC_CUE = re.compile(r"<\d{1,4}:[0-5]?\d(?:[.:]\d{1,3})?>")
HAN = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
LETTER = rf"(?:(?![{HAN}])[^\W_])"
WORD = re.compile(rf"[{HAN}]|{LETTER}+(?:['’]{LETTER}+)*")
UNSAFE_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
SAMPLE_RATE = 16_000


@dataclass(frozen=True)
class Lyric:
    text: str
    start: int | None


@dataclass(frozen=True)
class WordTime:
    key: str
    start: int
    end: int
    probability: float


@dataclass(frozen=True)
class AlignedLine:
    lyric: Lyric
    start: int
    end: int | None
    words: tuple[WordTime, ...] = ()


class AlignmentError(ValueError):
    """An error safe to display without printing lyric or model output."""


def _key(text):
    return unicodedata.normalize("NFKC", text).casefold().replace("’", "'")


def _read_lyrics(path):
    with path.open("r", encoding="utf-8-sig") as source:
        content = source.read(262_145)
    if len(content) > 262_144 or UNSAFE_XML.search(content):
        raise AlignmentError("歌词过长或包含无效字符。")

    timed, plain = [], []
    offset = 0
    enhanced = False
    for raw in content.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        meta = LRC_META.fullmatch(raw)
        if meta:
            if meta[1].lower() == "offset":
                if not re.fullmatch(r"[+-]?\d{1,9}", meta[2].strip()):
                    raise AlignmentError("LRC offset 格式无效。")
                offset = int(meta[2])
            continue
        stamps = []
        while match := LRC_TIME.match(raw):
            minute, second, fraction = match.groups()
            stamps.append((int(minute) * 60 + int(second)) * 1000
                          + int((fraction or "").ljust(3, "0")))
            raw = raw[match.end():].lstrip()
        enhanced |= bool(stamps and LRC_CUE.search(raw))
        if stamps:
            timed.extend((stamp, raw) for stamp in stamps)
        else:
            plain.append(raw)
    if enhanced:
        raise AlignmentError("原歌词已有逐词时间。")
    if not timed:
        return [Lyric(line, None) for line in plain]
    return [Lyric(line, max(0, stamp - offset)) for stamp, line in sorted(
        dict.fromkeys(timed), key=lambda item: item[0]
    )]


def _model_path(value):
    if value:
        candidates = [Path(value).expanduser()]
    else:
        cache = Path(os.environ.get("HF_HUB_CACHE") or
                     (Path(os.environ.get("HF_HOME", "~/.cache/huggingface")).expanduser() / "hub"))
        candidates = sorted((cache.expanduser() / MODEL_CACHE).glob("*"))
    for candidate in reversed(candidates):
        if (candidate / "config.json").is_file() and any(
            (candidate / name).is_file() for name in ("weights.safetensors", "weights.npz")
        ):
            return candidate.resolve()
    raise AlignmentError("缺少本地 MLX Whisper 模型。请用 --model 指定权重目录。")


class WhisperAligner:
    def __init__(self, model_path, language):
        try:
            import mlx.core as mx
            import mlx_whisper
            import numpy as np
            from mlx_whisper.audio import log_mel_spectrogram, pad_or_trim
            from mlx_whisper.timing import find_alignment
            from mlx_whisper.tokenizer import get_tokenizer
            from mlx_whisper.transcribe import ModelHolder
        except ImportError:
            raise AlignmentError("当前 Python 缺少 MLX Whisper。请用 --python 指定其解释器。") from None

        self.mx = mx
        self.np = np
        self.transcribe = mlx_whisper.transcribe
        self.find_alignment = find_alignment
        self.get_tokenizer = get_tokenizer
        self.model_path = str(model_path)
        self.language = language
        self.log_mel_spectrogram = log_mel_spectrogram
        self.pad_or_trim = pad_or_trim
        self.model = ModelHolder.get_model(self.model_path, mx.float16)

    def load(self, path):
        try:
            pcm = subprocess.check_output(
                ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                 "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE),
                 "-f", "s16le", "pipe:1"],
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise AlignmentError("找不到 ffmpeg。") from None
        except subprocess.CalledProcessError:
            raise AlignmentError("无法解码音频。") from None
        if not pcm:
            raise AlignmentError("音频为空。")
        self.audio = self.np.frombuffer(pcm, dtype="<i2").astype(self.np.float32) / 32768
        transcript = self.transcribe(
            self.audio, path_or_hf_repo=self.model_path, language=self.language,
            word_timestamps=True, temperature=0.0, verbose=None,
            condition_on_previous_text=False,
        )
        self.tokenizer = self.get_tokenizer(
            self.model.is_multilingual, num_languages=self.model.num_languages,
            language=transcript["language"], task="transcribe",
        )
        observed = []
        for segment in transcript["segments"]:
            for word in segment["words"]:
                start, end = round(word["start"] * 1000), round(word["end"] * 1000)
                for match in WORD.finditer(word["word"]):
                    observed.append(WordTime(_key(match[0]), start, end, word["probability"]))
        return observed, len(self.audio) * 1000 // SAMPLE_RATE

    def force(self, text, atoms, start, end):
        # Encode each lyric word or Han character independently so BPE cannot
        # merge two characters that need separate cues.
        groups, words, keep = [], [], []
        offset = 0
        for atom in atoms:
            gap = text[offset:atom.start()]
            if gap.strip():
                groups.append(self.tokenizer.encode(gap.rstrip()))
                words.append("")
            prefix = " " if atom.start() == 0 or gap[-1:].isspace() else ""
            keep.append(len(groups))
            groups.append(self.tokenizer.encode(prefix + atom[0]))
            words.append(atom[0])
            offset = atom.end()
        if tail := text[offset:].rstrip():
            groups.append(self.tokenizer.encode(tail))
            words.append("")
        tokens = [token for group in groups for token in group]
        if not groups or len(tokens) + 8 >= self.model.dims.n_text_ctx:
            return ()

        class LyricTokenizer:
            def __getattr__(self, name):
                return getattr(tokenizer, name)

            def split_to_word_tokens(self, tokens):
                return [*words, ""], [*groups, [tokens[-1]]]

        tokenizer = self.tokenizer
        samples_per_ms = SAMPLE_RATE // 1000
        audio = self.audio[start * samples_per_ms:end * samples_per_ms]
        mel = self.log_mel_spectrogram(audio, n_mels=self.model.dims.n_mels, padding=30 * SAMPLE_RATE)
        mel = self.pad_or_trim(mel, 3000, axis=-2).astype(self.mx.float16)
        alignment = self.find_alignment(
            self.model, LyricTokenizer(), tokens, mel, min(3000, len(audio) // 160),
        )
        if len(alignment) != len(groups):
            return ()
        return tuple(
            WordTime(_key(word.word), start + round(word.start * 1000),
                     start + round(word.end * 1000), float(word.probability))
            for word in (alignment[index] for index in keep)
        )


def _matches(lyrics, atoms, observed):
    keys = [item.key for item in observed]
    if lyrics[0].start is None:
        targets = [_key(atom[0]) for line in atoms for atom in line]
        matcher = difflib.SequenceMatcher(None, targets, keys, autojunk=False)
        mapping = {}
        for block in matcher.get_matching_blocks():
            mapping.update((block.a + pos, block.b + pos) for pos in range(block.size))
        offset = 0
        for line in atoms:
            yield [mapping.get(offset + pos) for pos in range(len(line))]
            offset += len(line)
        return

    cursor = 0
    for index, (lyric, line) in enumerate(zip(lyrics, atoms)):
        limit = lyrics[index + 1].start if index + 1 < len(lyrics) else lyric.start + 30_000
        targets = [_key(atom[0]) for atom in line]
        while cursor < len(keys) and observed[cursor].end <= lyric.start - 750:
            cursor += 1
        stop = cursor
        while stop < len(keys) and observed[stop].start < limit:
            stop += 1
        matches = [
            pos for pos in range(cursor, stop - len(targets) + 1)
            if targets and keys[pos:pos + len(targets)] == targets
            and observed[pos].start >= lyric.start - 750
            and observed[pos + len(targets) - 1].end <= limit
        ]
        if matches:
            first = min(matches, key=lambda pos: abs(observed[pos].start - lyric.start))
            cursor = first + len(targets)
            yield list(range(first, cursor))
        else:
            yield []


def _reliable(words, start, end, confidence):
    return (
        bool(words)
        and all(start <= word.start < word.end <= end
                and math.isfinite(word.probability) and word.probability >= 0.15
                for word in words)
        and all(left.end <= right.start for left, right in pairwise(words))
        and sum(word.probability for word in words) / len(words) >= confidence
    )


def _align(lyrics, observed, duration, force, confidence):
    atoms = [list(WORD.finditer(line.text)) for line in lyrics]
    output = []
    for index, positions in enumerate(_matches(lyrics, atoms, observed)):
        lyric, line_atoms = lyrics[index], atoms[index]
        if not lyric.text:
            continue
        start = lyric.start
        end = lyrics[index + 1].start if index + 1 < len(lyrics) else None
        if end is not None and (end <= start or end > duration):
            end = None
        evidence = [observed[pos] for pos in positions if pos is not None]
        words = ()
        if evidence:
            audio_start, audio_end = evidence[0].start, evidence[-1].end
            # Transcription can group Han characters into one timestamp. Those
            # shared timestamps can anchor a window but never become cues.
            observed_is_reliable = (
                0 <= audio_start < audio_end <= duration
                and all(word.probability >= 0.15 for word in evidence)
                and sum(word.probability for word in evidence) / len(evidence) >= confidence
                and all(right.start - left.end <= 4000
                        for left, right in pairwise(evidence))
            )
            lower = max(0, audio_start - 300)
            if output and output[-1].end is not None:
                lower = max(lower, output[-1].end)
            upper = min(duration, audio_end + 300, end if end is not None else duration)
            complete = len(evidence) == len(line_atoms) and all(
                left is not None and right == left + 1
                for left, right in pairwise(positions)
            )
            if (observed_is_reliable and complete and lower <= audio_start + 350
                    and 100 <= upper - lower <= 30_000):
                forced = force(lyric.text, line_atoms, lower, upper)
                if len(forced) == len(line_atoms) and _reliable(forced, lower, upper, confidence):
                    words = forced
                    if start is not None:
                        start = min(start, words[0].start)
                        end = words[-1].end
            if start is None and observed_is_reliable and len(evidence) * 2 >= len(line_atoms):
                start = words[0].start if words else audio_start
                end = words[-1].end if words else audio_end
        if (start is None or start >= duration
                or (output and start < (output[-1].end or output[-1].start))):
            return []
        if words and end is None:
            end = words[-1].end
        output.append(AlignedLine(lyric, start, end, words))
    return output


def _clock(ms):
    hours, remainder = divmod(ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, fraction = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{fraction:03d}"


def _ttml(lines):
    root = ET.Element("tt", {"xmlns": "http://www.w3.org/ns/ttml"})
    div = ET.SubElement(ET.SubElement(root, "body"), "div")
    for line in lines:
        attributes = {"begin": _clock(line.start)}
        if line.end is not None:
            attributes["end"] = _clock(line.end)
        paragraph = ET.SubElement(div, "p", attributes)
        paragraph.text = line.lyric.text
        if not line.words:
            continue
        atoms = list(WORD.finditer(line.lyric.text))
        paragraph.text = line.lyric.text[:atoms[0].start()]
        for index, (atom, word) in enumerate(zip(atoms, line.words)):
            span = ET.SubElement(paragraph, "span", begin=_clock(word.start), end=_clock(word.end))
            span.text = atom[0]
            next_start = atoms[index + 1].start() if index + 1 < len(atoms) else len(line.lyric.text)
            span.tail = line.lyric.text[atom.end():next_start]
    # Pretty-printing would add whitespace inside lines that begin or end with a cue.
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def _publish(target, content):
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".melo-lyrics-") as pending:
        pending.write(content)
        pending.flush()
        os.fsync(pending.fileno())
        os.link(pending.name, target)


def _separate(audio, repo, model, workdir):
    if not Path(repo).is_dir():
        raise AlignmentError("缺少本地 Demucs 权重目录。")
    command = [
        sys.executable, "-B", str(Path(__file__).resolve()), "--demucs", "--repo", str(repo), "-n", model,
        "--device", "cpu", "--two-stems", "vocals", "-o", str(workdir), str(audio),
    ]
    if subprocess.run(command, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        raise AlignmentError("Demucs 分离失败。请检查解释器和完整的本地模型权重。")
    stem = workdir / model / audio.stem / "vocals.wav"
    if not stem.is_file():
        raise AlignmentError("Demucs 未生成主唱音轨。")
    return stem


def _source(audio, lyrics):
    if lyrics:
        return Path(lyrics).expanduser().absolute()
    candidates = [audio.with_suffix(suffix) for suffix in (".lrc", ".txt")]
    return next((path for path in candidates if path.is_file()), None)


def _tracks(paths):
    result = {}
    for name in paths:
        path = Path(name).expanduser().absolute()
        for audio in sorted(path.rglob("*")) if path.is_dir() else [path]:
            if audio.is_file() and audio.suffix.lower() in AUDIO_SUFFIXES:
                result[Path(os.path.abspath(audio))] = None
            elif audio == path:
                raise AlignmentError("输入路径无效或音频格式不受支持。")
    if not result:
        raise AlignmentError("找不到受支持的音频。")
    return list(result)


def _run(options):
    tracks = _tracks(options["audio"])
    if len(tracks) != 1 and (options["lyrics"] or options["vocals"]):
        raise AlignmentError("--lyrics 和 --vocals 仅适用于单首音频。")
    targets = [track.with_suffix(".ttml") for track in tracks]
    unique = set()
    conflicts = set()
    for target in targets:
        if target in unique:
            conflicts.add(target)
        unique.add(target)

    model = None
    reports = []
    for audio, target in zip(tracks, targets):
        report = {"audio": str(audio), "output": str(target)}
        reports.append(report)
        try:
            if target in conflicts:
                report["status"] = "ambiguous_audio"
                continue
            if any(path.exists() or path.is_symlink()
                   for path in (target, audio.with_suffix(".elrc"))):
                report["status"] = "existing_lyrics"
                continue
            source = _source(audio, options["lyrics"])
            if source is None:
                report["status"] = "missing_lyrics"
                continue
            lyrics = _read_lyrics(source)
            lines = sum(bool(lyric.text) for lyric in lyrics)
            report.update(lines=lines, word_lines=0, coverage=0.0)
            if lines == 0 or lines > 500:
                raise AlignmentError("歌词应包含 1 到 500 行正文。")
            if model is None:
                model = WhisperAligner(_model_path(options["model"]), options["language"])
            stem = Path(options["vocals"]).expanduser().absolute() if options["vocals"] else audio
            if not stem.is_file():
                raise AlignmentError("找不到主唱音轨。")
            if options["separate"]:
                with tempfile.TemporaryDirectory(prefix="melo-vocals-") as temporary:
                    stem = _separate(audio, Path(options["separate"]).expanduser().resolve(),
                                     options["separation_model"], Path(temporary))
                    observed, duration = model.load(stem)
            else:
                observed, duration = model.load(stem)
            aligned = _align(lyrics, observed, duration, model.force, options["min_confidence"])
            word_lines = sum(bool(line.words) for line in aligned)
            coverage = word_lines / lines
            report.update(word_lines=word_lines, coverage=round(coverage, 3))
            if coverage < options["min_coverage"]:
                report["status"] = "low_confidence"
            elif options["apply"]:
                try:
                    _publish(target, _ttml(aligned))
                except FileExistsError:
                    report["status"] = "existing_lyrics"
                else:
                    report["status"] = "written"
            else:
                report["status"] = "ready"
        except AlignmentError as exc:
            report.update(status="error", reason=str(exc))
        except (OSError, UnicodeError):
            report.update(status="error", reason="无法读取或写入本地文件。")
        except (RuntimeError, ImportError, ValueError, TypeError, LookupError, ArithmeticError, subprocess.SubprocessError):
            report.update(status="error", reason="本地模型推理失败。")
    return {"apply": options["apply"], "tracks": reports}


def _handle(args, _conn):
    options = {name: getattr(args, name) for name in (
        "audio", "apply", "lyrics", "model", "language", "vocals", "separate",
        "separation_model", "min_confidence", "min_coverage",
    )}
    env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    try:
        process = subprocess.run(
            [os.path.expanduser(args.python), "-B", str(Path(__file__).resolve()), "--worker"],
            input=json.dumps(options), check=False, capture_output=True, encoding="utf-8", env=env,
        )
        if process.returncode == 0:
            payload = json.loads(process.stdout)
            if "error" in payload:
                raise AlignmentError(payload["error"])
            return payload
    except (OSError, UnicodeError, json.JSONDecodeError):
        pass
    raise AlignmentError("无法运行本地对齐进程。请检查 --python 和模型环境。")


def _render(result):
    labels = {
        "ready": "可写入", "written": "已写入", "existing_lyrics": "已有增强歌词",
        "missing_lyrics": "缺少原歌词", "ambiguous_audio": "多个音频共享歌词文件名",
        "low_confidence": "可信度不足", "error": "失败",
    }
    rows = []
    for track in result["tracks"]:
        line = f'{labels[track["status"]]}  {track["audio"]}'
        if "lines" in track:
            line += f'  逐词 {track["word_lines"]}/{track["lines"]}'
        if "reason" in track:
            line += f'  {track["reason"]}'
        rows.append(line)
    return "\n".join(rows)


def _fraction(value):
    import argparse

    try:
        number = float(value)
        if 0 < number <= 1:
            return number
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("取值范围为 (0, 1]。")


def _demucs_model(value):
    import argparse

    if re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return value
    raise argparse.ArgumentTypeError("Demucs 模型名只能包含字母、数字、下划线和连字符。")


def register(lyrics_subparsers):
    parser = lyrics_subparsers.add_parser("align", help="在本机为已有歌词生成逐词时间")
    parser.add_argument("audio", nargs="+", metavar="PATH", help="音频文件或目录，可传多个")
    parser.add_argument("--lyrics", metavar="PATH", help="单首歌词路径，默认同名 .lrc 或 .txt")
    parser.add_argument("--python", default=sys.executable, metavar="PATH", help="模型环境的 Python")
    parser.add_argument("--model", metavar="DIR", help="本地 MLX Whisper 权重目录")
    parser.add_argument("--language", metavar="CODE", help="语音语言，如 zh 或 en，默认自动识别")
    vocals = parser.add_mutually_exclusive_group()
    vocals.add_argument("--vocals", metavar="PATH", help="单首已分离且同时间轴的主唱音轨")
    vocals.add_argument("--separate", metavar="DIR", help="用此本地 Demucs 权重目录分离主唱")
    parser.add_argument("--separation-model", type=_demucs_model, default="htdemucs", metavar="NAME",
                        help="Demucs 模型名，默认 htdemucs")
    parser.add_argument("--min-confidence", type=_fraction, default=0.45, metavar="N",
                        help="逐词对齐的最低平均模型分数，默认 0.45")
    parser.add_argument("--min-coverage", type=_fraction, default=0.5, metavar="N",
                        help="整首可写入的最低逐词行比例，默认 0.5")
    parser.add_argument("--apply", action="store_true", help="写入通过检查的同名 .ttml")
    parser.set_defaults(handler=_handle, renderer=_render, requires_db=False)


if __name__ == "__main__" and sys.argv[1:2] == ["--demucs"]:
    from fractions import Fraction

    import numpy as np
    import torch
    from demucs.htdemucs import HTDemucs
    from demucs.separate import main

    del sys.argv[1]
    allowed = [HTDemucs, Fraction, np.dtype, np.core.multiarray.scalar,
               type(np.dtype(np.float32)), type(np.dtype(np.float64))]
    with torch.serialization.safe_globals(allowed):
        main()


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    # ML libraries may log to stdout. Keep the worker response machine-readable
    # and keep transcriptions and external tool output out of the console.
    from contextlib import redirect_stdout

    with open(os.devnull, "w") as sink, redirect_stdout(sink):
        try:
            response = _run(json.load(sys.stdin))
        except AlignmentError as exc:
            response = {"error": str(exc)}
    print(json.dumps(response, ensure_ascii=False, allow_nan=False))
