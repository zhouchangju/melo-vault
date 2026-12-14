# Changelog

All notable changes to Melo Vault are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Version `0.x` indicates pre-1.0 development; CLI flags, local tables, and HTTP payloads may evolve before `1.0.0`.

## [Unreleased]

### Added

- Companion login survives relay and browser restarts with persistent sessions and a sliding 400-day cookie. Use `melo relay rotate-password` to revoke all existing logins.
- Player session storage and the `melo listening sessions` and `melo listening profile` commands.
- Private collections with the `melo collection` command, plus append-only mix feedback history.
- Mixes use completion, replay, quick skips, scene, and time of day as ranking evidence. AI curation context includes session summaries, collection names, and feedback counts.
- Collection names such as 写代码 and 粤语 contribute to track classification. Activity labels also inform scene ranking.
- The companion search box now finds partial song titles, artist names and albums across the signed-in library. Combine terms with spaces, or enter a smart request to generate a mix.

### Fixed

- Online playback tolerates slow browser reads and resumes interrupted audio streams. If the player has to retry the track, it starts from the last playback position.
- Keep collections and feedback history scoped to the active account. Collection counts reflect the recordings shown.
- Verify the live recording before syncing a like to Navidrome. Local feedback still saves when verification fails.
- Keep valid offline sessions moving past rejected events. Deduplicate event IDs per account and retain immediate track switches after playback starts.
- Start playback from any track in a large collection and include QQ-only listening sessions from the active account in mix evidence.
- The player retries the same recording after a premature end. It keeps the verified audio ready if the browser requires a tap and cancels stale playback attempts on handoff.
- Compatible iPhones and iPads can recover MP3 playback using temporary PCM audio decoded on the device. Cached files keep their original quality.

## [0.5.0] - 2026-12-13

### Added

