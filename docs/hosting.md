# 原音质曲库与私网访问

## 哪台机器负责什么

- Mac 保留原始音乐和迁移时的本地数据库。在云端接管前，继续使用本机伴听页。
- 云端 Linux 主机保存可逐字节校验的原始音频。Navidrome 和 Melo Vault 在同一台主机上使用本机回环通信。切换后，所有设备都用同一个 HTTPS 网址，喜欢、歌单规则和队列写入云端数据库。
- 每台设备独立管理音频缓存。换浏览器、浏览器配置文件或访问地址后，原来的离线副本可能不可用。服务器无需为不同设备保存不同音质的副本。

## 已部署服务的结构

| 项目 | 路径或入口 |
|---|---|
| 原文件 | `/srv/melo-vault/music`，服务用户只读 |
| 程序 | `/opt/melo-vault/current`，指向当前发布目录 |
| 独立 Python | `/opt/melo-vault/python/bin/python3.12` |
| 数据目录 | `/var/lib/melo-vault`，仅 `melovault` 可访问 |
| Melo Vault | `catalog.sqlite3` 和 `runtime/audio-index.json` |
| Navidrome | `runtime/data/navidrome.db` 与 `runtime/data/plugins/` |
| 音乐服务 | `melo-navidrome.service`，监听 `127.0.0.1:4533` |
| 伴听页 | `melo-relay.service`，监听 `127.0.0.1:4534` |
| 增量导入后刷新 | `/opt/melo-vault/refresh-library` 运行 `melo-refresh.service` |
| 独立私网进程 | `melo-tailscale.service`，用户态网络，使用 `/run/melo-net/tailscaled.sock` |

## 自有域名与私网入口

选择一个正式伴听地址供所有设备使用。若使用自有域名，先核对数据库和原件，再按下文的 HTTPS 入口切换。若使用 Tailscale，按私网步骤配置。

### 自有域名 HTTPS

