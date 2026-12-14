# 私网接力页的接口

伴听页负责在线接力和[本机离线播放](offline.md)。这个页面只在同一个用户的浏览器之间接力，让 Mac、iPhone、Android 能在没有 Link 账号的情况下继续听。它不控制 JellyBox 原生会话。离线队列只在当前设备播放，不会上报或接管在线会话。

## 入口与约束

服务只监听 127.0.0.1，默认 4534。Tailscale 私网入口从 `runtime/private.url` 读取。也可以按下文启用一个独立的 HTTPS 入口。不开 CORS。只提供白名单中的主页、脚本、样式、清单和图标。禁止外部字体、脚本、远端封面、内联事件与内联脚本。所有真实文本来自接口，按纯文本展示。不要将任何登录值写入地址、日志、浏览器本地存储或接口响应。

所有 API 均同源，路径以 /api/ 开头。POST 接收 application/json，要求 Origin 与当前允许的 Host 一致。登录使用普通听众口令，服务端校验文件并限制尝试次数。访问 API 的 401 表示需要登录。其他错误是有意义的 HTTP 状态和 {"error":"中文说明"}。不要把底层异常、用户路径或登录凭据返回给浏览器。API 使用 no-store。浏览器将通过完整性检查的原件保存在站点数据库中，主动退出时清除。使用 POST 约束写入，限制请求体。

登录会话保存在 SQLite 中，服务端不设有效期。同一主机和账号下，重启接力服务后可继续使用原会话。浏览器使用有效期为 400 天的 `HttpOnly`、`SameSite=Strict` Cookie，访问 `GET /api/home` 时续期。登出撤销当前会话。

会话仅对签发时的账号有效。服务端在登录和会话校验时读取 `listener.password`。文件更改、被替换、缺失或失去私有文件权限时，撤销原有会话。运行 `melo relay rotate-password` 可重新生成听众口令并撤销所有旧登录会话，随后在 Mac 上可用 `melo connect --relay --copy-password` 复制新口令。

### 启用独立的 HTTPS 入口

1. 为音乐子域名配置 DNS 和有效的 HTTPS 证书。在本机反向代理终止 TLS，将请求转发至 `http://127.0.0.1:4534`。保留原始 `Host` 和 `Origin`。接力服务直接校验 `Host`，忽略转发头里的主机名。
2. 在接力服务的数据目录创建 `runtime/public.url`。文件须归运行服务的用户所有，权限为 `0600`。只写一行，例如 `https://music.example.com`。可以显式写 `:443`，也可以带一个末尾 `/`。地址须使用 DNS 域名。
3. 重启接力服务，从 HTTPS 入口用听众口令登录。该入口使用 `Secure`、`HttpOnly`、`SameSite=Strict` 会话 Cookie。浏览器须在该入口单独登录。删除配置文件并重启可关闭入口。配置文件存在但无效时，服务拒绝启动。

## JSON 数据

所有成功响应直接返回下述对象。音乐条目至少含 key、title、artists 字符串数组、album、duration 秒、playable 布尔、reasons 字符串数组。可以补充 qq_mid、nav_id、score，禁止返回 path。交互同时适配空库、只有 QQ 元数据、部分补齐和已全部匹配的状态。

| 方法与路径 | 请求字段 | 成功响应 |
| --- | --- | --- |
| POST /api/login | password | {"ok":true} |
| POST /api/logout | {} | {"ok":true} |
| GET /api/home | 无 | {"tracks":整数,"playable":整数,"mixes":["歌单名"],"items":[可播放条目，最多 100 首]} |
| POST /api/mix | text、name、spec 三选一。传 playable_only=true 时按当前账号的可播曲目重选。limit 最高 100 且不突破规则上限。省略选歌条件并传 playable_only=true 可直接列出当前曲库的可播曲目，limit 默认 20，offset 默认 0 且须为非负整数 | items、warnings、scene、playable_count。直接列出可播曲目时另含偏移 offset、收录总数 tracks 和全部可播数 total，offset 大于或等于 total 时 items 为空。使用规则时另含解析后的 spec 和 can_rerank |
| POST /api/mixes/save | name、spec，使用上次预览返回的规则 | name、spec、mixes。仅保存本地规则，同名返回 409 |
| POST /api/preferences | keys 含最多 100 个当前曲库的曲目键。scene 是场景名或空字符串 | {"states":{"曲目键":{"global":["like"],"scene":["fit"]}}} |
| POST /api/feedback | key、action，可选 scene、days、note。动作 like、dislike、avoid、fit、snooze、reset。除 reset 外可传布尔值 enabled | 省略 enabled 时返回 {"ok":true}。传入时返回 {"ok":true,"removed":布尔值} |
| POST /api/sync | {} | 和 GET /api/home 一致。只同步 Navidrome 和本地事件，不修改远端歌单 |
| GET /api/cache-index | 无 | 当前账号的原音频大小、SHA-256 和曲目标识，见[索引说明](audio-index.md) |
| GET 或 HEAD /api/audio?key=... | 可播放的曲目 key。可带队列条目的 nav_id 来校验录音，支持单段 Range | 只传输同一后端的受控音频，支持 206、Content-Range、Content-Type、Content-Length、Accept-Ranges，处理 416 |
| GET /api/state | 无 | 当前会话对象 |
| POST /api/transport | 下方的播放动作 | 执行后的会话对象。播放记录上报失败时可附带 `reporting_warning`。陈旧操作返回 409 和 {"error":"播放已转移","state":会话对象} |

