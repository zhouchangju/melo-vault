# Melo Vault documentation

This index maps the guides, API references, and operational notes under `docs/`.

## Architecture overview

Melo Vault separates personal catalog state from media playback:

1. **Private catalog (`catalog.py`, `db.py`)**: Stores read-only QQ Music snapshot history, Navidrome track snapshots, and recording-version matches in an owner-only SQLite database (`catalog.sqlite3`).
2. **Navidrome integration (`navidrome.py`, `listening.py`, `plugin/`)**: Synchronizes playable tracks via OpenSubsonic, publishes verified private playlists, and collects local playback events through a Rust WASI plugin (`melo-listening`).
3. **Personalization and organization (`mixes.py`, `flow.py`, `organize.py`, `audio_features.py`)**: Parses Chinese mix requests and JSON rules, scores candidates with scene and global feedback, classifies playlists, and analyzes local audio segments on demand.
4. **Companion relay and PWA (`relay.py`, `audio_index.py`, `web/`)**: Serves a private loopback web player with cross-device playback handoff, SHA-256 verified offline original caching, and synchronized lyrics.
5. **Lyrics pipeline (`lyric_sources.py`, `lyric_align.py`, `lyrics.py`, `scripts/`)**: Acquires version-matched lyrics from public AMLL and LRCLIB sources, optionally generates local word-level timing with MLX Whisper and Demucs, and keeps Linux storage synced over SSH.

## Getting started and hosting

- [runtime.md](runtime.md): On-demand macOS setup with Navidrome, LaunchAgents (`melo up`/`down`/`doctor`), and Tailscale TCP forwarding.
- [hosting.md](hosting.md): Private Linux server layout, systemd units, custom HTTPS reverse proxy, and Tailscale Serve cutover.
- [sync-originals.md](sync-originals.md): Non-destructive, SHA-256 verified original audio and lyric sidecar sync from macOS to Linux over SSH.

## Catalog, mixes, and curation

- [catalog.md](catalog.md): Private SQLite catalog commands, QQ snapshot import, recording version matching, and export.
- [navidrome.md](navidrome.md): Navidrome OpenSubsonic connector configuration, sync behavior, and playlist publication safety.
- [listening.md](listening.md): WASI plugin setup, local playback logs, player sessions, and listening profiles.
- [mixes.md](mixes.md): Chinese mix expressions, JSON `MixSpec` reference, behavioral ranking, private collections, and contextual feedback.
- [flow.md](flow.md): Daily refresh, AI-assisted curation (`context`, `curate`, `explain`, `history`), and verification workflow.
- [organize.md](organize.md): Automatic playlist classification, AI tag suggestions, and bounded local ffmpeg audio analysis.

## Companion player and offline playback

- [relay.md](relay.md): Companion web server security rules, HTTP JSON API, playback session protocol, and explicit HTTPS origin setup.
- [audio-index.md](audio-index.md): Building the SHA-256 original audio index and configuring Tailscale HTTPS Serve.
- [offline.md](offline.md): Browser PWA original-quality caching, manual downloads, storage limits, and offline playback behavior.

## Lyrics pipeline

- [lyrics-sources.md](lyrics-sources.md): Fetching version-matched lyrics from AMLL TTML and LRCLIB (`melo lyrics fetch` / `status`).
- [lyrics-align.md](lyrics-align.md): Local word-level TTML alignment using MLX Whisper and optional Demucs vocal separation.
- [lyrics-refresh.md](lyrics-refresh.md): Automated lyric discovery and optional remote sync with `scripts/refresh_lyrics.py` and `launchd`.
- [lyrics-api.md](lyrics-api.md): Authenticated `/api/lyrics` endpoint contract and TTML/LRC payload format.
- [lyrics-player.md](lyrics-player.md): Full-screen lyrics view, word highlighting, timing offset calibration, and car/Media Session lyrics mode.

## Module contracts and contributing

- [integration.md](integration.md): Internal module contracts, CLI registration rules, and SQLite transaction conventions.
- [../AGENTS.md](../AGENTS.md): Engineering invariants and test commands for coding agents.
- [../CONTRIBUTING.md](../CONTRIBUTING.md): Local development setup, test tiers, and pull request checklist.
- [../SECURITY.md](../SECURITY.md): Threat model, privacy invariants, and vulnerability reporting.
- [../CHANGELOG.md](../CHANGELOG.md): Version history from `0.1.0` to `0.5.0`.
