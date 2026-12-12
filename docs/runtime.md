# 在 Mac 上运行 Melo

使用已安装的 `melo`，或在源码目录运行 `python3.12 -m melo_vault`。数据目录默认是 `~/.melo-vault`。可以设置 `MELO_HOME`，或在子命令前用 `melo --home PATH` 指定目录。

## 重启后开始听

登录 Mac 图形会话后运行 `melo up --open`。命令按需启动 Navidrome，用本机播放器账号验证连接，再启动接力服务。接力页就绪后会打开 `http://127.0.0.1:4534`。只需启动服务时运行 `melo up`。

- `melo doctor` 检查两个服务、私有配置和本机响应。`melo --json doctor` 的 `ok` 表示两个服务均已就绪。
- `melo down` 核对本地配置和已加载任务的身份，随后卸载接力服务与 Navidrome。
- `melo server status`、`start`、`stop`、`restart` 单独管理 Navidrome。其本机控制台为 `http://127.0.0.1:4533`。

两个 LaunchAgent 配置都保存在 `runtime/`，由命令按需加载。接力服务使用运行 `melo` 的 Python 路径，包含可编辑安装所用的虚拟环境。启动失败时，可以在 Mac 上查看 `runtime/log/navidrome.log` 和 `runtime/log/relay.log`。

## 首次配置

1. 下载适用于 Apple Silicon 的 Navidrome 归档。校验后解压。[Navidrome v0.65.0 发布文件](https://github.com/navidrome/navidrome/releases/expanded_assets/v0.65.0)

   ```sh
   printf '%s\n' 'f3a4adaa00c983876dff05eca9565a2cf603d067a80d8d5f01fe96af269c8243  navidrome_0.65.0_darwin_arm64.tar.gz' |
     shasum -a 256 -c && tar -xzf navidrome_0.65.0_darwin_arm64.tar.gz
   ```

2. 指定 Navidrome 程序和音乐目录，配置本机服务。

   ```sh
   export MELO_HOME="$HOME/.melo-vault"
   mkdir -p "$HOME/Music/Melo Vault"
   melo server setup --binary "$PWD/navidrome" --music "$HOME/Music/Melo Vault"
   melo server start
   ```

   `setup` 创建 `navidrome.json`、私有运行目录和独立随机的 `listener.password`。接力口令文件权限为 `0600`。旧安装缺少接力口令时，`melo up` 会补建。[Navidrome 配置参考](https://www.navidrome.org/docs/usage/configuration/options/)

3. 打开 `http://127.0.0.1:4533`，创建 Navidrome 管理员。将其口令保存到密码管理器。在 Navidrome 中创建普通用户 `melo`，使用单独的口令并授予曲库访问权限。

4. 在交互式终端保存普通用户 `melo` 的口令。输入时隐藏口令，文件已存在时命令会退出。

   ```sh
   python3.12 - <<'PYCODE'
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
   PYCODE
   ```

5. 运行 `melo up --open`。用 `melo connect --relay --copy-password` 复制听众口令，再粘贴到接力页登录。

6. 运行 `melo nav sync` 后，如果需要用本机文件分析音频，在 Navidrome 管理员的播放器设置里，仅为普通用户的 `melo-vault` 播放器启用 **Report Real Path**。再运行 `melo nav sync` 和 `melo analyze --music-dir "$HOME/Music/Melo Vault"`。默认虚拟目录可能改变文件名。本机分析期间请勿修改音源。播放器地址、用户和路径均应指向同一服务。

## 在其他设备上连接

已有 Tailscale 私网 TCP 转发时，在 `runtime/private.url` 填写 Navidrome 的私网地址，例如 `http://100.77.22.11:4533`。本机的两个服务都绑定回环地址。远端设备通过已有的端口转发连接。

| 用途 | 查看地址 | 复制口令 |
| --- | --- | --- |
| JellyBox 等客户端 | `melo connect` 显示播放器地址和用户名 `melo` | `melo connect --copy-password` |
| 浏览器接力 | `melo connect --relay` 显示本机地址和对应的 Tailscale `4534` 地址 | `melo connect --relay --copy-password` |

播放器口令保存在 `runtime/player.password`，听众口令保存在 `listener.password`。两个命令只将各自的口令写入剪贴板。

## Tailscale 私网转发

首次配置先用 `tailscale serve status` 确认 4533、4534 没有其他用途，也没有为这些端口启用公网转发。仅在这台 Mac 确实需要作为私人曲库时运行下面的命令。它们使用 [Tailscale Serve 的 TCP 转发](https://tailscale.com/docs/reference/tailscale-cli/serve)，只在同一私网上访问。此处的 HTTP 地址依赖 Tailscale 隧道，不应直接开放在公共网络上。

```sh
tailscale serve --bg --tcp=4533 tcp://127.0.0.1:4533
tailscale serve --bg --tcp=4534 tcp://127.0.0.1:4534
tailscale serve status
tailscale ip -4
```

把最后一条命令得到的 IPv4 地址和端口 4533 写到现有的 `~/.melo-vault/runtime/private.url`，文件只放一行带协议的服务器地址，不含登录信息。修改后运行 `melo down` 再运行 `melo up`，随后核对 `melo connect --relay`。

Mac 浏览器使用回环地址。手机需要登录同一 Tailscale 网络并能访问这两个端口。若 Mac 全局代理拦截私网地址，可优先用回环地址或已核实属于自己设备的 MagicDNS 短名连接 Navidrome。浏览器接力页按 Host 校验，请使用 `melo connect --relay` 给出的地址。

要停止私网访问，只关闭本项目配置的两条转发即可。停止应用不会删除 Tailscale 的独立配置。

```sh
tailscale serve --tcp=4534 off
tailscale serve --tcp=4533 off
```
