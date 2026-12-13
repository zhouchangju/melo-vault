# Contributing to Melo Vault

Thank you for your interest in contributing to Melo Vault. This guide covers local setup, verification, coding rules, and privacy expectations.

## Requirements

- Python 3.12 or later (no third-party runtime dependencies).
- Optional: Rust toolchain with the `wasm32-wasip1` target to build the Navidrome plugin in `plugin/`.
- Optional: `ffmpeg` and `ffprobe` for local audio analysis, embedded lyric detection, and live Navidrome tests.
- Optional: Python Playwright with Chromium (and WebKit on macOS) for browser integration tests.

## Local setup

Clone the repository and install the package in editable mode inside an isolated environment.

```sh
git clone <repository-url>
cd melo-vault
uv tool install --python 3.12 --editable .
```

You can also run the CLI directly from the repository root without installing it:

```sh
python3.12 -m melo_vault --help
```

## Running tests

Run the default unit test suite before opening a pull request:

```sh
python3.12 -m unittest discover -v
```

Build the WASI plugin and run live Navidrome integration tests when changing `plugin/`, `navidrome.py`, `listening.py`, `relay.py`, or `lyrics.py`:

```sh
rustup target add wasm32-wasip1
python3.12 plugin/package.py
MELO_TEST_NAVIDROME=/path/to/navidrome python3.12 -m unittest discover -v
```

Run browser tests when changing files under `melo_vault/web/` or relay endpoints:

```sh
MELO_TEST_BROWSER=1 python3.12 -m unittest tests.test_browser_playback tests.test_glass_player tests.test_offline tests.test_lyrics_cache tests.test_lyrics_player -v
```

Set `MELO_CHROMIUM` if Chromium is outside Playwright's default location, and set `MELO_TEST_OFFLINE_WEBKIT=1` to include WebKit offline checks.

## Architecture and style rules

Read [AGENTS.md](AGENTS.md) and [docs/integration.md](docs/integration.md) before making structural changes. Keep these constraints in mind:

- **Standard library only**: Keep `melo_vault/` free of third-party Python runtime dependencies.
- **No external web assets**: Keep `melo_vault/web/` self-contained with no CDN fonts, external scripts, or inline event handlers. Update `pyproject.toml`, `melo_vault/web/sw.js`, and `melo_vault/relay.py` whenever adding or renaming web files.
- **Transactional SQLite writes**: Use `db.transaction(conn)` and keep `PRAGMA user_version` unchanged for feature-module tables.
- **Safe errors**: Raise `ValueError` with a clear Chinese explanation for user-facing errors. Never include passwords, session tokens, private URLs, local filesystem paths, or raw upstream payloads.
- **Synthetic tests only**: All tests must use temporary directories, synthetic audio/metadata, and loopback servers. Never read `~/.melo-vault` or `~/Music`.

## Privacy checklist before submitting

Verify your diff before opening a pull request:

1. No personal music files, lyric files, QQ snapshots, SQLite databases, or log files are included.
2. No passwords, API tokens, SSH keys, Tailscale domains, private hostnames, or personal filesystem paths appear in code, docs, tests, or commit messages.
3. Relevant guides in `docs/` and entries in `CHANGELOG.md` reflect any user-facing changes.

## Commit messages

Use concise Conventional Commits, for example:

- `feat(lyrics): add fallback matching for albumless tracks`
- `fix(relay): reject stale queue updates after session expiry`
- `docs: update Linux reverse proxy headers`
- `test(offline): cover interrupted cache downloads`
