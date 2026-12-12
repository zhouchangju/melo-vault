# Melo Vault 选歌规则

`mix` 从本地曲库选歌。结果按推荐顺序列出曲目、可用状态和推荐依据。加全局 `--json` 可读取实际采用的 `spec`、`items` 和 `warnings`。预览只读。

```sh
melo mix '从「TOEFL进行曲」挑出我喜欢、但没放进「OMSCS」的歌'
melo mix '从以前的「我能唱的歌」只挑我喜欢的'
melo mix '准备 OMSCS，参考以前备考托福时收藏的歌，避开最近7天听过的'
melo mix '来半小时适合写代码的纯音乐' --playable --save 写代码
melo mix '给我生成一个两小时的编程歌单，尽量少人声，前半段提神，后半段平稳'
melo mix '给我来一些适合晚上开车的歌'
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
| `energy_sequence` | 前后半段的两个排序偏好，每项为 `energizing` 或 `steady`。需要 `target_minutes`。 |
| `limit` | 1 至 1000 的整数。未指定时长时默认 20，指定时长后默认最多 1000。 |
| `scene` | 场景名。可以用已支持的中英文名称，也可以用自定义场景。 |
| `exclude_recent_days` | 0 至 36500 的整数。排除有记录且在指定天数内播放或被监听的曲目。缺少时间的候选会带提示。 |
| `target_minutes` | 大于 0 且不超过 1440 的分钟数。选歌时优先放入仍能满足目标时长的曲目。接近目标时可略微超过。缺少时长的曲目会跳过并计入提示。 |
| `mode` | `balanced` 为默认。还可用 `favorites`、`discover`、`old` 和 `random`。 |
| `seed` | 可选文本。固定同一批曲目的轮换顺序。探索、重温和随机默认使用 UTC 日期。 |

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

排序参考当前喜欢归属、星标、评分，以及其他偏好曲目的歌手、流派和标签。场景内的 `fit` 可以提高同场景相似候选的排序。场景线索不足时，结果标明未知。推荐会分散重复歌手。探索更关注少听或缺少播放记录的曲目。重温偏向较早的 QQ 收藏，收藏时间来自快照。读取 Navidrome 和可用的监听信号时取较大的播放计数和最新时间。近期早停只短期降序。

生成和保存均接受上表的 JSON 字典。用 `mixes.annotate(conn, key, tags=[…], scene="", note="")` 保存标签，`mixes.annotations(conn, key)` 读取编号，`mixes.set_annotation_enabled(conn, key, annotation_id, enabled=False)` 停用标注。其他 Python 入口见 [integration.md](integration.md)。
