# Collect local listening history

Build the plugin with Rust and Python 3.12 or later.

```sh
rustup target add wasm32-wasip1
python3 plugin/package.py
```

The build produces `plugin/target/melo-listening.ndp` with `manifest.json` and `plugin.wasm`. The build uses the checked-in Cargo lockfile and fixed archive timestamps. Use the same Rust toolchain to reproduce the bytes.

## Install for one account

1. Set Navidrome's `DataFolder` to `runtime/data` within the Melo Vault data directory. Use an absolute path in Navidrome's config if it starts outside that directory. Run Navidrome as the account that runs Melo Vault, with `umask 077`.
2. Enable `[Plugins]` in Navidrome's config with `Enabled = true`. Copy `melo-listening.ndp` to the configured plugins folder. The default is `DataFolder/plugins`. Keep the filename so Navidrome assigns the ID `melo-listening`.
3. Open **Plugins** as a Navidrome admin and rescan. Edit **Melo Listening**, grant access to the account in Melo Vault's `navidrome.json`, and set the plugin's `username` to that account. Save and enable the plugin.
4. Use a client that sends OpenSubsonic playback reports or scrobbles to Navidrome. Use the following commands to import immediately or inspect the local history.

```sh
python3 -m melo_vault --home /path/to/private-vault listening import
python3 -m melo_vault --home /path/to/private-vault listening history --limit 20
python3 -m melo_vault --home /path/to/private-vault --json listening stats
```

The three commands read the [connector configuration](navidrome.md#configuration) for the account and endpoint identity. Import reads local files. History and stats read the private SQLite catalog.

## Records and play counts

The plugin needs only Navidrome's users and storage permissions. It applies the configured username in addition to the server's account grant. It appends records under `runtime/data/plugins/melo-listening/storage/events-<day>.jsonl`. The filename day is the UTC day number since 1970-01-01 when the callback arrived. Version 1 records contain the username, track ID, event kind, Unix timestamp in milliseconds, duration and position in milliseconds, state, and player ID. Inapplicable fields are null. Now-playing timestamps use the callback arrival time. Scrobbles and playback reports retain Navidrome's second-resolution event time.

Import binds the SQLite listening tables to the configured endpoint and account. The CLI mix, context and curate commands and the web mix endpoint automatically import changed local logs for the configured account. A cached signature skips unchanged files. Each import checks all matching files, so rotating, renaming within the filename pattern, or rereading logs leaves previously imported records in SQLite. It waits for the newline before importing a record. Malformed complete lines and rows for another account count as skipped. If data collection is interrupted during a write, the next append starts on a fresh line.

A received scrobble counts as one play, with retries collapsed by track and source timestamp. Navidrome supplies only second-resolution timestamps for scrobbles, so two distinct scrobbles for the same song in the same second also collapse. Playback reports and Navidrome's catalog counters do not add to that total. An explicit stop at a positive position below half the track duration or four minutes, whichever is shorter, contributes one early-stop signal. Pauses and expired sessions are excluded from that count. Only the last three early stops can affect ranking. Each penalty decays over 14 days from that stop. A later play cannot renew an old penalty. A verified change of recording ID retains the listening signals. Recycled IDs are excluded from this transfer. A player that skips reporting, disables scrobbling, or listens offline can leave gaps.

## Player sessions

```sh
melo listening sessions --limit 20
melo --json listening profile
```

Both commands use the configured Navidrome account. `sessions` lists recent player sessions. `profile` summarizes total listening time, completion, active quick skips, replays, seeks backward, and lyric views. Sessions record the amount played, how playback ended, and the scene when supplied.

Offline sessions count after the device syncs its queued events. The sync protocol accepts up to 50 events per batch and deduplicates event IDs within each Navidrome account. A missing recording counts as skipped. When the server permanently rejects a batch, the player splits it and discards individually rejected events. Temporary errors leave queued sessions available for retry. The session list omits audio paths and upstream IDs.

A completed session counts as a play. Otherwise, it needs half the track duration or four minutes, whichever is shorter. A session with unknown duration needs 30 seconds. Completion rate averages the proportion listened across sessions with a known positive duration. An active next-track action or selection of a different track counts as a quick skip when it occurs before a quarter of the track or 30 seconds, whichever is shorter. With unknown duration, the threshold is 30 seconds. Switching to another track immediately after playback starts can count as a quick skip even when less than one second has played.

The profile groups qualifying plays by scene and the local hour saved with each session. The buckets are `morning` (06:00–11:59), `afternoon` (12:00–17:59), `evening` (18:00–22:59), and `late_night` (23:00–05:59). A session without a local hour cannot contribute to a time bucket.

Mixes take the largest online play count reported by Navidrome, the plugin, or player sessions, then add qualifying offline plays. See [how these signals affect mix ranking](mixes.md#推荐依据和反馈).

## Verify with synthetic audio

Run from the repository root. The live test starts Navidrome v0.65.0 on loopback with a generated config and disposable database, users, and audio. It loads the actual package and invokes OpenSubsonic playback reports. It checks all playback event types, excludes an ungranted account, and imports the resulting log twice.

```sh
python3.12 plugin/package.py
MELO_TEST_NAVIDROME=/path/to/navidrome python3.12 -m unittest -v \
  tests.test_listening tests.test_listening_live
```

The live test requires `ffmpeg`. The unit tests use private fixtures and run without Navidrome.
