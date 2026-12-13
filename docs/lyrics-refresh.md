# 自动为新增音频检查歌词

在运行 Navidrome 的 Mac 上定期执行 [refresh_lyrics.py](../scripts/refresh_lyrics.py)。脚本会等音频稳定，同步 Melo 曲库，核对实际入库路径，再调用 `melo lyrics fetch`。你可以使用现有的 Melo 配置和 Navidrome 账号。

## 预览并启用

安装 Python 3.12、支持 `melo lyrics fetch` 和 `melo lyrics status` 的 Melo 版本，并确保运行环境的 `PATH` 包含 `ffprobe`。在仓库目录执行以下命令。把 `home` 和 `music_dir` 设为本机正在使用的曲库数据目录和音频目录。

```sh
home="$HOME/.melo-vault"
music_dir="$HOME/Music/Melo Vault"
melo_path="$(command -v melo)"
python3.12 scripts/refresh_lyrics.py --home "$home" --music-dir "$music_dir" --melo "$melo_path"
python3.12 scripts/refresh_lyrics.py --home "$home" --music-dir "$music_dir" --melo "$melo_path" --baseline
python3.12 scripts/refresh_lyrics.py --home "$home" --music-dir "$music_dir" --melo "$melo_path" --apply
```

- 预览仅打印本地检查结果。预览和 `--baseline` 都无需连接 Navidrome 或歌词源。
- `--baseline` 只运行一次。它把已稳定的现有音频记入清单。省略基线时，首次 `--apply` 记录音频版本，下一次开始检查稳定的现有音频。
- 音频须在连续两次应用扫描中保持同一版本，且修改时间和状态变更时间都超过 `--settle-seconds`。默认等待 60 秒。导入大文件时，可先复制到曲库外，复制完成后再移入。
- 曲库中看不到该路径、歌词源暂时出错或音频发生变化时，脚本会在后续运行重试。已有歌词和本轮未匹配均记为完成。清单无变化且没有待传输任务时，脚本无需调用 Melo。
- 自动任务只对已稳定且能匹配到当前曲库路径的新增或变更录音执行 `melo lyrics fetch`。单独运行抓取命令时，默认检查所有到期的录音。
- 请在 Navidrome 中为当前 Melo 播放器开启 **Report Real Path**。如果只返回虚拟路径，任务会让无法匹配的文件继续等待。
- `lyrics-refresh.json` 保存在 `--home` 下，并与当前音频目录的路径及目录身份绑定。更换音频目录或重建同一路径的目录时，先为新来源单独初始化。

## 交给 launchd 定时运行

在你自己的 LaunchAgent 中设置 `StartInterval` 为 `180`，并将应用命令拆成 `ProgramArguments` 数组。每个参数占一项。下例中的目录和可执行文件需要替换为绝对路径。launchd 不展开 shell 变量。

```xml
<key>ProgramArguments</key>
<array>
    <string>/absolute/path/to/python3.12</string>
    <string>/absolute/path/to/melo-vault/scripts/refresh_lyrics.py</string>
    <string>--home</string>
    <string>/absolute/path/to/melo-home</string>
    <string>--music-dir</string>
    <string>/absolute/path/to/music</string>
    <string>--melo</string>
    <string>/absolute/path/to/melo</string>
    <string>--apply</string>
</array>
<key>StartInterval</key>
<integer>180</integer>
```

在 LaunchAgent 的 `EnvironmentVariables` 中为 `PATH` 加入 `ffprobe` 所在目录及系统命令目录。可用 `StandardOutPath` 和 `StandardErrorPath` 保留运行状态及报错。单个子命令的默认超时为 1800 秒，可用 `--timeout` 调整。

## 可选同步到私有存储

在建立基线时添加 `--target music-storage`，并在启用远端传输的应用命令中传入同一参数。使用现有的非交互式 SSH 认证。先按[私有存储配置](sync-originals.md)部署接收端并用同步脚本预览。

新增音频完成本地处理后，脚本会调用同目录的 `sync_originals.py --apply`。同步脚本检查整个源目录，并按接收端的规则处理新增文件及冲突。传输失败时会保留待传输状态。你可以省略应用命令的 `--target` 来暂停远端传输，同时继续检查本地歌词。
