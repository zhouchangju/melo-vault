# Melo Vault 选歌规则

`mix` 从本地曲库选歌。结果按推荐顺序列出曲目、可用状态和推荐依据。加全局 `--json` 可读取实际采用的 `spec`、`items` 和 `warnings`。预览只读。

```sh
melo mix '从「TOEFL进行曲」挑出我喜欢、但没放进「OMSCS」的歌'
melo mix '从以前的「我能唱的歌」只挑我喜欢的'
melo mix '准备 OMSCS，参考以前备考托福时收藏的歌，避开最近7天听过的'
melo mix '来半小时适合写代码的纯音乐' --playable --save 写代码
melo --json mix '来五首适合跑步的歌'
melo mix '重温旧收藏'
melo mix '探索几首没怎么听过的歌'
```

## 中文请求

`从「歌单」` 表示当前归属，`从以前的「歌单」` 表示曾经归属。用 `且在「歌单」` 追加交集，用 `没放进「歌单」` 排除当前归属。用 `参考以前的「歌单」` 为历史成员加权。托福备考说法只在历史名称能唯一对应一个歌单时自动解析。重名或无法确定歌单时，用 `melo lists --history` 查找歌单 ID，再提交规则中的 `id:ID`。

用 `《歌名》` 匹配完整歌名，保留现场版等版本标记。可以继续加 `专辑「专辑名」`、`歌手「歌手名」`、`流派「流派名」` 和 `标签「标签名」`。前置 `排除` 可排除该值。可指定首数、时长或最近 N 天。支持写代码、专注、学习、放松、睡前、运动、安静、伤感、开心和通勤等场景。遇到无法解析的条件时，命令返回错误。调用者可以直接提交 JSON 规则。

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
| `liked_only` | 布尔值。读取最新 QQ 喜欢归属、Navidrome 星标或全局 `like`。 |
| `playable_only` | 布尔值。要求已关联可用音源。 |
| `instrumental_only` | 布尔值。要求器乐或纯音乐类流派或手工标签。 |
| `limit` | 1 至 1000 的整数，默认 20。 |
| `scene` | 场景名。可以用已支持的中英文名称，也可以用自定义场景。 |
| `exclude_recent_days` | 0 至 36500 的整数。排除有记录且在指定天数内播放或被监听的曲目。缺少时间的候选会带提示。 |
| `target_minutes` | 大于 0 且不超过 1440 的分钟数。选歌时优先放入仍能满足目标时长的曲目。接近目标时可略微超过。缺少时长的曲目会跳过并计入提示。 |
| `mode` | `balanced` 为默认。还可用 `favorites`、`discover` 和 `old`。 |
| `seed` | 可选文本。固定同一批曲目的轮换顺序。探索和重温默认使用 UTC 日期。 |

```json
{
  "include_history": ["TOEFL进行曲"],
  "exclude_current": ["OMSCS"],
  "liked_only": true,
  "exclude_recent_days": 7,
  "target_minutes": 30,
  "playable_only": true,
  "scene": "study",
  "limit": 12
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
melo annotate qq:DEMO --tag 器乐 --tag 氛围 --note '纯器乐版本'
```

无 `--scene` 的反馈适用于所有场景。指定场景后，反馈只适用于该场景。 `like` 和 `dislike` 更新偏好。 `fit` 和 `avoid` 更新适配。 `snooze` 暂时排除，默认 14 天。 `skip` 暂时降低推荐顺序，默认 2 天。可用 `--days` 设置到期时间。 `reset` 清除该曲目在所选范围的反馈。标注独立保存，结果保留标签、备注、场景、原始曲目键和记录时间。

排序读取现在的喜欢归属、星标和评分，也参考已明确选择的曲目有哪些歌手、流派和标签。场景内的 `fit` 可以提高同场景相似候选的排序。历史歌单名称及流派只能提供场景线索。未确定的适配会标为未知。歌名和专辑名用于匹配版本。纯音乐筛选依据曲库流派或手工标签。

推荐会分散连续出现的歌手。探索更关注少听或者缺少播放记录的曲目。重温优先较早的 QQ 收藏。读取 Navidrome 和可用的监听信号时取较大的播放计数，使用最新时间。近期早停只短期降序。

Python 入口见 [integration.md](integration.md)。其中 `MixSpec` 由 `melo_vault.mix_spec` 校验。生成和保存均接受上表的 JSON 字典，名称通过 `mixes.names(conn)` 读取。手工标签可以调用 `mixes.annotate(conn, key, tags=[…], scene="", note="")` 记录。
