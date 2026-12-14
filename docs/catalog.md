# Melo Vault catalog

Python 3.12 or later. Run `python3 -m melo_vault` from the repository root or run `melo` after installing the package.

## Command reference

Global options precede the command. `--home PATH` takes precedence over `MELO_HOME` and `~/.melo-vault`. `--json` selects JSON on standard output. Errors go to standard error and set a nonzero exit code.

| Command | Result |
| --- | --- |
| `init` | Initializes the catalog. |
| `import-qq PATH` | Imports one QQ organizer snapshot file or all `*/snapshot.json` files directly beneath the selected directory. |
| `stats` | Counts catalog records, QQ snapshots, and playlist observations. |
| `lists [--history]` | Shows the latest playlist state. Add `--history` to include earlier states and names. |
| `search QUERY` | Searches the current catalog by title, artist, or album. |
| `show KEY` | Shows both source versions, QQ observations and memberships, candidates, and match events. Accepts the keys below or a raw QQ MID. |
| `match report` | Lists QQ tracks, active matches, and recording candidates with a reason and any prior decision. |
| `match confirm QQ_MID NAV_KEY` | Confirms a pair. Accepts the Navidrome key printed by the match report. |
| `match reject QQ_MID NAV_KEY` | Rejects a pair and clears its active link if it had one. |
| `match unlink QQ_MID NAV_KEY` | Clears the active link and prevents automatic pairing of these two identities again. |
| `catalog export [PATH]` | Exports JSON to standard output or creates a private JSON file at a new local path. |

Directory import requires each snapshot ID to agree with its parent folder name. A batch either imports completely or rolls back. The catalog compares parsed JSON content, including a normalized capture timestamp, for repeat imports. It rejects disagreement between snapshot ID and content. A catalog binds to one QQ account. A snapshot must contain only playlists owned by that account. Raw account and owner fields are excluded from catalog records and exports. The export includes song, playlist and listening metadata. It omits Navidrome paths.

## Python reference

`db.connect(home: Path) -> sqlite3.Connection` creates or opens `catalog.sqlite3` under a directory owned by the current user with private permissions. New directories and databases use modes `0700` and `0600`. Pass an owner-only directory if it already exists. Connections use `sqlite3.Row`, foreign keys, and a versioned schema. Close the connection with `contextlib.closing` or `conn.close()`. Use `db.transaction(conn, *, write=True)` to group calls. Mutating catalog functions open transactions or use savepoints inside caller transactions.

`catalog.import_qq(conn: sqlite3.Connection, path: Path) -> dict` returns `{"imported": int, "unchanged": int}`. A QQ MID is immutable. Catalog display metadata comes from the latest snapshot that observed that MID. The current memberships come from the latest snapshot for the account, even if it omits the MID or has no songs. Snapshots sort by capture time in UTC and then by snapshot ID. Memberships preserve the list identity, name, liked marker, and count at capture time. QQ membership has no track position or playback timestamp.

`catalog.sync_tracks(conn: sqlite3.Connection, server_key: str, tracks: list[dict]) -> dict` returns `{"synced": int, "auto_linked": int}`. Use a stable local backend identifier such as `"home_music"` for `server_key`. Pass OpenSubsonic `getSong` child objects with `id` and `title`. The parser accepts `artists` as names or objects with `name`, falls back to `artist`, and reads `album`, `duration`, `genre`, `path`, `playCount`, `played`, `userRating`, and `starred`. Supply `missing: true` to mark an item unavailable. Rows omitted from a batch retain all state. A minimal child preserves absent metadata. A full Navidrome child with `type: "music"` maps omitted playback count, rating, and starred state to `0`, `0`, and `false`. It clears an absent `played` when the count is zero.

`catalog.tracks(conn: sqlite3.Connection) -> list[dict]` returns QQ records in MID order, followed by standalone Navidrome records in key order. Each record has these fields.

