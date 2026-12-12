# Melo Vault 模块约定

个人库目录由 `--home`、`MELO_HOME` 或 `~/.melo-vault` 指定。目录 0700，数据文件 0600。使用 Python 3.12 标准库。主程序将解析后的绝对路径交给 `args.home`。每个命令模块导出 `register(subparsers)`。通过 `parser.set_defaults(handler=..., renderer=...)` 注册。handler(args, conn) 返回可序列化结果，renderer(result) 输出中文。可预期错误抛出仅包含安全说明的 ValueError，不打印凭证、完整 URL、路径或远端响应。各模块按需创建带前缀的独立表，在 db.transaction 中逐句执行，不修改 user_version，不隐式提交调用者事务。

## 数据流

1. catalog 导入历史，按稳定 key 标识版本，详情见 [catalog.md](catalog.md)。一个数据目录对应一个 QQ 账号和一个 Navidrome 服务、用户组合。所有监听数据仅绑定到该用户。曲目对象中的 path 不进入推荐、CLI 预览或日志。
2. navidrome.Client.from_home(home) 读取目录下的 navidrome.json。字段为 url、username、password_file，口令文件路径相对该目录。Client.server_key 是不含秘密的后端身份。Client.call(method, **params) 返回已校验 status 的 OpenSubsonic 内层字典。Client.stream(id, range_header=None) 返回可关闭的音频响应。navidrome.sync(conn, client) 读取完整目录并调用 catalog.sync_tracks。navidrome.publish(conn, client, name, keys, *, apply=False) 接受有序目录键，返回发布预览或核验后的结果。维护同名的专用私有歌单，只有本库创建的 ID 才能更新。
3. listening.ingest(conn, home, server_key, username) 导入采集插件的事件。listening.signals(conn, server_key) 返回以 nav_id 为键的字典。值包含 last_seen（UTC ISO 时间）、plays（计次）、early_stops（早停弱信号）、early_stop_times（最近三次早停时间）和 last_position_ms。不存在的信号没有负面含义。插件 ID melo-listening，文件位于 runtime/data/plugins/melo-listening/storage。从事件和后端计数取证时避免重复累加。
4. mixes.generate(conn, spec, *, now=None, tracks=None) 使用结构化字典，返回 spec、items、warnings。items 有序，每项包含 key、title、artists、album、nav_id、duration、playable、reasons 和 score。mixes.parse(conn, text, *, tracks=None) 解释自然语言。选歌和解析都可传入当前账号的曲目列表，用于在数量限制之前隔离不同账号的音源。mixes.save(conn, name, spec) 保存动态规则，mixes.load(conn, name) 取回规则。mixes.feedback(conn, key, action, *, scene='', note='', days=None) 记录显式偏好。首选动作 like、dislike、snooze、skip、fit、avoid、reset。推荐只读，预览不产生播放或偏好。
5. CLI 的一次日常刷新先导入新增快照，读取服务器曲目和事件，按保存的规则重算。只将确认有音源的项目送入歌单。保留缺文件的个人记忆与候选，拒绝空单覆盖和未经确认的冲突更新。任何 QQ 数据均只读。媒体由 Navidrome 提供，个人化规则和反馈由 Melo Vault 维护。
