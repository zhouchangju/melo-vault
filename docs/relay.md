# 私网接力页的接口

JellyBox 负责日常播放和离线。这个页面只在同一个用户的浏览器之间接力，让 Mac、iPhone、Android 能在没有 Link 账号的情况下继续听。它不控制 JellyBox 原生会话。只提供选歌、场景反馈、队列和接力，不重复开发完整曲库客户端。

## 入口与约束

服务只监听 127.0.0.1，默认 4534。远端只用本机 Tailscale 私网转发，外部 Host 白名单来自 runtime/private.url 的主机名。不开 CORS。静态资源仅有 /、/app.css、/app.js 和同目录明确允许的图形。禁止外部字体、脚本、远端封面、内联事件与内联脚本。所有真实文本来自接口，按纯文本展示。不要将任何登录值写入地址、日志、浏览器本地存储或接口响应。

所有 API 均同源，路径以 /api/ 开头。POST 接收 application/json，要求 Origin 与当前允许的 Host 一致。登录使用普通听众口令，服务端校验文件、限速、颁发 HttpOnly SameSite=Strict 会话。登出撤销会话。访问 API 的 401 表示需要登录。其他错误是有意义的 HTTP 状态和 {"error":"中文说明"}。不要把底层异常、用户路径或登录凭据返回给浏览器。静态页和响应不缓存个人数据。使用 POST 约束写入，限制请求体。

服务端在登录和会话校验时读取 `listener.password`。口令文件更改、缺失或失去私有文件权限时，撤销原有会话。文件恢复后，用户须重新登录。

## JSON 数据

所有成功响应直接返回下述对象。音乐条目至少含 key、title、artists 字符串数组、album、duration 秒、playable 布尔、reasons 字符串数组。可以补充 qq_mid、nav_id、score，禁止返回 path。交互同时适配空库、只有 QQ 元数据、部分补齐和已全部匹配的状态。

| 方法与路径 | 请求字段 | 成功响应 |
| --- | --- | --- |
| POST /api/login | password | {"ok":true} |
| POST /api/logout | {} | {"ok":true} |
| GET /api/home | 无 | {"tracks":整数,"playable":整数,"mixes":["歌单名"],"items":[可播放条目，最多 40 首]} |
| POST /api/mix | text 或 name 二选一，或仅 playable_only=true 取所有可播放曲目。可选 limit（默认 20，最多 100）、playable_only | {"items":[条目],"warnings":[文本],"scene":"场景名"} |
| POST /api/feedback | key、action，可选 scene、days、note。动作 like、avoid、fit、snooze、reset | {"ok":true} |
| POST /api/sync | {} | 和 GET /api/home 一致。只同步 Navidrome 和本地事件，不修改远端歌单 |
| GET 或 HEAD /api/audio?key=... | 可播放的曲目 key。可带队列条目的 nav_id 来校验录音，支持单段 Range | 只传输同一后端的受控音频，支持 206、Content-Range、Content-Type、Content-Length、Accept-Ranges，处理 416 |
| GET /api/state | 无 | 当前会话对象 |
| POST /api/transport | 下方的播放动作 | 执行后的会话对象。陈旧操作返回 409 和 {"error":"播放已转移","state":会话对象} |

## 播放会话

会话对象示例

```json
{"epoch":0,"owner":"","label":"","index":0,"position_ms":0,"playing":false,"items":[],"repeat":"off","shuffle":false}
```

- 每个浏览器页面进入已登录状态时用 crypto.getRandomValues 生成新的 device 标识，支持非 HTTPS 的私网浏览器。重新登录后可通过 claim 接回原队列。`owner` 记录当前控制者的 device。label 是易读设备名。epoch 是递增的所有权版本。index 从 0 起，区分重复歌曲。
- 每次 POST /api/transport 必传 action、device、label、epoch。操作 load 另传 keys 数组、index、position_ms、playing、repeat 和 shuffle。服务端校验每首都可以播放，拒绝空单及越界索引，替换当前队列，授予发起方控制权并增加 epoch。keys 是实际播放顺序，包括已随机排列的顺序。
- claim 取得现有队列和进度，服务端增加 epoch 并将 playing 设置为 true。发起端在音频可用后定位至返回的位置，暂停旧页面。旧页面最多每两秒检查一次状态，若发现所有权或 epoch 变化，立即暂停并停止发出更新。旧请求无法夺回控制权。音频播放失败时通知服务端暂停，给出手动继续入口。浏览器或系统冻结、网络分区时不承诺瞬时暂停。
- update 只有当前 owner 与 epoch 一致才接受，另传 index、position_ms、playing、repeat、shuffle、seq。seq 在一次持有期内严格递增，从 1 开始，拒绝乱序覆盖。repeat 允许 off、one、all。空闲时不发送进度。暂停、跳转、切歌及 pagehide 及时保存。活跃播放定时更新进度，列表和位置持久化。页面崩溃后恢复最近一次确认的位置，不在无人播放时向前累加。
- reorder 与 update 共用 owner、epoch 和 seq 校验，另传 keys、index、shuffle。当前索引及之前的曲目必须保持原顺序，后续曲目只允许换序，并保留重复曲目的次数。服务端沿用当前录音的上报记录。
- 关联 QQ 后，曲库只展示合并后的条目。原有 `nav:` 键仍指向同一 Navidrome 录音。队列保存录音的 nav_id，接力、播放更新和浏览器音频请求都会校验它。若 QQ 键已解绑或改绑到另一录音，原队列条目不可继续播放。
- 服务端把浏览器的事件按播放、暂停、停止路径上报给 Navidrome。切换设备时忽略重复计次。浏览器会话和服务端共享歌单分开，不覆盖 JellyBox 或其他应用维护的队列。
- 自然结束时先对原索引发送一次 `update`，其中 `ended=true`、`playing=false`，再切歌或重复播放。服务端向 Navidrome 报告本次播放已经停止。手动暂停不带结束标记。
