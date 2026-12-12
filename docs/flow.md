# Melo Vault 日常刷新和选曲

`melo` 需要 Python 3.12 或更高版本。也可以在仓库根目录运行 `python3.12 -m melo_vault`。`--home PATH` 和 `--json` 放在子命令前。命令读取现有曲库目录，也可用 `MELO_HOME` 指定目录。首次连接 Navidrome 时按连接器文档配置。[Navidrome 连接器](navidrome.md)

## 命令

| 命令 | 行为 |
| --- | --- |
| `refresh [--qq-dir PATH] [--name NAME \| --all] [--apply]` | 导入可选 QQ 快照集。同步 Navidrome，再导入该服务和用户的监听事件。指定规则时生成歌单预览。 |
| `curate NAME [--text TEXT \| --spec PATH \| --selection PATH] [--apply]` | 从中文句式、JSON 规则或有序选曲清单生成离线预览。省略选曲来源时按同名已保存规则选歌。 |
| `context [--spec PATH] [--scene SCENE] [--offset N] [--limit N]` | 读取一批本地选曲依据。默认每批 30 首，上限 100 首。 |
| `history NAME [--limit N]` | 列出某歌单的已核验发布记录。默认最近 20 条，上限 100 条。 |
| `explain NAME [--revision N]` | 显示一次已核验发布的候选理由、跳过项和实际曲目顺序。默认最新记录。 |
| `feedback KEY ACTION [--scene SCENE]` | 保存用户对曲目的明确偏好或场景反馈。 |

## 刷新

`--qq-dir` 接受包含 `*/snapshot.json` 的现有目录。目录内的快照按采集时间归档，重复导入计入 `unchanged`。最新快照决定当前 QQ 归属，早期快照保留为历史。QQ 输入只读。[QQ 快照与曲库键](catalog.md)

`refresh` 会同步本地曲库和监听数据。带 `--name` 或 `--all` 时，按保存规则重新选歌。默认发布预览会检查 Navidrome 曲目和歌单。若任何刷新步骤失败，本次保留仍可生成的本地预览。带 `--apply` 时必须指定 `--name` 或 `--all`。各歌单分别完成检查和发布。

| JSON 字段 | 含义 |
| --- | --- |
| `status` | `complete` 表示已完成所请求阶段。出现失败、跳过候选或没有可发布的曲目时为 `partial`。 |
| `stages` | 各刷新阶段的状态为 `complete`、`failed` 或 `skipped`。QQ 导入与 Navidrome 同步附带计数。 |
| `playlists` | 逐份歌单报告。一次刷新可以核验部分歌单并保留有冲突的歌单。 |

## 选曲和证据

`context` 在无规则时按稳定键分页。传入 `--spec` 时按规则的结果顺序分页，规则中的 `limit` 仍限制候选总数。用响应里的 `next_offset` 读下一批。分页间曲库有变动时重新读取。选曲上下文包括歌手、专辑、曲长、可播放状态、评分、最近播放和监听信号。QQ 历史按歌单 ID 合并，保留历次观察到的名称。指定场景后，反馈和标签使用该场景及全局记录。没有证据的最近播放时间为 `null`。上下文省略后端曲目 ID、文件路径、连接配置和反馈备注。

`curate --text` 使用有限的中文选歌句式。`--spec` 读取相同的规则格式。Codex 可以另行从 `context` 结果选具体录音，再用 `--selection` 提交排序。[中文规则与反馈](mixes.md)

```json
{
  "items": [
    {"key": "qq:example-a", "reason": "从备考收藏开始"},
    {"key": "qq:example-b", "reason": "有同场景适配反馈，排在第二首"}
  ]
}
```

选曲文件必须是 JSON，最多 65536 个字符。根对象只接受 `items`。列表接受 1 至 1000 项，每项只接受已有曲库的稳定 `key` 和非空 `reason`。已关联的 Navidrome 键会转换成同一记录的 QQ 键。重复记录、外部键、重复 JSON 字段和注入的后端 ID 会导致命令失败。发布按选曲文件顺序保留可播放录音。

## 发布和历史

`curate` 默认只读本地数据。加 `--apply` 时，连接器校验同名冲突、可用音源和已管理歌单的状态。它只更新本库回执中记录的私有歌单。首次发布要求歌单名称可用。全无音源时保留远端歌单。发现手工编辑时保留改动。后端对相同录音的去重结果会出现在跳过项中。[发布回执与中断恢复](navidrome.md#interrupted-publication)

| JSON 字段 | 含义 |
| --- | --- |
| `items` | 候选按选曲顺序排列，包含理由和本地音源状态。 |
| `playable_count` | 通过本地音源判断的候选数量。 |
| `publication.count`、`publication.keys` | 纳入发布的数量与顺序。仅在 `verified` 时代表已回读的远端顺序。 |
| `publication.skipped` | 跳过的 `key` 和原因。原因可能是 `missing` 或 `duplicate`。 |
| `publication.state` | `local_preview` 为本地预览，`preview` 为发布预览，`verified` 为已回读核验，`no_playable` 为无音源，`failed` 为发布未完成。 |
| `revision` | 核验后保存的本地历史编号。重复提交相同候选、理由和核验结果时复用编号。 |

脚本应读取 JSON 中的 `status` 和各歌单的 `publication.state`。可汇报的部分完成会正常输出 JSON。参数、规则或选曲输入无效时，CLI 输出错误并返回非零状态。
