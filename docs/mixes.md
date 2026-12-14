# Melo Vault 选歌规则

`mix` 从本地曲库选歌。结果按推荐顺序列出曲目、可用状态和推荐依据。加全局 `--json` 可读取实际采用的 `spec`、`items` 和 `warnings`。预览只读。

```sh
melo mix '从「TOEFL进行曲」挑出我喜欢、但没放进「OMSCS」的歌'
melo mix '从以前的「我能唱的歌」只挑我喜欢的'
melo --json mix '帮我选一些适合准备 OMSCS 的歌，参考以前托福备考时的收藏，尽量避开最近听过的'
melo mix '给我一些我自己可以唱的歌'
melo mix '帮我找一首周杰伦的歌'
melo mix '播放我喜欢的歌'
melo mix '最近一个月没听过的老歌'
melo mix '给我一份适合工作时听的歌单'
melo mix '今天想听点什么'
melo mix '来点轻松的歌，不要伤感'
melo mix '我想听放松的纯音乐'
melo mix '给我来几首适合下班路上听的，不要伤感'
melo mix '只听能播放的歌'
melo mix '换一批' --save 这批歌
melo mix '来半小时适合写代码的纯音乐' --playable --save 写代码
melo mix '给我生成一个两小时的编程歌单，尽量少人声，前半段提神，后半段平稳'
melo mix '给我来一些适合晚上开车的歌'
melo mix '找一些 2000 年前后的华语歌曲，适合晚上开车，旋律熟悉，别太伤感'
melo mix '下班路上听，轻一点'
melo mix '随便听听'
melo mix '看看经典老歌'
melo --json mix '来五首适合跑步的歌'
melo mix '重温旧收藏'
melo mix '探索几首没怎么听过的歌'
```

## 中文请求

`从「歌单」` 优先选当前同名歌单。名称只出现在历史里时改用历史归属，结果的 `include_history` 和曲目依据会显示这一选择。`从当前的「歌单」`、`且在「歌单」` 和 `没放进「歌单」` 始终检查当前归属。`从以前的「歌单」` 检查曾经的归属。如果同名歌单换过 ID，一张旧歌单在其他同名歌单首次出现前已经退出，历史请求选那张旧歌单。出现重叠或多张旧歌单时，用 `melo lists --history` 核对，再用 `「id:ID」` 指定。`参考以前的「歌单」` 为历史成员加权。

可以直接输入曲库里的完整歌手名、歌名或歌单名。跨类型重名时，用 `《歌名》`、`歌手「歌手名」` 或 `从「歌单名」` 指定。点歌请求中，歌手只与已退出的歌单同名时，按歌手选曲。也可以说 `从「歌单名」的歌单里选三首`。完整歌名保留现场版等版本标记。还可以指定 `专辑「专辑名」`、`流派「流派名」`、`标签「标签名」` 或 `分类「分类名」`。前置 `排除` 可排除该值。`几首` 表示最多五首。支持写代码、专注、学习、放松、睡前、运动、安静、伤感、开心、通勤和晚上开车等场景。无法解析的条件会报错。

把歌手名、场景、数量和排除条件放在同一句里。用逗号分隔条件。点歌时可以直接说 `周杰伦的歌`。选歌预览也接受 `播放` 和 `只听`。仅当前可播放的曲目用 `只听能播放的歌` 筛选。

`来点轻松的歌`、`来点放松的歌`、`想听点轻松的` 和 `放点轻松的音乐` 都按放松场景排序。`来几首轻松的歌` 最多返回五首。`我想听放松的纯音乐` 还要求曲目有器乐依据。

`最近听过` 在排除条件里默认回看 7 天，实际窗口见 JSON 的 `exclude_recent_days`。周按 7 天、月按 30 天、年按 365 天折算。`半年` 按 180 天折算。没有播放时间的曲目仍可入选，结果会提示证据不足。`老歌` 优先参考较早的 QQ 收藏。

`工作时听` 使用专注场景。`我自己可以唱的歌` 参考跟唱标注和 QQ 歌单名称，可用于找练唱候选。曲库没有个人音域或演唱难度数据。`不要伤感` 和 `别太伤感` 会排除已有伤感类标签的曲目。缺少情绪标签的曲目仍可入选。

`华语歌曲` 按曲库的华语分类筛选。`旋律熟悉` 给有播放记录或喜欢状态的曲目加分。曲库无法直接判断旋律熟悉度。

