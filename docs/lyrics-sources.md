# 为本地曲库抓取歌词

在目录扫描和曲库同步完成后运行：

```sh
melo lyrics fetch --music-dir "$HOME/Music/Melo Vault" --limit 20
melo lyrics fetch --music-dir "$HOME/Music/Melo Vault" --limit 20 --apply
melo --json lyrics status --music-dir "$HOME/Music/Melo Vault"
```

默认音乐目录为 `~/Music/Melo Vault`。省略 `--limit` 会处理本轮所有待检查曲目。省略 `--apply` 会请求歌词源并报告匹配结果，跳过写入歌词和保存检查点。使用 `--verbose` 可在标准错误查看每首歌的曲库编号和处理状态。日志和 JSON 都省略歌词原文与文件路径。

## 自动检查新曲

把 `melo lyrics fetch --apply --limit 50` 放在已有曲库同步任务之后。Python 调用方也可以传入打开的曲库数据库和音乐目录，调用 `melo_vault.lyric_sources.scan(conn, music_dir, apply=True, limit=50)`。

使用 `--recording` 可限定需要检查的 Navidrome 录音键，支持重复传入。自动任务按相对路径摘要确认新增录音，只对这些录音查询歌词。

每次运行都扫描当前曲库记录，并优先处理没有检查点的新曲。发现已有旁挂歌词或通过 `ffprobe` 检测到内嵌歌词时，跳过公开歌词源。请确保 `ffprobe` 在 `PATH` 中。获取程序只接受音乐目录内的普通音频文件。目录和文件路径中的符号链接会使该曲目跳过。

`--apply` 会逐首保存结果。无匹配的曲目一天后可重试，本地或来源故障通常 15 分钟后可重试。更换音频文件或修改曲库元数据后，可自动重新检查。使用 `--retry` 跳过单曲等待时间。公开源要求的限流等待时间仍生效。`lyrics status` 读取本地文件和检查点，可以在断网时运行。

## 选择歌词源

`--source auto` 先查 AMLL，再查 LRCLIB。用 `--source amll` 或 `--source lrclib` 可指定单一来源。

- AMLL 在本地按歌名和歌手匹配公开元数据索引。曲库中 QQ 关联的歌名、歌手和专辑一致时，使用 QQ MID 优先找到相符的投稿。没有可核对的 MID 时，要求专辑一致、候选录音唯一、TTML 声明时长与本地相差至多 2 秒。部分逐字文件只标到末字结束。若时间轴与末字结束时间一致，可允许最多 10% 且不超过 20 秒的尾奏，有精确 QQ MID 时最多允许 25 秒。输出保留 TTML 原有时间轴。可用 `--amll-index /path/to/raw-lyrics-index.jsonl` 读取已有索引文件，命中的 TTML 仍从 AMLL 下载。[AMLL 仓库](https://github.com/amll-dev/amll-ttml-db) · [元数据索引](https://raw.githubusercontent.com/amll-dev/amll-ttml-db/refs/heads/main/metadata/raw-lyrics-index.jsonl)
- LRCLIB 接收歌名与歌手查询。命中记录的歌手、歌名、已知专辑须兼容，时长相差至多 2 秒。多条兼容记录会进入未匹配状态。优先写入有效的同步歌词，也可把纯文本写入同名 `.lrc`。[LRCLIB API](https://lrclib.net/docs)

歌词用同一目录内的临时文件发布。已有同名 `.ttml`、`.elrc` 或 `.lrc` 时跳过。每个已写入文件的检查点包含来源、公开记录编号、匹配依据、歌词格式和 SHA-256。音频及其标签保持原样。
