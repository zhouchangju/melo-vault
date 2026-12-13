# Melo Vault

Melo Vault 保存你的历次 QQ 音乐歌单，用场景和明确的个人反馈选歌。Navidrome 管理你自己提供的音频。伴听页支持原音质缓存、离线播放，以及手机和 Mac 之间的在线接力。JellyBox 也可以作为独立的原生客户端。

## 歌词与车载显示

播放时点唱片或当前歌词，进入[歌词页](docs/lyrics-player.md)。点某一行会跳到该句。**设备 → 歌词设置** 可选择逐字高亮、译文、单曲时间校准和车载歌词。车载模式默认关闭，开启后会将系统媒体标题改成当前歌词，实际车屏和锁屏表现取决于浏览器、手机和车机。

- [匹配并保存歌词](docs/lyrics-sources.md)与[自动检查新增歌曲](docs/lyrics-refresh.md)
- [本地人声分离和时间对齐](docs/lyrics-align.md)
- [歌词接口](docs/lyrics-api.md)、[同步原件和歌词](docs/sync-originals.md)及[离线播放](docs/offline.md)

## 已部署的 Mac

```sh
melo up --open
melo connect --relay --copy-password
```

第一条命令启动两个服务并打开[伴听页](http://127.0.0.1:4534/)。第二条把伴听口令放到剪贴板。登录页的帮助提供取口令的命令，在 Mac 的终端运行它，再把口令粘贴到页面里。

**曲库**里点歌名就能听。试着输入「来点轻松的歌，不要伤感」。点曲目旁的省略号可查看推荐理由和场景反馈。播放器上的心形记录全局喜欢，再点一次即可撤回。超过 100 首时，在列表底部翻页。「播放本页」只把当前页的歌曲放进队列，翻页本身不会切歌。

**歌单**里点一个名字就能打开保存的选歌规则。换一批、查看其他歌单和同步曲库都不会打断播放。**队列**保留实际播放顺序和位置。设备名和退出登录收在顶部的设备菜单里。页面跟随系统明暗外观和减少动态效果设置。

在手机上连接同一个 Tailscale 私网，用 `melo connect --relay` 显示的私网地址打开伴听页。播放过程中在另一台设备选择**接到这里**，原页面收到新的播放状态后暂停。请使用两台设备各自的浏览器，保持页面在线。系统冻结后台页面、设备休眠或断网时，旧设备可能延迟停止，只能从上一次上报的位置恢复。Mac 作为服务器需要保持唤醒。

使用 [JellyBox](https://jellybox.app/navidrome) 时，选择 Navidrome，运行 `melo connect --copy-password` 获得地址、用户名和播放器口令。播放器和伴听页的口令相互独立。JellyBox 内的接力由厂商的 [Link 服务](https://jellybox.app/continuity) 提供。伴听页的接力完全在你自己的服务和浏览器之间运行，两个系统各自保存播放队列。

`melo doctor` 检查本机运行状态。退出登录或重启电脑后运行 `melo up`。要关闭两项服务，运行 `melo down`。这些命令不设置定时任务，也不代为修改网络。

## 离线音乐与私网服务器

在本机回环地址或私网 HTTPS 页面打开设备菜单，选择 **离线音乐**。先开启 **允许此设备离线播放**，再选择保留当前歌曲、当前选歌结果或完整曲库。请在稳定 Wi-Fi 下下载，等页面提示完成后再断网。通过普通私网 IP 的 HTTP 页面仍可在线听歌。

首次使用或音频有变化时，在曲库所在主机按[原文件索引文档](docs/audio-index.md)更新校验信息。Mac 使用默认目录时可运行：

```sh
python3.12 -m melo_vault.audio_index --home "$HOME/.melo-vault" --music-dir "$HOME/Music/Melo Vault"
```

[离线使用说明](docs/offline.md) · [Linux 服务与私网切换](docs/hosting.md) · [增量同步原件](docs/sync-originals.md)

## 第一次安装

macOS 上使用 Python 3.12 或更高版本。从仓库根目录运行以下命令。代码和用户数据分开保存，移动可编辑安装的源目录后需要重新安装。

```sh
uv tool install --python 3.12 --editable .
melo init
melo import-qq "$HOME/.qqmusic-organizer/snapshots"
melo stats
```

没有 QQ 整理工具快照时跳过导入。导入只读快照文件，不需要 QQ 登录凭证。新设备请按[本机运行指南](docs/runtime.md)安装 Navidrome 并配置普通播放账号，再按[播放记录说明](docs/listening.md)安装插件。仅使用本地选歌时可以不安装这两个组件。

要在 Mac 的 Codex 中使用选曲技能，从仓库根目录创建本地链接。已有同名技能时请先核实其来源。

```sh
mkdir -p "$HOME/.codex/skills"
test -e "$HOME/.codex/skills/melo-vault" || ln -s "$PWD/skills/melo-vault" "$HOME/.codex/skills/melo-vault"
```

## 如何选歌

**在 Codex 里**，安装[个人音乐技能](skills/melo-vault/SKILL.md)后，用自然语言描述场景。技能按批读取本地曲目，让当前 Codex 根据具体版本排序和给出理由。复杂请求由当前会话处理。没有在服务端嵌入模型凭证。使用技能时选中的批次会进入当前模型的上下文，请按需要控制范围。

> $melo-vault 下班路上想听半小时，老歌开头，后半段轻一点。优先选能播放的版本，给我看看顺序和依据。

**在伴听页或终端里**，直接使用本地规则和偏好评分。中文输入支持歌单交集、排除、歌手、时长、场景、标签、文件标注的发行年份和近期收听窗口。规则不理解的条件会提示改写。需要精确表达时可使用 [JSON 规则](docs/mixes.md) 或让 Codex 编排。

```sh
melo lists --history
melo mix '下班路上听，轻一点'
melo mix '给我生成一个两小时的编程歌单，尽量少人声，前半段提神，后半段平稳' --save 写代码
melo mix '分类「国风」，排除分类「游戏」' --save 国风收藏
melo mixes run 写代码
melo classify --unclassified
```

在伴听页，先输入「给我一份适合工作时听的歌单」。如果有曲目缺少音源，点 **只选可播**，服务会在原条件内重新挑选。再输入「换一批」会沿用当前筛选条件，候选少时仍可能遇到相同的歌。点 **保存选歌规则** 可用新名字保存，下次打开会读取最新反馈。保存、重选和同步都不会替换正在播放的队列。

如果现在就想试听，可以输入「来点适合写代码的纯音乐」。也可以在终端用 `melo curate 写代码 --playable` 预览同名规则的可播版本。

收藏时间、是否喜欢和最近播放是不同的信息。历史歌单只证明当时的归属。没有时长的曲目不会被当作已满足时长目标。分类来自原歌单、流派、用户标注、已采用的 AI 建议或音频测量，输出保留来源。分享音乐前请检查备注和个人信息。

## 补齐歌曲和维护歌单

将可以独立播放的音乐文件放入配置的音乐目录。待 Navidrome 完成扫描后运行以下命令。

```sh
melo refresh
melo match report
melo analyze --music-dir "$HOME/Music/Melo Vault"
melo refresh --name 写代码
melo refresh --name 写代码 --apply
melo explain 写代码
```

- 歌名、歌手和专辑均吻合且候选唯一时自动匹配。其他版本用 [match 命令](docs/catalog.md)核实。QQ 快照只含元数据。未匹配曲目保留原来的个人记忆，伴听页可通过 QQ 链接打开对应详情。
- `refresh` 同步播放端的曲目、评分、收藏和本地监听记录。加 `--qq-dir` 可同时读取新的离线快照。保存的规则每次打开时重新计算。在 Navidrome 更新歌单需要 `--apply`，可用 `--all` 代替单一规则名。第一次先预览。
- 写入仅针对本库管理的普通私有歌单。空单、同名冲突、手工编辑或结果不明时保留已有内容。核验以 `publication.state` 和实际曲序为准。详情见[恢复与冲突处理](docs/navidrome.md)。
- 音频分析按需运行，读取本机音频的前 180 秒，测量音量与变化幅度。文件不上传。具体限制见[分类与分析](docs/organize.md)。

## 让下次更合适

在 `melo search` 或 `melo mix` 输出中找到曲目键。把下面的示例键替换为实际录音键。选歌时会自动导入已绑定账号的本地播放日志。最近 14 天内的早停只会暂时降低推荐分。场景内的偏好只影响对应场景。普通备注不会作为赞成票，暂时听腻可以设置期限。

```sh
melo feedback qq:EXAMPLE fit --scene 写代码
melo feedback qq:EXAMPLE avoid --scene 睡前
melo feedback qq:EXAMPLE snooze --days 7
melo feedback qq:EXAMPLE reset
melo listening stats
```

Navidrome 的播放计数按停止位置计算，可能受到快进影响。早停作为弱线索。JellyBox 离线播放记录不保证回补。用 `melo history 名称` 回顾已经发布的版本，用 [context、curate 和 explain](docs/flow.md) 处理自定义编排。

## 隐私和验证

默认数据根目录是 `~/.melo-vault`，路径可由 `--home` 或 `MELO_HOME` 指定。目录权限 0700，配置与凭证 0600。每个目录绑定一个 QQ 账号和一个 Navidrome 账号。终端的 `--json` 用于程序读取，放在子命令之前。导出的 JSON 包含个人歌单和收听信息。不要将真实快照、数据库、音频、导出文件或口令加入版本控制。

```sh
python3.12 -m unittest discover -v
python3.12 plugin/package.py
MELO_TEST_NAVIDROME="$HOME/.melo-vault/runtime/bin/navidrome" python3.12 -m unittest discover -v
```

完整测试需要 ffmpeg 和已构建的插件。浏览器联测另需 Python Playwright、Chromium 和 WebKit。加上 `MELO_TEST_BROWSER=1` 运行，必要时通过 `MELO_CHROMIUM` 指定浏览器可执行文件。测试会创建隔离的临时服务、合成音频和账号，不会使用个人歌单。详见[接口说明](docs/integration.md)和[接力协议](docs/relay.md)。

## 项目文档

- [文档索引与架构概览](docs/README.md)
- [变更日志 (CHANGELOG)](CHANGELOG.md)
- [贡献指南 (CONTRIBUTING)](CONTRIBUTING.md)
- [安全说明 (SECURITY)](SECURITY.md)
- [AI 协作约定 (AGENTS)](AGENTS.md)
