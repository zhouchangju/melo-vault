import os
import tempfile
import time
import unittest
from pathlib import Path
from xml.etree import ElementTree

from melo_vault.lyric_ttml import normalize_amll
from tests.test_real_server import disposable_server

_NS = {
    "tt": "http://www.w3.org/ns/ttml",
    "x": "http://www.w3.org/ns/ttml#metadata",
    "a": "http://music.apple.com/lyric-ttml-internal",
}
_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_INLINE = """<tt xmlns="http://www.w3.org/ns/ttml"
 xmlns:x="http://www.w3.org/ns/ttml#metadata" xml:lang="zh">
 <body dur="00:12.000"><div><p begin="00:01.000" end="00:04.000">
  <span begin="00:01.000" end="00:02.000">云</span><span begin="00:02.000" end="00:04.000">开</span><span x:role="x-translation" xml:lang="en">Clouds part</span><span x:role="x-roman">Yun kai</span>
 </p></div></body>
</tt>""".encode()
_RELATIVE = b"""<tt><body begin="1s"><div begin="1s"><p begin="1s" dur="4s">
 <span begin="0s" dur="1s">One</span><span role="x-translation" lang="es">
 <span begin="1s" dur="1s">Uno</span></span>
</p></div></body></tt>"""


class NormalizeAMLLTest(unittest.TestCase):
    def test_moves_annotations_out_of_the_original_line(self):
        normalized = normalize_amll(_INLINE)
        root = ElementTree.fromstring(normalized)
        paragraph = root.find(".//tt:p", _NS)
        key = paragraph.attrib["key"]
        self.assertEqual("".join(paragraph.itertext()).strip(), "云开")
        self.assertEqual(
            [(span.text, span.get("begin"), span.get("end")) for span in paragraph],
            [("云", "00:01.000", "00:02.000"), ("开", "00:02.000", "00:04.000")],
        )
        metadata = root.find("./tt:head/tt:metadata", _NS)
        self.assertEqual(
            [(track.get(_LANG), track[0].get("for"), "".join(track[0].itertext()))
             for track in metadata],
            [("en", key, "Clouds part"), ("xxx", key, "Yun kai")],
        )
        self.assertEqual(normalize_amll(normalized), normalized)

    def test_prefixed_ttml_keeps_existing_track_and_adds_missing_lines(self):
        raw = b"""<t:tt xmlns:t="http://www.w3.org/ns/ttml"
 xmlns:a="http://music.apple.com/lyric-ttml-internal" xml:lang="zh">
 <t:head><t:metadata><a:translation xml:lang="EN">
  <a:text for="A">Existing &amp; kept</a:text>
 </a:translation></t:metadata></t:head>
 <t:body><t:div xmlns:r="http://www.w3.org/ns/ttml#metadata">
  <t:p a:key="A">One<t:span r:role="x-translation" xml:lang="en">Duplicate</t:span> tail</t:p>
  <t:p a:key="B">Two<t:span r:role="x-translation" xml:lang="en"><t:span>New</t:span></t:span></t:p>
  <t:p a:key="B">Three<t:span r:role="x-transliteration" xml:lang="zh-Latn">San</t:span></t:p>
 </t:div></t:body></t:tt>"""
        root = ElementTree.fromstring(normalize_amll(raw))
        paragraphs = root.findall(".//tt:p", _NS)
        self.assertEqual(["".join(p.itertext()) for p in paragraphs], ["One tail", "Two", "Three"])
        key = "{" + _NS["a"] + "}key"
        keys = [p.get(key) for p in paragraphs]
        self.assertEqual(keys[:2], ["A", "B"])
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(root.find(".//a:translation/a:text", _NS).text, "Existing & kept")
        translation = root.find(".//tt:translation/tt:text", _NS)
        self.assertEqual((translation.get("for"), "".join(translation.itertext())), ("B", "New"))
        pronunciation = root.find(".//tt:transliteration/tt:text", _NS)
        self.assertEqual((pronunciation.get("for"), "".join(pronunciation.itertext())), (keys[2], "San"))

    def test_untouched_documents_keep_the_original_bytes(self):
        raw = b"""<?xml version="1.0"?>
<tt><head><metadata><translation lang="en"><text for="S">Existing</text></translation>
</metadata></head><body><p key="S">One<span role="x-bg"> Background</span></p></body></tt>"""
        self.assertEqual(normalize_amll(raw), raw)

    def test_untrusted_xml_does_not_reach_the_importer(self):
        for raw in (
            b'<tt><body>',
            b'<html/>',
            b'<!DOCTYPE tt><tt/>',
            b'<!DOCTYPE tt SYSTEM "file:///not-read"><tt/>',
            '<!DOCTYPE tt [<!ENTITY e SYSTEM "file:///not-read">]><tt>&e;</tt>'.encode("utf-16"),
            b'<tt>' + b'<span>' * 129 + b'</span>' * 129 + b'</tt>',
        ):
            with self.subTest(raw=raw[:60]), self.assertRaises(ValueError):
                normalize_amll(raw)


@unittest.skipUnless(os.environ.get("MELO_TEST_NAVIDROME"), "Set MELO_TEST_NAVIDROME to test the real parser")
class NavidromeAMLLTest(unittest.TestCase):
    def test_enhanced_lyrics_keep_both_tracks_and_word_cues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with disposable_server(os.environ["MELO_TEST_NAVIDROME"], root) as (query, ids):
                (root / "music" / "1.ttml").write_bytes(_INLINE)
                (root / "music" / "2.ttml").write_bytes(normalize_amll(_INLINE))
                (root / "music" / "3.ttml").write_bytes(normalize_amll(_RELATIVE))
                query("startScan", fullScan="true")

                def lyrics(song):
                    response = query("getLyricsBySongId", id=ids[song], enhanced="true")
                    return response.get("lyricsList", {}).get("structuredLyrics", [])

                until = time.monotonic() + 15
                while time.monotonic() < until:
                    original, actual, relative_tracks = (lyrics(f"Record {i}") for i in (1, 2, 3))
                    if original and actual and relative_tracks:
                        break
                    time.sleep(0.2)
                else:
                    self.fail("The disposable scan did not index all three sidecars")
                self.assertEqual(len(original), 1)
                self.assertEqual(original[0]["line"][0]["value"], "云开Clouds partYun kai")
                by_kind = {track["kind"]: track for track in actual}
                main = by_kind["main"]["cueLine"][0]
                self.assertEqual(main["value"], "云开")
                self.assertEqual(
                    [(cue["value"], cue["start"], cue["end"]) for cue in main["cue"]],
                    [("云", 1000, 2000), ("开", 2000, 4000)],
                )
                translation = by_kind["translation"]
                self.assertEqual(translation["lang"], "en")
                self.assertEqual(translation["line"][0]["value"], "Clouds part")
                self.assertEqual(translation["line"][0]["start"], 1000)
                self.assertEqual(by_kind["pronunciation"]["line"][0]["value"], "Yun kai")
                relative = next(track for track in relative_tracks if track["kind"] == "translation")
                self.assertEqual(relative["lang"], "es")
                cue = relative["cueLine"][0]["cue"][0]
                self.assertEqual((cue["value"], cue["start"], cue["end"]), ("Uno", 4000, 5000))
