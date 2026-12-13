# Lyrics API

`GET /api/lyrics?key=<catalog-key>&nav_id=<playback-id>` requires a relay session cookie. Use the key and Navidrome ID for the same playable item. The relay accepts an older ID after the catalog verifies that it refers to the same recording and resolves it to the current ID. The relay verifies the current recording against Navidrome before reading lyrics.

The response contains up to 1 MiB of UTF-8 JSON. The relay returns `Cache-Control: no-store`.

```json
{"recording":"nav:…","kind":"word","lines":[{"start":1000,"end":4000,"text":"云 开","translation":"Clouds part","words":[{"start":1000,"end":2000,"text":"云 "},{"start":2000,"end":4000,"text":"开"}]}]}
```

- `recording` is the opaque catalog ID of the recording. Use it to associate player calibration with that recording.
- `kind` is `word` for word timing, `line` for line timing, `plain` for untimed lyrics, or `none` when lyrics are absent. The `none` response has an empty `lines` array.
- `lines` contains the first usable main lyric track. The relay sorts timed lines by start time, followed by untimed lines in source order. Line and word times are absolute integer milliseconds with the upstream offset applied.
- `start` is `null` for an untimed line. `end` is `null` when its timing is unknown. `text` preserves the spaces and line breaks in the upstream line.
- `translation` contains translations with the same adjusted start time. For untimed tracks of equal length, the relay pairs the lines in source order.
- `words` contains timed words or syllables in start order when Navidrome supplies cues.

The relay returns `400` for malformed queries, `401` for an absent or expired session, and `404` for mismatched, unavailable, or inaccessible recordings. An unusable upstream response returns `502`.

## Sidecar files

The sync script copies UTF-8 `.ttml`, `.elrc`, and `.lrc` files beside local audio files with the same filename stem. The receiver checks content hashes and leaves existing destination files in place on conflict. The default Navidrome priority for these three formats is `.ttml`, then `.elrc`, then `.lrc`.

Rescan Navidrome after adding lyrics. If an existing recording still lacks lyrics after a quick scan, run a full scan. Use absolute clock timestamps in TTML when you intend timings relative to the whole recording. [Navidrome v0.65.0 TTML parser](https://github.com/navidrome/navidrome/blob/v0.65.0/model/lyrics_ttml.go), [OpenSubsonic structured lyrics](https://opensubsonic.github.io/docs/responses/structuredlyrics/)