1. 为单独的音乐子域名配置 DNS 和 TLS。使用独立站点，保留 ACME 的验证路径并启用自动续期。
2. 按[接力页 HTTPS 配置](relay.md#启用独立的-https-入口)设置服务用户私有的 `runtime/public.url`，保持音乐和接力服务都只监听回环地址。只有伴听页通过代理对外提供，管理后台和音乐目录不对外开放。
3. 代理必须校验站点域名，保留原始 Host 和 Origin，对登录限速，禁止共享缓存，支持音频 Range，避免在访问日志中记录曲目标识。用未登录请求核对曲库及音频均返回 401，再登录验证原件和 206 分段读取。
4. 若代理限制请求路径，请允许静态资源 `/lyrics.js` 和带查询参数的 `/api/lyrics`，保留原来的鉴权、来源和缓存限制。验证未登录歌词请求返回 401，登录后能按录音读取歌词。
5. 其他设备打开同一 HTTPS 地址并使用伴听口令。新地址有独立的登录会话和离线存储。确认访问正常后用此地址记录偏好与进度，避免同时使用迁移前的本机入口写入。

### Tailscale 私网切换

1. 先在两边停止编辑歌单和播放。保存各自的 SQLite 一致性备份，核对 Mac 从首次复制后新增的偏好、收听记录、歌单和队列。云端尚未接管时可以重新迁移最新快照。云端已经有独立写入时，先合并差异，勿直接覆盖。
2. 确认服务器与本机使用相同 Navidrome 版本。复制数据库时保留原曲目 ID、账号和内部回环地址，更新 Linux 库路径、插件路径、封面和音频分析引用。核对原文件哈希并重建[原音频索引](audio-index.md)。不要把运行中的数据库主文件单独复制，也不要让两个服务同时写同一份数据库。
3. 由私网所有者批准服务器加入正确的 Tailscale 网络。检查该网的访问规则，只允许自己的设备访问播放器。启用 HTTPS 证书时，设备完整域名会进入公开证书透明度记录。见 [HTTPS 说明](https://tailscale.com/docs/how-to/set-up-https-certificates)。
4. 取该设备的完整 `.ts.net` 域名，按[接力域名配置](audio-index.md)将含 `:443` 的 HTTPS 地址写入用户私有的 `runtime/private.url`。重启接力服务。使用下面的专用套接字配置 [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)。不要打开 Funnel 或公网音乐端口。
5. 在 Mac 和手机上通过同一 HTTPS 地址登录，测试实际音频、进度拖动、接力和离线重开。确认后更新书签，停止从旧入口改动个人数据。旧入口与云端不会自动双向同步数据库。

以下命令适用于已经安装并配置专用服务的 Linux 主机。首次运行 up 时按提示在官方页面登录。最后两行在域名、证书与接力服务配置就绪后运行。

```sh
systemctl enable --now melo-tailscale.service
ts=/opt/melo-net/tailscale
sock=/run/melo-net/tailscaled.sock
"$ts" --socket="$sock" up --accept-dns=false --accept-routes=false --hostname=melo-vault
"$ts" --socket="$sock" status
"$ts" --socket="$sock" serve --bg --https=443 http://127.0.0.1:4534
"$ts" --socket="$sock" serve status
```

使用 Tailscale Serve 时要区分 `.ts.net` 站点和上面的自有域名入口。只启用需要的访问方式。

## 发布代码更新

本机仓库推送 `main` 后，通过 `git archive` 导出干净的 `melo_vault` 目录，解压到服务端 `/opt/melo-vault/releases/<rev>`，对齐 `root:melovault` 与 `750`/`640` 权限，验证独立 Python 导入通过后原子切换 `/opt/melo-vault/current` 并重启 `melo-relay.service`。

本机私有的目标主机与公网验证地址保存在仓库根目录已被 `.gitignore` 忽略的 `.env.deploy`（权限 `0600`，不要提交）：

```sh
MELO_DEPLOY_TARGET="root@<server-host>"
MELO_DEPLOY_ORIGIN="https://<music-domain>"
```

发布命令模板：

```sh
set -a && source .env.deploy && set +a
REL="release-$(git rev-parse --short=12 HEAD)"
git archive --format=tar HEAD melo_vault | ssh -o BatchMode=yes "$MELO_DEPLOY_TARGET" "set -euo pipefail
dir=/opt/melo-vault/releases/$REL
rm -rf \"\$dir\" && mkdir -p \"\$dir\"
tar -xf - -C \"\$dir\"
chown -R root:melovault \"\$dir\"
find \"\$dir\" -type d -exec chmod 750 {} +
find \"\$dir\" -type f -exec chmod 640 {} +
cd \"\$dir\"
/opt/melo-vault/python/bin/python3.12 -Bs -c 'import melo_vault.relay, melo_vault.relay_state, melo_vault.cli; print(\"import ok\")'
ln -sfn \"releases/$REL\" /opt/melo-vault/current.new
mv -Tf /opt/melo-vault/current.new /opt/melo-vault/current
systemctl restart melo-relay.service
systemctl is-active melo-navidrome.service melo-relay.service
readlink /opt/melo-vault/current"
```

如果本次改动新增了前端静态文件或新的 `/api/*` 路径，还要同步检查并重载反向代理配置（如 OpenResty 站点配置，改前先备份）。发布后在服务端验证公网入口返回码（静态资源 `200`，未登录 API `401`）与 `journalctl -u melo-relay.service -n 20 --no-pager`。需要回滚时将 `/opt/melo-vault/current` 原子切回上一版目录并重启 `melo-relay.service`。

## 日常维护

在 Mac 上用[原文件增量同步](sync-originals.md)添加歌曲。同一路径内容发生变化时，先人工确认录音版本。增量工具不会删除云端曲目。同步后检查可用空间和服务状态。

```sh
df -h /srv/melo-vault/music
systemctl is-active melo-navidrome melo-relay
systemctl status melo-refresh --no-pager
```

定期在独立设备上保存云端数据库的一致性备份及插件日志。手机缓存可以被系统回收，不能替代备份。回退时先停止云端写入并保存新增记录，再恢复旧服务；不要让两端独立积累偏好。
