# Melo Vault 自动分类与本地音频分析

命令使用 Python 3.12 或更高版本。将全局 `--home PATH` 和 `--json` 放在子命令前。分类读取现有本地曲库。音频分析和应用建议时写入同一个本地 SQLite 数据库。

## 分类

```sh
melo classify
melo --json classify --tag 粤语 --limit 10 --offset 0
melo --json classify --key qq:example
melo classify --unclassified
```

`--key` 接受现有的 `qq:MID` 和 `nav:…` 键。关联音源的 Navidrome 键可定位同一首 QQ 曲目。`--tag` 使用 Unicode 兼容归一化、大小写折叠和空白折叠后的完整标签。 `--limit` 默认为 20，范围为 1 至 100。 `--offset` 从 0 开始。筛选条件同时生效。

| JSON 字段 | 含义 |
| --- | --- |
| `total`、`classified`、`unclassified` | 全库曲目数、有任一标签依据的曲目数、无标签依据的曲目数。 |
| `groups` | 分组到归一化标签及其曲目数的映射。同一曲目在每个分组标签下只计一次。 |
| `matched`、`offset`、`next_offset` | 符合筛选条件的曲目数、当前偏移、下一页偏移。末页的下一页偏移为 `null`。 |
| `items` | 按稳定键分页的数组。每项包含 `key`、`title`、`artists`、`labels` 和 `audio`。 |
| `items[].labels[]` | 一条依据。包含 `tag`、`group`、`source`、`confidence` 和 `reason`。 |
| `items[].audio` | 与当前曲库路径关联的上次成功分析结果。没有可用缓存时为 `null`。 |

| `source` | `group` | 依据 |
| --- | --- | --- |
| `playlist_current` | `language`、`region`、`style`、`mood`、`theme`、`activity`、`era` | 最新 QQ 快照中的分类歌单归属。 |
| `playlist_history` | 同上 | 较早 QQ 快照中的分类歌单归属。 |
| `genre` | `style` | Navidrome 流派字段。按逗号、分号或斜杠拆分。 |
| `manual` | `manual` | 启用的手工标签。另含 `scene` 和 `annotation_id`。 |
| `ai` | `suggestion` | 已应用的 AI 建议及原理由。 |
| `audio` | `dynamics` | 本地音频片段的分段音量。 |

QQ 分类词汇位于 `melo_vault/organize.py`。分类识别精确名称及别名，去掉开头的 `AI·` 后按「与」「和」、中点、斜杠或竖线拆分复合名称。「欧美流行」会提取地域「欧美」和风格「流行」。歌单「1999年精选」提供收藏年代线索，字段仍表示歌单命名。歌单「轻声」提供情绪主题线索。喜欢、待整理、测试、日历日期等名称不会生成分类。未知名称保留在原歌单历史中。相同分类在同一时间范围合为一条依据，`playlists` 保留不同的原始歌单名。置信度描述来源匹配的确定性。

`context` 的 `items[].classification` 使用相同的依据结构，其中手工标签采用上下文指定的场景及全局标注。`context` 的 `tags` 仍只包含启用的手工标签。`items[].audio` 提供相同的缓存指标。分类歌单及 AI 场景建议可参与软排序。本地分段音量可作为平稳偏好的弱线索。音频分析只测量幅度，保留人声与情绪信息的未知状态。

用 `mix` 把分类保存成动态选歌规则。每次运行按当时的分类依据筛选曲库。

```sh
melo classify --tag 国风
melo mix '分类「国风」，排除分类「游戏」' --save 国风收藏
melo mixes run 国风收藏
```

`标签「器乐」` 仍筛选手工标注。`纯音乐` 仍要求曲库流派或手工标注提供器乐依据。

## 导入 AI 建议

```sh
melo suggestions import /path/to/suggestions.json
melo suggestions import /path/to/suggestions.json --apply
melo suggestions dismiss qq:example 通勤
```

```json
{
  "items": [
    {
      "key": "qq:example",
      "labels": [
        {"tag": "通勤", "confidence": 0.65, "reason": "曲目曾出现在通勤主题收藏中"}
      ]
    }
  ]
}
```

文件使用 UTF-8 JSON，最多 65,536 字节。根对象只接受 `items`，包含 1 至 250 项。每项只接受 `key` 和 `labels`，每首接受 1 至 12 个标签。每个标签只接受 `tag`、`confidence` 和 `reason`。曲目键、标签和理由分别最多 160、64、500 个可打印字符，去掉首尾空白后须非空。置信度须为大于 0 且不超过 1 的有限数值。保存时最高为 0.75。重复字段、重复标签、未知曲目键、同首曲目及其别名重复提交均会使整批验证失败。

导入默认预览。返回 `apply`、`tracks` 和预计或实际的 `changed`、`unchanged`、`dismissed` 标签数。应用后，同曲目同标签的新理由和置信度会更新已有建议。导入通过现有稳定键及关联别名查找旧建议。新增建议保存在提交的稳定键下，解除关联后仍随原键。手工标注由 `annotate` 管理。

`dismiss` 记录当前曲目及其关联别名上的撤回决定。返回规范曲目 `key`、输入 `tag` 和布尔值 `changed`。同一标签再次导入计入 `dismissed`。要修正错误理由，可以在撤回之前更新对应建议。要改用另一标签，可以撤回旧建议并提交新标签。

## 分析本地音频

```sh
melo analyze --music-dir /path/to/music
melo --json analyze --music-dir /path/to/music --key nav:example
melo analyze --music-dir /path/to/music --limit 10 --offset 10
```

需要支持 `fd` 协议的 ffmpeg。在 Navidrome 中为本机的 `melo-vault` 播放器设置 **Report Real Path** 后重新同步。路径解析优先使用音乐根目录下的精确相对路径或根目录内的绝对路径。跨设备路径可按唯一的最长路径后缀匹配。如果原路径带有上级目录，至少要同时匹配父目录和文件名，避免不同专辑的同名文件互相替代。回退扫描最多检查 100,000 个目录条目。拒绝符号链接、路径上溯和非普通文件。单个输入要求大于 0 字节且不超过 512 MiB。ffmpeg 读取已经安全打开的本地文件描述符。每首最多解码开头 180 秒，超时为 30 秒。原文件只读。

`analyze` 按稳定键分页。默认每批 20 首，单批上限为 100 首。默认范围为有 Navidrome 记录的曲目，也可以用 `--key` 选择一首。返回 `total`、`offset`、`next_offset` 和 `items`。每项含 `key` 和 `status`。状态为 `analyzed` 或 `unchanged` 时含 `metrics`。状态为 `unavailable` 或 `failed` 时含 `reason`。每首成功后独立保存，同一文件指纹和曲库路径的分析结果可复用。

指标以 ffmpeg 输出的 24 kHz、双声道、16 位 PCM 为准。

| 指标字段 | 含义 |
| --- | --- |
| `seconds` | 实际解码秒数。 |
| `rms_dbfs`、`peak_dbfs` | 样本均方根电平和样本峰值。单位为 dBFS，全静音为 `null`。 |
| `section_rms_dbfs` | 每个完整 10 秒分段的 RMS 电平。静音分段为 `null`。 |
| `section_spread_db` | 完整分段 RMS 的最大差。计算时在 −90 dBFS 处截断。完整分段少于两个时为 `null`。 |

分段差至少 12 dB 时显示「音量起伏」。差不超过 3 dB 且片段 RMS 至少 −55 dBFS 时显示「音量平稳」。两项均为置信度 0.65 的片段线索。曲库路径或可用状态变化时停止使用旧缓存。用 `analyze` 检查文件内容变化并更新成功分析的缓存。