`2000 年` 只选该年。`1999 年到 2002 年` 包含两个端点。`2000 年前后` 取前后各两年，即 1998 至 2002 年。`90 年代` 取 1990 至 1999 年，`2000 年代` 取 2000 至 2009 年。两位数年代沿用分类规则，例如 `00 年代` 表示 2000 至 2009 年，`30 年代` 表示 1930 至 1939 年。

年代筛选读取 Navidrome 的曲目年份标签。已有曲库运行 `melo nav sync` 后即可读取这些标签。缺少年份的曲目会跳过，结果会提示缺失数量。整个曲库都缺少年份时，命令会提示改用已知歌单或 `分类「标签」`。例如 `分类「2000年」` 按分类依据匹配。QQ 快照日期、歌单名称和曲名不会填入曲目年份。`mix` 和 `context` 的 JSON 用 `year` 返回曲目年份，未知时为 `null`。

`换一批` 每次生成新的随机种子。`--save` 会保存本次种子，在曲库、偏好、播放证据和评估时间相同的情况下，重新运行可重现排序。

`纯音乐` 要求曲库流派或手工标签有器乐依据。`尽量少人声` 和 `轻一点` 分别按少人声和平稳的线索调整排序。证据未知的曲目仍可入选。指定总时长和前后半段的能量偏好后，按曲目开始时的累计时长决定适用的偏好。曲库线索不足或已知时长达不到目标时，结果给出提示。

## JSON 规则

把 JSON 对象写入本地文件，再运行 `melo --json mix --spec RULES.json`。Codex 可以直接生成该对象。文件接受以下字段。