`POST /api/mix` 的 `text` 先按选歌规则和曲库中的精确名称解析。无效条件和同名歧义会返回规则错误。普通关键词按歌名、歌手和专辑搜索当前账号的完整曲库。关键词可以跨字段组合，例如 `王蓉 黄蓉`。搜索会统一全半角和大小写，并按空白和常见标点拆分关键词。以「不要」「排除」「别」等指令开头的短语会优先按选歌条件处理，若歌名恰好以这些词开头，可用书名号指定完整歌名。

搜索结果含 `kind: "search"`、`spec: null`、空 `scene` 和 `can_rerank: false`。可播放的录音优先，同一组内优先返回精确歌名。应用 `playable_only` 后，`total` 返回匹配总数，`items` 最多返回 `limit` 首，`playable_count` 统计返回条目中的可播数。搜索无结果时返回 HTTP 422 和 `{"error":"没找到匹配的歌曲"}`。

`/api/preferences` 仅返回当前有效的手动反馈动作。每个请求键都有 `global` 和 `scene` 数组。传空场景时，`scene` 数组为空。当前账号中关联到 QQ 曲目的 Navidrome 键仍可用于查询和修改反馈。批量查询包含曲库不可见的曲目键时，整个请求返回 404。

`enabled: true` 保留已生效的同一反馈及其备注和有效期。设置 `dislike` 会替换同一场景里的 `like`，`fit` 和 `avoid` 同样互斥。`enabled: false` 仅当这个动作当前生效时才撤回它，同时清理这首录音在同一场景下、同一类反馈的旧值，避免之前被覆盖的评价重新生效。`removed` 表示是否撤销成功。`reset` 清除指定场景内的手动反馈，空场景表示全局。

## 播放会话

会话对象示例

```json
{"epoch":0,"owner":"","label":"","index":0,"position_ms":0,"playing":false,"items":[],"repeat":"off","shuffle":false}
```

`GET /api/state` 和 `POST /api/transport` 支持请求头 `X-Melo-Queue`。首次读取或需要完整队列时传 `full`。成功响应包含 `items` 和 `queue_revision`。随后可传已收到的 `queue_revision`。只有当它与当前队列的 SHA-256 一致时，成功响应才省略 `items`。版本覆盖每个条目的全部字段，保留播放顺序和重复条目。

省略 `items` 时，客户端须用该请求携带的版本对应的队列补全响应。找不到对应队列时，重新读取 `GET /api/state` 并传 `full`。伴听页只在当前登录会话的内存中保留队列。省略请求头时沿用上面的完整响应格式。409 响应中的 `state` 总是完整格式。所有响应均使用 `Cache-Control: no-store`。

- 每个浏览器页面进入已登录状态时用 crypto.getRandomValues 生成新的 device 标识，支持非 HTTPS 的私网浏览器。重新登录后可通过 claim 接回原队列。`owner` 记录当前控制者的 device。label 是易读设备名。epoch 是递增的所有权版本。index 从 0 起，区分重复歌曲。
- 每次 POST /api/transport 必传 action、device、label、epoch。操作 load 另传 keys 数组、index、position_ms、playing、repeat 和 shuffle。服务端校验每首都可以播放，拒绝空单及越界索引，替换当前队列，授予发起方控制权并增加 epoch。keys 是实际播放顺序。随机模式下加载新队列时，伴听页还会传入打乱前的 source_order。两个数组的曲目及各自出现次数必须一致。
- claim 取得现有队列和进度，服务端增加 epoch 并将 playing 设置为 true。发起端在音频可用后定位至返回的位置，暂停旧页面。旧页面最多每两秒检查一次状态，若发现所有权或 epoch 变化，立即暂停并停止发出更新。旧请求无法夺回控制权。音频播放失败时通知服务端暂停，给出手动继续入口。浏览器或系统冻结、网络分区时不承诺瞬时暂停。
- update 只有当前 owner 与 epoch 一致才接受，另传 index、position_ms、playing、repeat、shuffle、seq。seq 在一次持有期内严格递增，从 1 开始，拒绝乱序覆盖。repeat 允许 off、one、all。暂停、跳转、切歌及 pagehide 及时保存。活跃播放定时更新进度。连接中断时，页面保留最新待提交的进度，重连核对 owner 和 epoch 后补交。播放转移、加载新队列或退出登录时丢弃旧进度。页面崩溃后恢复最近一次确认的位置。
- reorder 与 update 共用 owner、epoch 和 seq 校验，另传 keys、index、shuffle。当前索引及之前的曲目必须保持原顺序，后续曲目只允许换序，并保留重复曲目的次数。开启随机时服务端记住原顺序。关闭时伴听页传回当前队列，服务端按原顺序排列剩余曲目，接力后也可恢复。旧队列没有原顺序记录时沿用现有顺序。重排不会重启当前录音或重置播放进度。
- 关联 QQ 后，曲库只展示合并后的条目。原有 `nav:` 键仍指向同一 Navidrome 录音。队列保存录音的 nav_id，接力、播放更新和浏览器音频请求都会校验它。经 `nav_id_history` 确认同一录音换 ID 后，旧 ID 可继续请求音频，队列在下一次修改时更新 ID，并沿用当前播放记录。旧 ID 被其他录音复用或 QQ 键解绑、改绑时，原队列条目不可继续播放。
- 服务端先保存接力状态，再把播放、暂停和停止事件上报给 Navidrome。上报失败时，接口仍返回已保存的状态，并附带 `reporting_warning`。页面显示提示，播放可以继续。切换设备时沿用同一次播放记录。浏览器会话独立于 JellyBox 等应用的队列。
- 自然结束时先对原索引发送一次 `update`，其中 `ended=true`、`playing=false`，再切歌或重复播放。服务端向 Navidrome 报告本次播放已经停止。手动暂停不带结束标记。
