# Sync original music to private storage

## Prepare the Linux receiver

1. Install Python 3.12 at `/opt/melo-vault/python/bin/python3.12`.
2. Create the `melovault` group. Give the library reader membership in that group.
3. Provision `/srv/melo-vault/music` and its existing subdirectories as `root:melovault` with mode `2750`. Keep the ancestors of the music directory under administrator control.
4. Install the same version of [sync_originals.py](../scripts/sync_originals.py) on Linux at `/opt/melo-vault/sync_originals.py`. Make it root owned with mode `0644`. Keep `/opt/melo-vault` under administrator control.
5. Provision the root-owned, executable `/opt/melo-vault/refresh-library`. It runs as root after additions and should be safe to rerun.
6. Authorize the SSH account to run these exact commands with `sudo -n`. In the example rule, replace `sync_user` with the SSH account.

   ```sudoers
   sync_user ALL=(root) NOPASSWD: /opt/melo-vault/python/bin/python3.12 -I -X utf8 /opt/melo-vault/sync_originals.py --receive, /opt/melo-vault/python/bin/python3.12 -I -X utf8 /opt/melo-vault/sync_originals.py --receive --apply, /opt/melo-vault/python/bin/python3.12 -I -X utf8 /opt/melo-vault/sync_originals.py --receive --apply --retry-refresh
   ```

## Preview and apply from the Mac

Use the SSH host alias or `user@host` for the private Linux server. Set up noninteractive authentication and verify the server's host key in your SSH known-hosts file first. For a custom SSH port, use a config alias.

```sh
python3.12 scripts/sync_originals.py --target music-storage
python3.12 scripts/sync_originals.py --target music-storage --apply
```

The first command prints missing and conflicting paths and a count for each outcome. The default source is `~/Music/Melo Vault`. To sync another source, pass `--music-dir "/path/to/music"`. The contents of that directory become paths relative to `/srv/melo-vault/music`.

Empty files and files changing during transfer are rejected. The sync handles MP3, M4A, FLAC, WAV, OGG, Opus, AAC, and ALAC files. Matching UTF-8 .ttml, .elrc and .lrc sidecars follow the audio. The client skips lyrics when the audio conflicts or multiple audio files share the same stem. It also copies images named `cover`, `folder`, `front`, `back`, `album`, `albumart`, or `artwork` with a JPG, JPEG, PNG, WebP, GIF, BMP, TIFF, or AVIF extension. These checks are case insensitive. The sync skips AppleDouble files, rejects symlinks, and preserves the source paths as UTF-8, including decomposed characters.

Apply streams missing files without re-encoding and verifies SHA-256 before installing them. The receiver checks for at least 4 GiB of available space after the upload, and checks the declared size plus that reserve before accepting bytes. New files have mode `0640` and owner `root:melovault`. Existing files with the same checksum require no upload. A conflict leaves the original in place, allows other missing tracks to sync, and exits with status 1.

## Retry a refresh

An ordinary apply retries a pending refresh even if every original already exists. To refresh without reading the Mac library, fix the hook and run:

```sh
python3.12 scripts/sync_originals.py --target music-storage --apply --retry-refresh
```

This command runs the hook without opening the source directory or sending music. Installed files remain available after a refresh failure. If a transfer stops halfway, rerun with `--apply` to continue from the installed files. After an abrupt receiver termination, an administrator can remove any abandoned `.melo-sync-*` temporary file while sync is idle.

## Run the local tests

```sh
python3.12 -B -m unittest tests.test_sync_originals -v
```

The tests use a local SSH substitute, temporary libraries, and a test hook.
