# Run Navidrome on a Mac

Use Python 3.12 and run `python3.12 -m melo_vault` from the repository, or use the installed `melo` command. Set `MELO_HOME` to select a library directory. The default is `~/.melo-vault`. An explicit `--home PATH` before the command takes precedence.

## Start an existing installation

Run these commands as the Mac user with the active graphical login session.

```sh
melo server status
melo server start
```

`start` bootstraps the private LaunchAgent when needed and starts it on demand. Open the local console at `http://127.0.0.1:4533`. `status` reports the LaunchAgent state. Use the console to verify the web server is ready.

`melo server stop` unloads the LaunchAgent. `melo server restart` restarts its process. To apply changes to the LaunchAgent plist, run `stop` and then `start`. If launchd reports an error, check `runtime/log/navidrome.log` locally. The CLI checks the registered plist path, binary, and arguments before controlling a loaded service.

## Install a new runtime

1. Download the official Apple Silicon release archive. From its download directory, verify the archive before extracting it. Use the [Navidrome v0.65.0 release assets](https://github.com/navidrome/navidrome/releases/expanded_assets/v0.65.0).

   ```sh
   printf '%s\n' 'f3a4adaa00c983876dff05eca9565a2cf603d067a80d8d5f01fe96af269c8243  navidrome_0.65.0_darwin_arm64.tar.gz' | shasum -a 256 -c
   ```

2. After you see `OK`, extract the archive and provision the runtime. Use the absolute path to the extracted executable and the directory with your music.

   ```sh
   tar -xzf navidrome_0.65.0_darwin_arm64.tar.gz
   export MELO_HOME="$HOME/.melo-vault"
   melo server setup --binary "$PWD/navidrome" --music "$HOME/Music"
   melo server start
   ```

   Setup refuses existing runtime or client configuration files. It creates `navidrome.json` and a private `runtime/` with the binary, loopback-only TOML, LaunchAgent plist, data directory, log, and local connection URL. The plist stays in the runtime directory. Its arguments are the absolute binary path, `--configfile`, and the absolute TOML path. The job runs on request in `gui/<uid>` and the CLI can load it again after a new login. For configuration keys, see the [Navidrome configuration reference](https://www.navidrome.org/docs/usage/configuration/options/).

3. Open `http://127.0.0.1:4533` and create the Navidrome owner account. Store the owner credential in your password manager. In the Navidrome user settings, create the standard user `melo` with a distinct password and grant it access to the music library.

4. From an interactive terminal, save the `melo` password to the private file used by Melo Vault. The prompt hides input and the destination must be new.

   ```sh
   python3.12 - <<'PY'
   import getpass
   import os
   from pathlib import Path

   path = Path(os.environ["MELO_HOME"]).expanduser() / "runtime/player.password"
   password = getpass.getpass("Navidrome melo password: ")
   if not password:
       raise SystemExit("Enter a password.")
   fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
   with os.fdopen(fd, "w", encoding="utf-8") as output:
       output.write(password + "\n")
   PY
   ```

## Connect a player

Run `melo connect` to show the private access address and the `melo` username. On an installation with a private Tailscale TCP forwarder, put its HTTP or HTTPS origin in `runtime/private.url`. Keep the Navidrome console bound to loopback. Use the origin shown by `connect` as the player's Subsonic server URL.

Run `melo connect --copy-password` to copy the playback password to the Mac clipboard for pasting into the player. The clipboard receives the content of `runtime/player.password`. Keep any existing `runtime/admin.password` for local owner use.
