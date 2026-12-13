import os
import shutil
import subprocess
import unittest
from pathlib import Path


def mp3(seconds, rate, channels):
    return subprocess.check_output([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
        "-i", f"sine=frequency=440:sample_rate={rate}:duration={seconds}",
        *(["-af", "pan=stereo|c0=c0|c1=0*c0"] if channels == 2 else []),
        "-ac", str(channels), "-c:a", "libmp3lame", "-b:a", "320k",
        "-metadata", "title=Synthetic tone", "-f", "mp3", "pipe:1",
    ])


@unittest.skipUnless(os.environ.get("MELO_TEST_BROWSER") == "1" and shutil.which("ffmpeg"),
                     "Requires Playwright WebKit and ffmpeg")
class IPhonePCMTest(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright

        self.pw = self.enterContext(sync_playwright())
        self.browser = self.pw.webkit.launch()
        self.addCleanup(self.browser.close)

    def page(self, data, device="iPhone 13"):
        page = self.browser.new_page(**self.pw.devices[device])
        self.addCleanup(page.close)
        page.route("https://melo.test/**", lambda route: route.fulfill(
            body=data, content_type="audio/mpeg") if route.request.url.endswith("/tone.mp3")
            else route.fulfill(body="<audio muted></audio><button>Play</button>", content_type="text/html"))
        page.goto("https://melo.test/")
        page.add_script_tag(path=Path(__file__).parents[1] / "melo_vault/web/offline.js")
        page.evaluate("""async () => {
          window.bytes = new Uint8Array(await (await fetch('/tone.mp3')).arrayBuffer());
          window.audio = document.querySelector('audio');
          document.querySelector('button').onclick = () => audio.play();
        }""")
        return page

    def test_last_frame_can_be_short_when_decoded_duration_is_complete(self):
        page = self.page(mp3(5, 44100, 2)[:-30])
        result = page.evaluate("""async () => {
          const wav = await iphonePlaybackBlob(bytes, 'audio/mpeg', 5);
          audio.src = URL.createObjectURL(wav);
          return wav.type;
        }""")
        self.assertEqual(result, "audio/wav")
        page.click("button")
        page.wait_for_function("audio.currentTime > 0.1")
        self.assertAlmostEqual(page.evaluate("audio.duration"), 5, delta=0.12)

    def test_full_length_stereo_plays_and_seeks(self):
        page = self.page(mp3(266, 44100, 2))
        header = page.evaluate("""async () => {
          const wav = await iphonePlaybackBlob(bytes, 'audio/mpeg', 266, new AbortController().signal);
          const view = new DataView(await wav.slice(0, 80).arrayBuffer());
          const start = new TextDecoder('latin1').decode(view).indexOf('data') + 8 + 44100 * 260 * 8;
          const samples = new Float32Array(await wav.slice(start, start + 8192).arrayBuffer());
          const peak = channel => Math.max(...samples.filter((_, i) => i % 2 === channel));
          audio.src = URL.createObjectURL(wav);
          return [wav.type, view.getUint16(22, true), view.getUint32(24, true), view.getUint16(34, true),
                  peak(0), peak(1)];
        }""")
        self.assertEqual(header[:4], ["audio/wav", 2, 44100, 32])
        self.assertGreater(header[4], 0.05)
        self.assertLess(header[5], 0.01)
        page.click("button")
        page.wait_for_function("!audio.paused && audio.currentTime > 0.15", timeout=8000)
        self.assertAlmostEqual(page.evaluate("audio.duration"), 266, delta=0.15)
        page.evaluate("audio.currentTime = 260")
        page.wait_for_function("!audio.seeking && !audio.paused && audio.currentTime > 260.2", timeout=8000)
        page.evaluate("audio.pause(); URL.revokeObjectURL(audio.src)")

    def test_webview_and_ipad_preserve_mono_at_48khz(self):
        page = self.page(mp3(3, 48000, 1))
        for agent in ["Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile",
                      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15) AppleWebKit/605.1.15"]:
            with self.subTest(agent=agent):
                header = page.evaluate("""async agent => {
                  Object.defineProperty(navigator, 'userAgent', {value: agent, configurable: true});
                  Object.defineProperty(navigator, 'maxTouchPoints', {value: 5, configurable: true});
                  const wav = await iphonePlaybackBlob(bytes, 'audio/mp3', 3, new AbortController().signal);
                  const view = new DataView(await wav.slice(0, 44).arrayBuffer());
                  return [wav.type, view.getUint16(22, true), view.getUint32(24, true)];
                }""", agent)
                self.assertEqual(header, ["audio/wav", 1, 48000])

    def test_other_platforms_keep_original(self):
        data = mp3(3, 44100, 2)
        for device in ["Pixel 7", "Desktop Safari"]:
            with self.subTest(device=device):
                page = self.page(data, device)
                self.assertTrue(page.evaluate("""async () => {
                  const blob = await iphonePlaybackBlob(bytes, 'audio/mpeg', 3, new AbortController().signal);
                  const result = new Uint8Array(await blob.arrayBuffer());
                  return blob.type === 'audio/mpeg' && result.length === bytes.length &&
                    result.every((v, i) => v === bytes[i]);
                }"""))

    def test_limits_invalid_frames_and_decoder_failures_preserve_original(self):
        page = self.page(mp3(3, 44100, 2))
        results = page.evaluate("""async () => {
          const original = async (input, type = 'audio/mpeg', seconds = 3) => {
            const blob = await iphonePlaybackBlob(input, type, seconds, new AbortController().signal);
            const result = new Uint8Array(await blob.arrayBuffer());
            return blob.type === type && result.length === input.length && result.every((v, i) => v === input[i]);
          };
          let attempts = 0;
          window.OfflineAudioContext = class {
            decodeAudioData() {
              attempts++;
              return Promise.reject(new DOMException('failed', 'EncodingError'));
            }
          };
          const invalid = bytes.slice();
          invalid[6] = 0xff;
          const oversized = new Uint8Array(16 * 1024 ** 2 + 1);
          oversized.set(bytes);
          // 418 seconds of 32 kbps MPEG-1 Layer III exceeds the PCM budget despite tiny input.
          const long = new Uint8Array(16000 * 104);
          for (let i = 0; i < long.length; i += 104) long.set([0xff, 0xfb, 0x10, 0], i);
          const results = [await original(invalid), await original(bytes, 'audio/aac'),
            await original(bytes, 'audio/mpeg', 30), await original(bytes, 'audio/mpeg', 7200),
            await original(oversized), await original(long, 'audio/mpeg', 418), attempts];
          results.push(await original(bytes), attempts);
          window.OfflineAudioContext = class {
            decodeAudioData() { return Promise.resolve(new AudioBuffer({length: 100, sampleRate: 44100})); }
          };
          results.push(await original(bytes));
          return results;
        }""")
        self.assertEqual(results, [True] * 6 + [0, True, 1, True])

    def test_cancelled_native_decoder_finishes_before_another_starts(self):
        page = self.page(mp3(3, 44100, 2))
        counts = page.evaluate("""async () => {
          const work = [];
          window.OfflineAudioContext = class {
            decodeAudioData() { return new Promise(resolve => work.push(resolve)); }
          };
          const begin = signal => iphonePlaybackBlob(bytes, 'audio/mpeg', 3, signal);
          const controller = new AbortController();
          const first = begin(controller.signal).catch(e => e.name);
          await new Promise(resolve => setTimeout(resolve, 0));
          controller.abort();
          const aborted = await first;
          const next = begin();
          await new Promise(resolve => setTimeout(resolve, 0));
          const before = work.length;
          work[0](null);
          await new Promise(resolve => setTimeout(resolve, 0));
          work[1](null);
          await next;
          return [aborted, before, work.length];
        }""")
        self.assertEqual(counts, ["AbortError", 1, 2])

    def test_cancellation_is_not_a_fallback(self):
        page = self.page(mp3(3, 44100, 2))
        results = page.evaluate("""async () => {
          const cancel = async before => {
            const controller = new AbortController();
            if (before) controller.abort();
            const pending = iphonePlaybackBlob(bytes, 'audio/mpeg', 3, controller.signal);
            controller.abort();
            return pending.then(() => 'resolved', error => error.name);
          };
          window.OfflineAudioContext = class {
            decodeAudioData() { return new Promise(() => {}); }
          };
          return [await cancel(true), await Promise.race([
            cancel(false), new Promise(resolve => setTimeout(() => resolve('timeout'), 1000))
          ])];
        }""")
        self.assertEqual(results, ["AbortError", "AbortError"])
