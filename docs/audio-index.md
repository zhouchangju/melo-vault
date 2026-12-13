# Original audio cache index

Run the index builder as the same OS user as the relay after synchronizing the Navidrome catalog.

```sh
python -m melo_vault.audio_index --home /var/lib/melo-vault --music-dir /srv/music
```

Use the relay's Melo Vault data directory for `--home`. Use the local directory that backs Navidrome's music folder for `--music-dir`. On Linux, pass the canonical mount path and give the service user directory read and search access and file read access. Absolute catalog paths must use the same local path prefix. A container that reports absolute paths needs a matching mount path on the relay host.

The builder reads the current Navidrome account from `navidrome.json` and the synced catalog. It reads music files and replaces `HOME/runtime/audio-index.json` atomically with owner-only `0600` permissions. The `runtime` directory must be private and owned by the service user. Subsequent builds reuse hashes for unchanged files. Run the command again after the song files or catalog paths change.

An authenticated `GET /api/cache-index` returns `scope` and `items`. The scope is stable for the configured backend and account. Each item has `key`, `nav_id`, lowercase SHA-256 `sha256`, byte `size`, `title`, `artists`, `album`, `duration` in seconds, and `playable: true`. A linked recording appears under both its current QQ key and its stable Navidrome key. Both use the same hash and size.

The relay checks current catalog bindings and file state on each request. Items with changed IDs, changed files, missing files, ambiguous paths, or symbolic links are omitted. A missing, unreadable, or foreign index yields the current scope and an empty item list. The response uses `Cache-Control: no-store`. Fetch the original bytes through `/api/audio?key=…&nav_id=…` and check their byte length and SHA-256 against the index.

## Tailscale HTTPS

Keep the relay on `127.0.0.1:4534`. With HTTPS enabled for the tailnet, configure Serve to proxy to the relay's loopback address. [Tailscale Serve documentation](https://tailscale.com/docs/reference/tailscale-cli/serve)

```sh
tailscale serve --bg --https=443 http://127.0.0.1:4534
```

Put the device HTTPS URL from Serve on a single line in the service user's `HOME/runtime/private.url` with mode `0600`, then restart the relay. For example, use `https://device.tailnet.ts.net:443`. The relay accepts the configured HTTPS host with or without `:443`. Browsers send the canonical Origin `https://device.tailnet.ts.net`. The relay uses Secure session cookies on this origin. A legacy IP-based configuration such as `http://100.77.22.11:4533` still maps to the relay at `http://100.77.22.11:4534`.
