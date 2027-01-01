# NeoRouter Linux 部署（单机 / 无 Docker）

## 前置条件

- 与发布 runner 匹配的 Linux x86_64（发布配置为 Ubuntu 24.04）、Python 3.12 和 venv（Ubuntu 包 `python3.12-venv`）、systemd、sudo、curl、CA 证书、GNU coreutils/util-linux、Caddy。ARM 或其他 ABI 需要相应 runner 和重新验收 wheel 包。
- GitHub 仓库已启用 Actions。发布工作流仅接收同仓库 `main` push 的成功 CI；构建无写权限，发布作业才获 `contents: write`。默认只生成 Release，不自动推进生产指针。启用自动推进前，仓库管理员须预先创建并保护 `main`、`production`，确认受信发布身份具备推送权限，再将仓库变量 `NEOROUTER_AUTO_PROMOTE` 设为 `true`。工作流会检查两个分支均受保护；不要假定默认 `GITHUB_TOKEN` 能推受保护分支，也不要为此关闭保护。
- DNS、80/443 可达、TLS 联系邮箱、目标机可连 GitHub API/Release CDN（以及 ACME 服务）、备份空间和告警渠道。私有仓库准备仅有此仓库 Contents 读取权限的部署凭据，不给目标机发布权限。

## 一次性安装（由目标机管理员执行）

以系统用户 `neorouter` 跑 API、Worker 和离线迁移；以不同系统用户 `neorouter-updater` 跑更新器；Caddy 使用系统用户 `caddy`。用户使用系统分组、无交互 shell。以下在部署源码根目录执行，假设用户已建立且 Caddy 位于 `/usr/bin/caddy`：

```bash
sudo install -d -o neorouter-updater -g neorouter-updater -m 0755 /opt/neorouter /opt/neorouter/releases
sudo install -d -o root -g root -m 0755 /opt/neorouter/deploy /etc/neorouter
sudo install -d -o neorouter -g neorouter -m 0700 /var/lib/neorouter
sudo install -o root -g root -m 0644 deploy/update.sh /opt/neorouter/deploy/update.sh
sudo install -o root -g root -m 0644 deploy/systemd/* /etc/systemd/system/
sudo install -o root -g root -m 0644 deploy/Caddyfile /etc/caddy/Caddyfile
```

如系统已有发行版默认 Caddy 服务，选择配置该服务或改用本文的 `neorouter-caddy.service`，不要同时监听 80/443。以 `visudo -f /etc/sudoers.d/neorouter` 安装以下精确命令规则；不要授权通配参数、`daemon-reload` 或编辑 unit：

```sudoers
neorouter-updater ALL=(root) NOPASSWD: /usr/bin/systemctl stop neorouter-api.service, /usr/bin/systemctl restart neorouter-api.service, /usr/bin/systemctl start neorouter-worker.service, /usr/bin/systemctl stop neorouter-worker.service, /usr/bin/systemctl start neorouter-migrate.service, /usr/bin/systemctl stop neorouter-migrate.service
```

使用受控编辑器分别写入以下文件，属主 `root`、模式 `0600`（systemd 读取后传给对应服务）。不要把真实值提交到 Git；`NEOROUTER_ENCRYPTION_KEY` 是凭据库 Fernet 密钥，单独加密备份。`NEOROUTER_BOOTSTRAP_SMOKE_KEY` / `NEOROUTER_SMOKE_KEY` 填同一个独立生成的随机值，由 `nr_` 加 `secrets.token_urlsafe(32)` 构成；该 Key 首装后仅允许模型列表且模型白名单为空，更新器并不持有管理员凭据或应用主密钥。

```ini
# /etc/neorouter/neorouter.env
NEOROUTER_ENV=production
NEOROUTER_DATA_DIR=/var/lib/neorouter
NEOROUTER_ENCRYPTION_KEY=<Fernet key>
NEOROUTER_ADMIN_PASSWORD=<unique bootstrap password>
NEOROUTER_BOOTSTRAP_SMOKE_KEY=<dedicated smoke Key>
NEOROUTER_ALLOW_PRIVATE_UPSTREAMS=false
NEOROUTER_TRUST_PROXY_HEADERS=true
```

```ini
# /etc/neorouter/updater.env
NEOROUTER_GITHUB_REPO=<owner/repository>
NEOROUTER_SMOKE_KEY=<same dedicated smoke Key>
NEOROUTER_FRONTEND_SMOKE_URL=https://neo.example.com
```

```ini
# /etc/neorouter/caddy.env
NEOROUTER_DOMAIN=neo.example.com
NEOROUTER_TLS_EMAIL=ops@example.com
NEOROUTER_FRONTEND_ROOT=/opt/neorouter/current/frontend/dist
```