- **Synchronized lyrics acquisition (`melo lyrics fetch`, `melo lyrics status`)**: Version-matched lookup against public AMLL TTML and LRCLIB sources with duration, artist, album, and QQ MID checks, TTML normalization, cooldown checkpoints, and non-destructive sidecar writing.
- **Local word-level alignment (`melo lyrics align`)**: Offline word and character timing generation via local MLX Whisper models with optional Demucs vocal separation.
- **Incremental lyric refresh (`scripts/refresh_lyrics.py`)**: Settle-window scanner and checkpoint inventory for checking newly added audio files, with optional chained SSH original sync.
- **Companion lyrics player (`melo_vault/lyrics.py`, `melo_vault/web/lyrics.js`)**: Authenticated `/api/lyrics` endpoint, full-screen synchronized lyrics view with word-level highlight and tap-to-seek, translation display, per-track timing offset calibration, offline lyric caching (up to 1 MiB per track), and opt-in Media Session car lyrics mode.
- **Open-source documentation and repository hygiene**: Added `AGENTS.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `SECURITY.md`, and `docs/README.md`; expanded `.gitignore` and package metadata in `pyproject.toml`.

### Changed

- Updated `scripts/sync_originals.py` to transfer matching UTF-8 `.ttml`, `.elrc`, and `.lrc` sidecars alongside original audio files without overwriting existing files.
- Updated `melo_vault/lyric_providers.py` User-Agent header to `MeloVault/0.5`.
- Removed local wrapper and machine-specific path references from `docs/listening.md` and `docs/lyrics-align.md`.

## [0.4.0] - 2026-12-13

### Added

- **Original-quality offline playback (`melo_vault/web/offline.js`, `sw.js`, `manifest.webmanifest`)**: PWA offline playback with SHA-256 verification, 1 GiB LRU auto-cache, manual download for tracks, mixes, or full libraries, Wi-Fi prefetch, and logout cleanup.
- **Authenticated audio hash index (`melo_vault/audio_index.py`, `GET /api/cache-index`)**: Per-account SHA-256 and byte-size index for verifying downloaded originals.
- **Compact queue deltas**: Opt-in `X-Melo-Queue` revision header on `/api/state` and `/api/transport` to omit unchanged queue item payloads.
- **Verified original sync (`scripts/sync_originals.py`)**: Incremental, non-destructive SSH transfer from macOS to private Linux storage with SHA-256 verification, free-space guards, symlink rejection, and refresh-hook retry support.
- **Explicit private HTTPS origin (`runtime/public.url`)**: Support for serving the companion player behind a single configured TLS reverse proxy with `Secure` session cookies.
- **Hosting guide (`docs/hosting.md`)**: Architecture and cutover procedures for Linux systemd services, reverse proxies, and Tailscale Serve.

### Fixed

- Restored the current catalog page when clearing a search or submitting an empty query.
- Recovered premature browser audio `ended` events without skipping ahead in the playback queue.

## [0.3.0] - 2026-12-13

### Added

- **Redesigned companion web player**: Responsive frosted-glass library and spinning vinyl record player with deterministic per-track illustrations, ivory and charcoal themes, and reduced-motion handling.
- **Paginated library browsing**: Compact pager (`limit` and `offset`) with consistent snapshot totals that browses large libraries without replacing the active playback queue.
- **Reversible preference API (`POST /api/preferences`)**: Active global and scene preference queries, toggleable likes and scene feedback, and consistent reaction state across linked QQ and Navidrome recordings.

### Fixed

- Preserved original queue order when toggling shuffle on or off across device handoffs.
- Protected reading position, playlist naming forms, and opened selections from late background sync responses.
- Improved dark-mode contrast and control legibility on frosted surfaces.

## [0.2.0] - 2026-12-12

### Added

- **Personal mix engine (`melo mix`, `melo mixes`, `melo feedback`)**: Chinese natural-language mix parser, structured JSON MixSpec rules, contextual scene and global feedback (`like`, `dislike`, `fit`, `avoid`, `snooze`, `reset`), era filtering by tagged year, and saved dynamic rules.
- **AI curation workflow (`melo context`, `melo curate`, `melo explain`, `melo history`, `melo refresh`)**: Structured candidate batching, curated selection verification with reasons, and Codex skill instructions in `skills/melo-vault/SKILL.md`.
- **Automatic classification and local audio analysis (`melo classify`, `melo suggestions`, `melo analyze`)**: Multi-source playlist evidence classification, reviewable AI tag suggestion import, and bounded local ffmpeg segment loudness/dynamics analysis (first 180 seconds).
- **Playable-only web reranking**: In-page "playable only" rerolls and dynamic rule saving that preserve original constraints without interrupting playback.

### Fixed

- Enforced per-track early-stop decay (14-day window) and automatic local listening journal catch-up before ranking.
- Hardened recording identity tracking across Navidrome ID changes (`nav_id_history`), rejected recycled IDs, and verified feedback and mappings before playlist publication.
- Isolated configured library data and local journals from playback credentials so offline mixes work cleanly.

## [0.1.0] - 2026-12-12

### Added

- **Private SQLite catalog (`melo init`, `melo import-qq`, `melo match`, `melo search`, `melo show`, `melo lists`, `melo stats`, `melo catalog export`)**: Owner-only storage (`0700`/`0600`), read-only QQ Music snapshot import, and recording-version matching.
- **Navidrome connector (`melo nav`, `melo queue`)**: OpenSubsonic client with catalog synchronization, indexed queue handling, and verified private playlist publishing.
- **Browser playback relay (`melo relay serve`)**: Loopback HTTP server with password auth, `HttpOnly`/`SameSite=Strict` sessions, cross-device playback handoff (`load`, `claim`, `update`, `reorder`), and range-aware audio proxying.
- **Navidrome WASI listening plugin (`plugin/`, `melo listening`)**: Rust `wasm32-wasip1` plugin recording scoped playback events locally to JSONL with idempotent SQLite import.
- **Companion web page (`melo_vault/web/`)**: Initial browser listening UI with playback handoff and read-only QQ track links.
- **macOS service runtime (`melo up`, `melo down`, `melo doctor`, `melo server`, `melo connect`)**: On-demand LaunchAgent management for Navidrome and the relay server.
