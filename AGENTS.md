# AGENTS.md

Guidelines for coding agents working in `melo-vault`.

## Project overview

Melo Vault is a private personal music catalog, mix engine, synchronized lyrics pipeline, and cross-device web companion player built on top of Navidrome.

- **Python package (`melo_vault/`)**: Pure Python 3.12+ standard library at runtime. Do not add third-party runtime dependencies to `pyproject.toml`.
- **Companion web app (`melo_vault/web/`)**: Vanilla HTML, CSS, JavaScript, and Service Worker PWA with no build bundler and no external CDN assets.
- **Navidrome plugin (`plugin/`)**: Small Rust crate compiled to `wasm32-wasip1` and packaged as `plugin/target/melo-listening.ndp` via `plugin/package.py`.
- **Operational scripts (`scripts/`)**: Standalone Python 3.12+ scripts for SHA-256 verified SSH sync (`sync_originals.py`) and incremental lyric refresh (`refresh_lyrics.py`).
- **Agent skill (`skills/melo-vault/SKILL.md`)**: Workflow instructions for natural-language playlist curation using the local CLI.

## Repository map

- `melo_vault/db.py`: Owner-only SQLite connection (`0700` dir, `0600` file), core catalog schema (`SCHEMA_VERSION = 1`), and savepoint-aware `transaction(conn)`.
- `melo_vault/catalog.py`: QQ Music local snapshot import, recording version matching, and catalog export.
- `melo_vault/nav_transport.py`, `melo_vault/navidrome.py`: OpenSubsonic client, catalog sync, queue sync, and verified private playlist publishing.
- `melo_vault/listening.py`: Local WASI plugin JSONL event importer and playback signal aggregation.
- `melo_vault/mix_spec.py`, `melo_vault/mix_rules.py`, `melo_vault/mixes.py`: Chinese natural-language mix parser, MixSpec validation, contextual scoring, and saved dynamic rules.
- `melo_vault/flow.py`, `melo_vault/flow_context.py`: End-to-end `context`, `curate`, `explain`, `history`, and `refresh` workflows.
- `melo_vault/organize.py`, `melo_vault/audio_features.py`: Playlist evidence classification, AI tag suggestion import, and bounded local ffmpeg audio segment analysis.
- `melo_vault/relay.py`, `melo_vault/relay_state.py`: Loopback HTTP companion server, session auth, cross-device playback handoff, and range-aware audio proxy.
- `melo_vault/audio_index.py`: SHA-256 original audio index for verified offline caching.
- `melo_vault/lyrics.py`, `melo_vault/lyric_providers.py`, `melo_vault/lyric_sources.py`, `melo_vault/lyric_ttml.py`, `melo_vault/lyric_align.py`: AMLL TTML and LRCLIB lookup, TTML normalization, local MLX Whisper/Demucs alignment, and authenticated `/api/lyrics` serving.
- `melo_vault/runtime.py`: On-demand macOS LaunchAgent management (`melo up`, `down`, `doctor`, `server`, `connect`).
- `melo_vault/cli.py`: Top-level CLI entrypoint (`melo` / `python3.12 -m melo_vault`).
- `tests/`: `unittest` suite using synthetic data, temporary directories, and isolated loopback servers.
- `docs/`: Detailed module, API, protocol, and deployment guides. See [docs/README.md](docs/README.md).

## Engineering invariants

Follow these rules whenever changing code or docs.

### Data isolation and privacy

- Keep code and personal data strictly separated. User state lives under `--home`, `MELO_HOME`, or `~/.melo-vault` (`0700` directory, `0600` files).
- Each data directory binds to one QQ account and one Navidrome server plus user pair. Never cross-contaminate tracks, signals, or playlists across accounts.
- Never expose local filesystem `path` values in recommendations, CLI previews, HTTP JSON responses, or logs.
- Never print, log, or embed passwords, session tokens, private URLs with credentials, or raw upstream responses in error messages.
- Guard all local filesystem traversal against symlinks (`O_NOFOLLOW`) and path escapes.

### SQLite and module contracts

- Always execute writes inside `db.transaction(conn)`. Never implicitly commit a caller's transaction.
- Feature modules create their own prefixed tables lazily on demand. Do not bump `PRAGMA user_version` for feature tables, and keep `PRAGMA foreign_keys = ON`.
- Each CLI module exports `register(subparsers)` and attaches `handler(args, conn)` (returns JSON-serializable data) and `renderer(result)` (formats Chinese CLI output). Global flags `--home` and `--json` precede subcommands.
- Raise `ValueError` with a safe Chinese explanation for expected user or boundary errors.

### Relay and web companion security

- Bind local services to `127.0.0.1` by default (`4533` for Navidrome, `4534` for relay).
- Keep CORS disabled. Enforce `Host` and `Origin` checks on state-changing `POST` endpoints, `HttpOnly` and `SameSite=Strict` cookies (plus `Secure` on HTTPS origins), and `Cache-Control: no-store` on API responses.
- Never add external scripts, external fonts, remote album artwork, inline scripts, or inline event handlers to `melo_vault/web/`. Render catalog text as plain text.
- Whenever adding or renaming files under `melo_vault/web/`, update both `[tool.setuptools.package-data]` in `pyproject.toml` and the asset list in `melo_vault/web/sw.js` and `melo_vault/relay.py`.

### Playlist publication and recording identity

- Only write to private playlists managed by Melo Vault. Verify published track order from Navidrome and preserve existing playlists on empty results, manual-edit conflicts, or uncertain outcomes.
- Preserve recording identity across Navidrome ID rebinds via `nav_id_history`. Reject recycled IDs that point to a different recording.

## Verification commands

Run tests from the repository root with Python 3.12 or later.

```sh
# Fast default unit test suite (no external binaries required)
python3.12 -m unittest discover -v

# Targeted test module
python3.12 -m unittest tests.test_catalog -v

# Build the Navidrome WASI plugin (requires rustup target add wasm32-wasip1)
python3.12 plugin/package.py

# Include live Navidrome integration tests (requires ffmpeg and built plugin)
MELO_TEST_NAVIDROME=/path/to/navidrome python3.12 -m unittest discover -v

# Include Playwright browser tests (Chromium, optional WebKit)
MELO_TEST_BROWSER=1 python3.12 -m unittest tests.test_offline tests.test_lyrics_cache tests.test_glass_player -v
```

Optional environment variables for browser tests are `MELO_CHROMIUM` (path to Chromium binary) and `MELO_TEST_OFFLINE_WEBKIT=1`.

## Repository hygiene

- Never commit personal music files, lyric sidecars, QQ snapshots, SQLite databases, logs, credentials, or real private hostnames/IPs.
- Linux server release steps live in [docs/hosting.md](docs/hosting.md). Keep machine-specific deployment targets (`MELO_DEPLOY_TARGET`, `MELO_DEPLOY_ORIGIN`) only in the gitignored local `.env.deploy` (`0600`), never in tracked files.
- Use synthetic fixtures in `tests/`. Keep tests hermetic so they never read `~/.melo-vault` or `~/Music`.
- Update relevant files in `docs/` and `CHANGELOG.md` when adding user-facing commands, API fields, or behavioral changes.