| 字段 | 规则 |
| --- | --- |
| `include_current`, `include_history` | QQ 歌单名称或 `id:ID` 的数组。每个指定歌单都必须匹配。 |
| `exclude_current`, `exclude_history` | QQ 歌单名称或 `id:ID` 的数组。匹配任意指定归属即排除。 |
| `prefer_history` | 历史 QQ 歌单名称或 `id:ID` 的数组。历史成员得到加权。 |
| `keys` | 曲目键数组。支持 `qq:MID`、`nav:…` 和 QQ MID。匹配任意键即可。 |
| `titles`, `albums`, `artists`, `genres`, `tags` | 精确文本数组。每个非空字段匹配至少一个值。曲库流派与手工标签各有自己的字段。 |
| `exclude_titles`, `exclude_albums`, `exclude_artists`, `exclude_genres`, `exclude_tags` | 匹配任意值即排除。 |
| `labels`, `exclude_labels` | 精确匹配 [分类依据](organize.md#分类)的标签。包含规则匹配任意给定标签，排除规则命中任意给定标签即排除。手工分类按全局及当前场景读取。 |
| `liked_only` | 布尔值。读取最新 QQ 喜欢归属、Navidrome 星标或全局 `like`。 |
| `playable_only` | 布尔值。要求已关联可用音源。 |
| `instrumental_only` | 布尔值。要求器乐或纯音乐类流派或手工标签。 |
| `prefer_less_vocals` | 布尔值。按少人声的线索调整排序。 |
| `prefer_steady` | 布尔值。按平稳的线索调整排序。 |
| `prefer_familiar` | 布尔值。按播放记录和喜欢状态为熟悉感加权。 |
| `energy_sequence` | 前后半段的两个排序偏好，每项为 `energizing` 或 `steady`。需要 `target_minutes`。 |
| `limit` | 1 至 1000 的整数。未指定时长时默认 20，指定时长后默认最多 1000。 |
| `scene` | 场景名。可以用已支持的中英文名称，也可以用自定义场景。 |
| `year_from`, `year_to` | 1 至 9999 的整数或 `null`。可只设一端。两端都设时，起始年份不得晚于结束年份。筛选包含端点，年份未知的曲目跳过。 |
| `exclude_recent_days` | 0 至 36500 的整数。排除有记录且在指定天数内播放或被监听的曲目。缺少时间的候选会带提示。 |
| `target_minutes` | 大于 0 且不超过 1440 的分钟数。选歌时优先放入仍能满足目标时长的曲目。接近目标时可略微超过。缺少时长的曲目会跳过并计入提示。 |
| `mode` | `balanced` 为默认。还可用 `favorites`、`discover`、`old` 和 `random`。 |
| `seed` | 可选文本。固定同一批曲目的轮换顺序。普通探索、重温和随机默认使用 UTC 日期。`换一批` 会生成种子。 |

```json
{
  "scene": "coding",
  "target_minutes": 120,
  "prefer_less_vocals": true,
  "energy_sequence": ["energizing", "steady"]
}
```

`mix --save NAME` 保存规则，同名保存更新规则。歌单引用保存为稳定 ID。

```sh
melo mixes list
melo mixes show 写代码
melo mixes run 写代码
melo mix --name 写代码 --limit 10 --playable
```

每次运行读取当时的目录、歌单归属、播放记录和偏好。CLI 的筛选覆盖只用于本次运行，带 `--save` 时也会保存。缺音源的 QQ 曲目仍可保留在预览中。

## 推荐依据和反馈

```sh
melo feedback qq:DEMO like
melo feedback qq:DEMO fit --scene 写代码 --note '适合结对编程'
melo feedback qq:DEMO avoid --scene 睡前
melo feedback qq:DEMO snooze --days 7
melo feedback qq:DEMO reset --scene 睡前
melo feedback qq:DEMO fit --scene less_vocals
melo feedback qq:DEMO avoid --scene energizing
melo annotate qq:DEMO --tag 器乐 --tag 氛围 --note '纯器乐版本'
melo annotations qq:DEMO
melo annotate qq:DEMO --disable 1
melo annotate qq:DEMO --enable 1
```

无 `--scene` 的反馈适用于所有场景。指定场景后，反馈只适用于该场景。`like` 和 `dislike` 更新偏好。`fit` 和 `avoid` 更新适配。用 `less_vocals`、`energizing` 或 `steady` 记录相应排序偏好的反馈。`snooze` 暂时排除，默认 14 天。`skip` 暂时降低推荐顺序，默认 2 天。可用 `--days` 设置到期时间。`reset` 清除该曲目在所选范围的反馈。

用 `annotations` 查标注编号。停用标注后，选歌会忽略它。重新启用时，原标签、备注、场景、曲目键和时间都可以恢复使用。

排序参考当前喜欢归属、星标、评分，以及其他偏好曲目的歌手、流派和标签。场景内的 `fit` 可以提高同场景相似候选的排序。场景线索不足时，结果标明未知。推荐会分散重复歌手。探索更关注少听或缺少播放记录的曲目。重温偏向较早的 QQ 收藏，收藏时间来自快照。

播放量取 Navidrome、插件和播放器会话的最大在线播放计数，再加上离线播放次数。最近播放时间取三个来源中的最新记录。推荐理由会列出用到的会话信号。

- 重播、回退和多次打开歌词会加分。至少有两次会话且平均完播率达到 85% 时也会加分。探索和重温模式只使用四分之一的投入度加分。
- 主动快速切歌会降序，惩罚在 14 天内衰减。单纯暂停或退出不计为主动快速切歌。插件的早停信号有自己的衰减。
- 同一场景至少有两次达到播放统计门槛的会话时，曲目获得场景加分。手工 `avoid` 和 `dislike` 仍优先排除曲目。
- 至少有三次播放带时段记录，且当前时段占至少两次及总量一半时，曲目获得时段加分。随机模式跳过时段加分。

个人收藏夹名称沿用 QQ 歌单的分类词汇。把曲目加入「粤语」可提供语言分类依据，加入「写代码」可提供活动分类和场景依据。用 `melo classify` 查看来源为 `collection` 的分类。用 `melo --json context` 读取每首曲目的收藏夹名称、反馈变更次数和会话汇总。

生成和保存均接受上表的 JSON 字典。用 `mixes.annotate(conn, key, tags=[…], scene="", note="")` 保存标签，`mixes.annotations(conn, key)` 读取编号，`mixes.set_annotation_enabled(conn, key, annotation_id, enabled=False)` 停用标注。其他 Python 入口见 [integration.md](integration.md)。

## 反馈历史

`mixes.feedback_history(conn, key=None, server_key=None, limit=100)` 按时间倒序读取指定账号的反馈变更，包括曲目标识、场景、动作、启用状态、备注、记录时间和可选的到期时间。`mixes.feedback_history_counts(conn, server_key=None)` 统计同一账号内各曲目的变更次数。省略账号时读取本地记录，升级前的无账号记录也保留在本地。未改变状态的请求不追加记录。
