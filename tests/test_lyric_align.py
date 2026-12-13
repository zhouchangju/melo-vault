import argparse
import os
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from melo_vault import lyric_align

NS = {"t": "http://www.w3.org/ns/ttml"}


class FixtureModel:
    """Fixed observations from a synthetic recording with two known phrases."""

    def __init__(self, *_):
        pass

    def load(self, _):
        return [
            lyric_align.WordTime("清", 1120, 1340, 0.95),
            lyric_align.WordTime("晨", 1340, 1670, 0.95),
            lyric_align.WordTime("clear", 5130, 5590, 0.95),
            lyric_align.WordTime("sky", 5720, 5880, 0.95),
        ], 9000

    def force(self, text, _atoms, _start, _end):
        timings = {
            "清晨！": [("清", 1140, 1360), ("晨", 1360, 1680)],
            "Clear sky.": [("clear", 5100, 5490), ("sky", 5620, 5890)],
        }
        return tuple(lyric_align.WordTime(*row, 0.9) for row in timings.get(text, []))


class AlignTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="melo-test-alignment-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.audio = self.root / "sample.wav"
        self.audio.write_bytes(b"synthetic placeholder")
        self.lrc = self.audio.with_suffix(".lrc")
        self.ttml = self.audio.with_suffix(".ttml")
        self.model = self.root / "weights"
        self.model.mkdir()
        (self.model / "config.json").touch()
        (self.model / "weights.npz").touch()

    def align(self, *args, audio=None, backend=FixtureModel):
        parser = argparse.ArgumentParser()
        lyric_align.register(parser.add_subparsers(required=True))
        args = parser.parse_args(["align", str(audio or self.audio), "--model", str(self.model), *args])
        self.assertFalse(args.requires_db)
        with patch.object(lyric_align, "WhisperAligner", backend):
            return lyric_align._run(vars(args))["tracks"]

    def test_dry_run_then_apply_keeps_words_and_weak_line(self):
        original = "\ufeff[ar:Demo]\n[offset:+100]\n[00:01.10]清晨！\n[00:03.10]Soft & still\n[00:05.10]Clear sky.\n"
        self.lrc.write_text(original, encoding="utf-8")
        planned, = self.align()
        self.assertEqual((planned["status"], planned["word_lines"], planned["lines"]), ("ready", 2, 3))
        self.assertNotIn("Soft & still", str(planned))
        self.assertFalse(self.ttml.exists())
        written, = self.align("--apply")
        self.assertEqual(written["status"], "written")
        paragraphs = ET.parse(self.ttml).findall(".//t:p", NS)
        self.assertEqual(["".join(p.itertext()) for p in paragraphs], ["清晨！", "Soft & still", "Clear sky."])
        self.assertEqual(paragraphs[1].attrib, {"begin": "00:00:03.000", "end": "00:00:05.000"})
        self.assertEqual(len(paragraphs[1]), 0)
        chinese, english = list(paragraphs[0]), list(paragraphs[2])
        self.assertEqual([span.text for span in chinese], ["清", "晨"])
        self.assertEqual([span.attrib["begin"] for span in chinese], ["00:00:01.140", "00:00:01.360"])
        self.assertEqual([span.text for span in english], ["Clear", "sky"])
        self.assertEqual(english[1].attrib, {"begin": "00:00:05.620", "end": "00:00:05.890"})
        self.assertEqual(self.lrc.read_text(encoding="utf-8"), original)
        self.assertEqual(self.audio.read_bytes(), b"synthetic placeholder")
        saved = self.ttml.read_bytes()
        skipped, = self.align("--apply")
        self.assertEqual(skipped["status"], "existing_lyrics")
        self.assertEqual(self.ttml.read_bytes(), saved)

    def test_plain_lyrics_can_be_aligned_but_unplaced_lines_block_publish(self):
        plain = self.audio.with_suffix(".txt")
        plain.write_text("清晨！\nClear sky.\n", encoding="utf-8")
        self.assertEqual(self.align("--lyrics", str(plain))[0]["status"], "ready")
        plain.write_text("清晨！\nUnheard verse.\nClear sky.\n", encoding="utf-8")
        self.assertEqual(self.align("--apply")[0]["status"], "low_confidence")
        self.assertFalse(self.ttml.exists())

    def test_coverage_and_confidence_can_prevent_publish(self):
        self.lrc.write_text("[00:01]清晨！\n[00:03]missing line\n", encoding="utf-8")
        self.assertEqual(self.align("--apply", "--min-coverage", "0.6")[0]["status"], "low_confidence")

        class LowProbability(FixtureModel):
            def force(self, text, atoms, start, end):
                return tuple(
                    lyric_align.WordTime(word.key, word.start, word.end, 0.1)
                    for word in super().force(text, atoms, start, end)
                )

        self.assertEqual(self.align("--apply", backend=LowProbability)[0]["status"], "low_confidence")
        self.assertFalse(self.ttml.exists())

    def test_batch_preserves_existing_and_enhanced_sidecars(self):
        self.ttml.symlink_to(self.root / "missing")
        other = self.root / "another.flac"
        other.touch()
        existing = other.with_suffix(".elrc")
        existing.write_text("local timed lyrics", encoding="utf-8")
        third = self.root / "third.aiff"
        third.touch()
        fourth = self.root / "fourth.aiff"
        fourth.touch()
        fourth.with_suffix(".lrc").write_text("[00:01]<00:01.00>Clear sky.", encoding="utf-8")
        reports = {Path(row["audio"]).stem: row["status"] for row in self.align("--apply", audio=self.root)}
        self.assertEqual(reports, {"sample": "existing_lyrics", "another": "existing_lyrics",
                                   "third": "missing_lyrics", "fourth": "error"})
        self.assertTrue(self.ttml.is_symlink())
        self.assertEqual(existing.read_text(encoding="utf-8"), "local timed lyrics")

    def test_concurrent_creation_never_overwrites(self):
        self.lrc.write_text("[00:01]清晨！\n", encoding="utf-8")
        original = lyric_align._publish
        target = self.ttml

        def publish_late(path, payload):
            target.write_text("manual lyrics", encoding="utf-8")
            original(path, payload)

        with patch.object(lyric_align, "_publish", publish_late):
            self.assertEqual(self.align("--apply")[0]["status"], "existing_lyrics")
        self.assertEqual(target.read_text(encoding="utf-8"), "manual lyrics")
        self.assertEqual(list(self.root.glob(".melo-lyrics-*")), [])


