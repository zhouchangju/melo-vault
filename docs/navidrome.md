# Navidrome connector

## Configuration

The data directory contains `navidrome.json` and the separate password file. Use mode `0600` for files and `0700` for the data directory and password subdirectories. The connector requires owner-only permissions and rejects symlinks and hard-linked files within these paths.

```json
{
	"url": "http://127.0.0.1:4533",
	"username": "listener",
	"password_file": "runtime/player.password"
}
```

The URL is the Navidrome base address. Include the reverse proxy's path prefix when present. The password file contains a single UTF-8 password with an optional trailing line ending. Use HTTPS for public addresses and Tailscale hostnames. HTTP accepts loopback and literal addresses in the Tailscale IPv4 and IPv6 ranges. Use those ranges only for addresses routed through your tailnet.

The client sends OpenSubsonic signed-token authentication in a POST form body. It uses a fresh salt per request. It connects directly, uses standard TLS certificate verification for HTTPS, and refuses redirects. Exceptions report a local message and may include a recognized numeric OpenSubsonic error code.

## Commands

Global options precede the command. Add `--json` for structured output.

| Command | Result |
| --- | --- |
| `nav status` | Checks the authenticated connection. |
| `nav sync` | Updates the catalog from a verified server census. |
| `nav now` | Shows playback reports for the configured account. |
| `nav publish NAME KEY... [--apply]` | Previews a private playlist. Add `--apply` to create or replace and verify it. |
| `queue show` | Reads the account's saved queue. |
| `queue save --index N --position-ms M KEY... [--apply]` | Previews a queue. Add `--apply` to save and verify it. |

The queue index starts at zero. For A, B, A, index 2 selects the second occurrence of A. Queue keys must resolve to playable tracks. Saving a queue changes the stored resume point on the server. Clients need support for the indexed queue endpoints to resume there.

## Sync and publication

The scanner count and last scan time must remain stable while two paginated `search3` passes return the same ordered IDs. A premature empty page, repeated ID, scan error, or count mismatch leaves the catalog intact. After both passes agree, the connector saves the second pass and marks formerly available IDs absent from that pass as missing. Navidrome reports a server-wide scanner count. A restricted account whose visible library has a smaller count cannot complete a census.

Publish accepts the catalog's QQ and Navidrome keys. It retains the first occurrence of a playable backend ID or confirmed MusicBrainz recording ID. Unmatched QQ candidates and missing tracks appear in the skipped roster. An empty playable roster, a different account or endpoint, a changed scanner snapshot, or a failed `getSong` preflight stops publication.

Apply creates a private playlist on the first write and uses the stored ID for subsequent replacements. The connector checks the owner, name, privacy, editability, and exact order before replacing and after writing. Same-name playlists visible to the account cause a conflict, even if they belong to another user. The local lock serializes writes from the same catalog. The server API has no conditional replacement, so an external change during the write can race the preflight check.

Apply stops if a previously published recording is still unavailable in the catalog. This protects a saved rule with `playable_only` when its new selection omits the unavailable recording. A unique [exact recording match](catalog.md#python-reference) under a fresh ID can restore the original catalog key. If several files match, inspect `match report` and confirm the intended version. Use `match unlink` first if the QQ track still has a link to the missing version. Publish under a new name if the previous playlist still has a protected missing recording.

### Interrupted publication

| Receipt state | Meaning |
| --- | --- |
| `pending` | The write intent was saved before the request finished. |
| `verified` | The server's playlist ID and ordered roster matched during read-back. |
| `uncertain` | The write response or read-back could not be verified. |

Run the same publish command with `--apply` to reconcile an interrupted write. If the receipt has an ID and the playlist still matches the intended order and metadata, Melo Vault records it as verified without another server write. If you pass a different roster during recovery, the command verifies the previous roster first and asks for a separate invocation to apply the new order.

If the create response was lost before the ID was saved, the receipt cannot prove which playlist the server created. Inspect the server playlist and use a different name for a new publication. If the receipt has an ID and the playlist differs from the intended order, inspect the server playlist before proceeding. The connector leaves existing playlists and local receipts in place.

## Python reference

Import from `melo_vault.navidrome`. Apply requires the private, persistent connection returned by `db.connect` with no open caller transaction so that the receipt can commit before the server write.

| Function | Return value |
| --- | --- |
| `Client.from_home(home)` | A client with `username` and `server_key`. The server key derives from the canonical endpoint and account and excludes the password. |
| `Client.call(method, **params)` | The inner OpenSubsonic response object with a validated success status. Lists and tuples encode as repeated form parameters. |
| `Client.stream(id, range_header=None)` | A raw audio response with `status`, `headers`, `read()`, and `close()`. Use it in a context manager. A range must be a single byte range. |
| `status(client)` | `connected`, `server_key`, and any validated `version` and `serverVersion` fields. |
| `sync(conn, client)` | `synced`, `auto_linked`, `available`, `marked_missing`, and `server_key`. The synced count includes new missing marks. |
| `now_playing(client)` | `count` and `entries`. Entries contain the song ID and available display and playback fields. |
| `publish(conn, client, name, keys, *, apply=False)` | `name`, `playlist_id`, `applied`, `state`, `changed`, `server_key`, `count`, `ids`, `items`, and `skipped_count` and `skipped`. After apply, `reconciled` indicates recovery verified a previous write. |
| `get_queue(client)` | `ids`, `items`, `index`, `position_ms`, `count`, and `username`. An empty queue has a null index and position zero. |
| `save_queue(client, ids, index, position_ms)` | The same fields as `get_queue` after exact verification. This callable accepts backend IDs for trusted playback callers. |
| `register(subparsers)` | Registers the `nav` and `queue` command groups with their handlers and renderers. |

Published items contain `key`, `title`, `artists`, `album`, and `nav_id`. Skipped items have the same fields and a `reason` of `missing` or `duplicate`. Queue items contain `id` and any available `title`, `artist`, `album`, and `duration` fields. Queue and playlist previews omit server file paths.

Run the connector tests with `python3.12 -m unittest tests.test_nav_connector -v`.