| Key | Value |
| --- | --- |
| `key` | Stable `qq:<MID>` or `nav:<digest>`. A linked row uses the QQ key. |
| `title`, `artists`, `album` | String, list of strings, and nullable string. Linked rows display QQ metadata. |
| `source` | `"qq"`, `"navidrome"`, or `"linked"`. |
| `qq_mid` | String or `null`. |
| `nav_key`, `server_key`, `nav_id` | Nullable strings. The server key and song ID together identify the backend item. |
| `duration`, `genre`, `path` | Nullable seconds, genre string, and the path string supplied by the backend. |
| `play_count`, `last_played`, `rating`, `starred` | Nullable integer, ISO 8601 UTC string, integer from 0 through 5, and boolean. |
| `missing` | Boolean. True for a QQ-only row or a Navidrome row marked missing. |
| `liked` | Boolean. True when the track belongs to a liked list in the latest QQ snapshot. |
| `memberships` | Object with `current` and `history` arrays. History includes current memberships. |

A verified Navidrome census can move an unavailable recording to another backend ID. The old and new records must have the same normalized title, nonempty artist list, and nonempty album. Both sides must be unique. A previously retired ID can return if its history points to the same catalog key and the ID has never been flagged as recycled. The move preserves the Navidrome key, the QQ link, and manual match decisions. Preferences stored against either key still resolve to the same recording.

When both versions name an artist, a substantial change to either the base title or all credited artists flags a recycled ID during a verified census. The check tolerates case, spacing, punctuation, and single-character typos in longer words. Title version labels and album changes alone can still affect automatic matching. The catalog keeps the previous recording and its preferences and withholds the recycled ID from playback. An incomplete batch can suspend playback until a complete census confirms the conflict or restores the original version. To catalog unrelated audio that reused an ID, sync after Navidrome assigns the audio a fresh ID.

A membership has `playlist_id`, `name`, `snapshot_id`, and `snapshot_at` as strings, `liked` and `current` as booleans, `song_count` as an integer, and `source` equal to `"qq"`. Memberships sort by capture time, snapshot ID, and playlist ID for lookup. Linked records retain `nav_key` as an alias. You can resolve either key through `catalog.show(conn, key: str) -> dict`. A later unlink exposes the same Navidrome key as a standalone record and preserves the QQ key. Use both keys to look up preferences recorded before a link.

`catalog.match_report(conn) -> list[dict]` returns a row for each QQ track with `status` (`auto`, `confirm`, `review`, or `unmatched`), `reason`, optional `active` candidate, and `candidates`. Automatic matching requires equal normalized titles and nonempty artist lists, an equal nonempty album, and a unique pair across both sources. Normalization folds Unicode compatibility forms, case, and whitespace and compares artist lists without regard to order. Version labels in titles remain part of the exact comparison. The report can show alternate versions with explicit markers such as `（现场版）` for manual review. Missing files retain their links but cannot play. A change in recording metadata invalidates an automatic link when the sources disagree. Manual decisions persist.

`catalog.set_match(conn, action: str, qq_mid: str, nav_key: str) -> dict` accepts `confirm`, `reject`, or `unlink`. It returns `qq_mid`, `nav_key`, `action`, and a boolean `changed`. A repeated decision is idempotent. Confirming a different candidate for an already linked track requires unlinking first. A later explicit confirmation can override a rejected or unlinked pair.

Future CLI modules can expose `register(subparsers) -> None`. Register a command with `parser.set_defaults(handler=handler)`. Each `handler(args, conn)` returns a JSON-serializable value. Register `renderer=renderer` on the same parser if the command has a human-readable view. The renderer receives the returned value and returns a string. The root opens and closes the connection.

Run the synthetic regression suite with `python3 -m unittest discover -v`.

## Private collections

Use `melo collection list` to see your collections. The commands accept a collection name or ID. Name lookup folds case, Unicode width, and repeated spaces. Names are unique within the configured Navidrome account. With no account configured, the command uses local collections. Existing collections without an account stay local.

```sh
melo collection create '夜间' --description '晚上常听'
melo collection add '夜间' qq:example --note '适合睡前'
melo collection show '夜间'
melo collection rename '夜间' '睡前'
melo collection remove '睡前' qq:example
melo collection delete '睡前'
```

The player counts each currently visible recording once. Playing a large collection loads a window of up to 500 playable recordings containing your selection. Adding a recording through another catalog alias updates its note and keeps its original addition time. Deleting a collection removes its membership records. Use the global `--json` flag before `collection` for machine-readable output.