@unittest.skipUnless(os.environ.get("MELO_TEST_ALIGN_PYTHON"),
                     "Set MELO_TEST_ALIGN_PYTHON to the macOS MLX Whisper Python")
class RealAlignmentTests(unittest.TestCase):
    def test_cached_model_aligns_chinese_characters_and_english_words(self):
        with tempfile.TemporaryDirectory(prefix="melo-real-alignment-") as temporary:
            root = Path(temporary)
            for stem, voice, text in (
                ("en", "Samantha", "Bright morning, gentle river. Green mountains, golden sunlight."),
                ("zh", "Tingting", "清晨的阳光，照在山坡上。"),
            ):
                subprocess.run(
                    ["say", "-v", voice, "-r", "137" if stem == "en" else "130",
                     "-o", str(root / f"{stem}.aiff"), text],
                    check=True, capture_output=True,
                )
            (root / "en.lrc").write_text(
                "[00:00.00]Bright morning, gentle river.\n"
                "[00:02.50]Green mountains, golden sunlight.\n", encoding="utf-8",
            )
            (root / "zh.txt").write_text("清晨的阳光，照在山坡上。\n", encoding="utf-8")
            parser = argparse.ArgumentParser()
            lyric_align.register(parser.add_subparsers(required=True))
            args = parser.parse_args([
                "align", str(root), "--python", os.environ["MELO_TEST_ALIGN_PYTHON"], "--apply",
            ])
            result = args.handler(args, None)
            self.assertEqual([track["status"] for track in result["tracks"]], ["written", "written"])
            for stem, expected in (("en", 4), ("zh", 10)):
                spans = ET.parse(root / f"{stem}.ttml").findall(".//t:span", NS)
                self.assertGreaterEqual(len(spans), expected)
                self.assertTrue(all(span.attrib["end"] > span.attrib["begin"] for span in spans))
                self.assertTrue(all(len(span.text) == 1 for span in spans) if stem == "zh"
                                else all(len(span.text) > 1 for span in spans))


if __name__ == "__main__":
    unittest.main()