私有仓库将只读 token 单行写入 `/etc/neorouter/github-release-token`，属主 `neorouter-updater`、模式 `0600`。API 只绑定 `127.0.0.1:8000`，部署健康探测直连 API，不经过公开 Caddy；前端 SHA 探测应设为 Caddy HTTPS 域名，若不设置只校验后端自带的静态服务。首次启用时先启动 Caddy 并确认 TLS 可取得，后运行一次更新器再开定时器：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now neorouter-caddy.service
sudo systemctl start neorouter-updater.service
sudo systemctl enable neorouter-api.service neorouter-worker.service
sudo systemctl enable --now neorouter-updater.timer
```

首次成功后，从应用环境文件移除 `NEOROUTER_BOOTSTRAP_SMOKE_KEY` 与一次性管理员密码；保留 updater 环境中的专用 smoke Key。若轮换 smoke Key，先为新 Key 设置空模型白名单和 `127.0.0.1` 来源限制，成功探测后再撤销旧 Key。`/var/lib/neorouter`、`/var/lib/neorouter-updater`、Caddy 证书和 `/etc/neorouter` 都不在 release 目录内。若启用 PostgreSQL，另行准备与锁定兼容的驱动、连接和备份；本交付未验证 PostgreSQL。

## 无域名访问（仅管理员或受信客户端）

不配置域名时，可以不启动 Caddy，不打开公网 80/443，并保留 API 在服务器 `127.0.0.1:8000`。从可信终端建立 SSH 隧道后，打开本机 `http://localhost:18000/`；客户端 Base URL 为 `http://localhost:18000/v1`。不设置 `NEOROUTER_FRONTEND_SMOKE_URL`，更新器将通过服务器回环地址验证打包的静态前端。该模式不要启用 `NEOROUTER_TRUST_PROXY_HEADERS`，也不需要关闭安全 Cookie（现代 Chrome/Firefox 对 `localhost` 有安全上下文例外）。不要改为经公网明文 HTTP 访问，也不要把本地转发端口绑定到公网。

```bash
ssh -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes -N \
  -L 127.0.0.1:18000:127.0.0.1:8000 <SSH用户>@<服务器IP>
```

保持 SSH 主机密钥校验。若指纹变化，从服务商控制台或主机串口运行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`，通过可信渠道核对后才能更新客户端记录。SSH 隧道不等同于面向远程客户的公网服务；若确需公网 IP 直连，另行配置和验证受信的 IP 地址证书与 443 入站规则。

## 发布、回滚、迁移

- `production:RELEASE` 使用单行 `<40 位源 SHA> <64 位归档 SHA256>`。GitHub Release 标签为 `neorouter-<40 位源 SHA>`（GitHub 不允许纯 SHA 标签），保留匹配的归档和 `.sha256` 文件，不覆盖同 SHA 已发布的内容。更新器用受保护指针内的摘要验证归档；相同的已激活 SHA/摘要直接跳过。旧测试版本的单字段指针和 `active_sha` 状态不兼容：若已用旧脚本部署，由运维离线核对当前目录、数据库 schema、已发布归档摘要后迁移状态，不要直接替换脚本并运行。
- 更新器先离线安装已锁定 wheels，停止旧 Worker，原子替换 `current`，启动候选 API 和暂停领任务的候选 Worker；探测 API 版本、数据库就绪、前端同 SHA、专用 Key 的模型列表和同 SHA Worker 心跳，成功后持久确认并放行 Worker。短暂停机和 SSE 断开是可能的。
- 探测失败会恢复此前链接和 API/Worker，并复查恢复后的探测。失败的同一 SHA/摘要默认冷却五分钟（`NEOROUTER_UPDATE_RETRY_SECONDS`）。异常退出时下次轮询先读本地 `pending` 并恢复，然后读取 GitHub。若恢复失败，停 timer，保留 `pending` 和日志供排查，不要删除状态文件来绕过判断。已知正常、同 schema 的发布可由受权发布者将生产指针改回对应 SHA/摘要，复验后放行。可用 `journalctl -u neorouter-updater -u neorouter-api -u neorouter-worker` 查看服务结果。
- 首次安装通过独立、无 root 权限的 migrate unit 同步执行 Alembic，已有实例**拒绝自动切换不同的 Alembic revision**。跨 schema 变更需单设维护窗口：暂停 timer，停止 API/Worker 写入；对 SQLite 使用 `sqlite3.Connection.backup` 做一致快照（不要只拷贝活跃 WAL 的主文件），PostgreSQL 需要经验证的 `pg_dump` 和恢复演练；核对候选归档、锁文件与备份后，用候选 venv 按应用用户运行 Alembic，手工切换 `current`、`build.env`、Worker gate 和 updater 的 `active`，完成上述 smoke，再启用 timer。新 schema 是否兼容旧应用、何时恢复快照和怎样处理备份之后的写入，必须由运维先验收；不自动恢复旧数据库覆盖写入。跨 schema 手工流程、真实 systemd 权限和生产备份恢复本次未演练。

## 可重复验证

```bash
bash -n deploy/update.sh && bash -n deploy/package-release.sh
python3 deploy/tests/test_updater.py
bash deploy/tests/verify-units.sh
# 在前端 npm ci && npm run build 后使用 Python 3.12 和 uv 0.10.5：
bash deploy/package-release.sh <full-source-sha> ./artifact
```

更新器测试用本地归档和命令替身，不启动真实目标机服务，也不访问 GitHub；覆盖首装迁移调用、同 schema 版本切换、回到保留版本、重复轮询、摘要不符、前端或 heartbeat 探测失败回滚、异常中断恢复以及不同 schema 保护。unit 验证在临时 `--root` 中校验，不修改主机。PR 和 push CI 均构建并验证发布归档，实际离线安装 wheels，在临时 SQLite 上执行迁移和专用 smoke Key 初始化，并对打包应用探测 API 与前端 SHA。真实 Actions/Release 权限、私有仓库资产下载、域名与 ACME、生产主机 systemd/sudo 和回滚仍须在授权的预发布机上联调。
