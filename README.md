# NeoRouter

NeoRouter 是自托管 AI 网关。客户端只需配置网关 Base URL、客户端 Key 和公开模型名；管理员可以将多个获准的上游账号放入账号池，并为同一个公开模型配置主备。实现范围以 [规划](NeoRouter-规划.md) 为准，未完成或未验证的部分见下文。

## 本机运行（Windows / PowerShell）

需要 Python 3.12、uv、Node.js 22+，无需 Docker。在项目根目录执行：

```powershell
cd backend
uv sync --locked --python 3.12
Copy-Item .env.example .env
# 在 .env 中设置 NEOROUTER_ADMIN_PASSWORD（仅首次创建管理员时读取）。
uv run alembic upgrade head
```

从 `backend` 目录在三个独立终端启动：

```powershell
uv run uvicorn app.simulator:app --host 127.0.0.1 --port 18080 --no-access-log
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
uv run python -m app.worker
```

控制台：从 `frontend` 目录运行 `npm ci` 和 `npm run dev`，打开终端显示的地址（默认 `http://localhost:5173`）。也可以先 `npm run build`，再启动 API，通过 `http://127.0.0.1:8000` 访问静态控制台。管理员名默认为 `admin`。

> 仅本地演示需要 `NEOROUTER_ALLOW_PRIVATE_UPSTREAMS=true`。该设置会允许环回/私网 HTTP，生产环境不要开启。真实上游应使用授权 HTTPS 端点。模拟器不是真实站点，勿将真实凭据或对话发给它。

### 五分钟演示

在全新数据目录，等 API 和模拟器就绪后，从 `backend` 运行 `uv run python -m app.demo`。输入管理员密码，命令将自动创建三个模拟渠道、主备路由和一个仅显示一次的客户端 Key。也可在控制台手工执行：创建渠道 → 添加账号并测试连接 → 将账号加入池 → 发布模型路由 → 创建客户端 Key。

```powershell
$headers = @{ Authorization = 'Bearer <网关 Key>' }
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/v1/models' -Headers $headers
$body = @{ model = 'demo-chat'; messages = @(@{ role = 'user'; content = 'Hello NeoRouter' }) }
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/v1/chat/completions' -Method Post -Headers $headers -ContentType 'application/json' -Body ($body | ConvertTo-Json -Depth 6)
```

- 要验证 SSE：对 `demo-chat` 添加 `"stream": true`，以 `curl -N` 或支持 SSE 的 OpenAI SDK 发送相同请求。
- 要验证主备：停用 OpenAI 模拟账号，继续调用 `demo-chat`，响应应经订阅适配器返回；路由模拟会显示被排除的账号原因。
- 要验证网页续聊：在控制台为 `demo-web` 和指定 Key 创建会话。对话请求加 `"neorouter_session": {"session_id": "<网关会话 ID>"}`，每次发送本轮消息；不带扩展时按无状态请求处理。网页适配器只支持普通响应。
- 要验证站点运营：订阅账号可触发 `check_in`、`fetch_quota`、`fetch_usage`，启动 Worker 后在「任务与审计」和「用量与预算」查看结果。
- 可选 `X-Request-ID` 最长 48 个 ASCII 字符。同一 ID 不会重复执行/结算；网关默认不存响应正文，因此完成后的重复请求返回 `409 request_already_completed`，而不是伪造成功响应。

## 验证与部署

```powershell
# backend
uv run ruff check .
uv run pytest -q
uv run alembic check
# frontend
npm ci
npm run typecheck
npm run build
```

构建前端后，在项目根目录用 PowerShell 7 执行 `./backend/tests/smoke-local.ps1`。脚本占用本机 18180、18181 端口，使用临时 SQLite、独立密钥和模拟账号，运行迁移与 `alembic check`，启动模拟器、API 和 Worker，结束时关闭子进程并清理临时数据。无需真实上游凭据。

烟测覆盖静态首页与 JS、模型列表、普通对话和 SSE、首帧断开释放预留、请求去重、模拟 401 后跨插件切换与重授权、两轮网页会话与跨 Key 隔离、会话撤销、签到去重、额度及用量入库、到期计划向上游发送精确时间窗口、Key 即时吊销。还会检查 SQLite 逻辑数据中是否有本次测试的消息标记。这不是浏览器交互、真实站点授权或生产回滚测试。

浏览器交互另用 `./frontend/tests/smoke-console.ps1`（需先构建前端，并提供 `PLAYWRIGHT_MODULE` 指向可解析的 Playwright 模块及 `CHROME_PATH` 指向本机 Chrome，或安装 Playwright 管理的 Chromium）。测试占用 18280、18281，从空库登录并在界面创建渠道、账号、池、路由和 Key，随后用颁发的 Key 验证普通响应、SSE 和吊销。

部署步骤、凭据权限和回滚约束见 [Linux 部署说明](deploy/README.md)。生产需先迁移数据库并设置独立的 Fernet 主密钥（可用 `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` 生成）。GitHub 上线前还需配置保护分支、发布权限、测试 Key、域名与目标机；本地测试不等同于生产部署验收。

### 验收边界

| 项目 | 还需要什么 |
| --- | --- |
| 真实上游 | 提供一个获准的 OpenAI 兼容 API 和一个调用机制不同的订阅或网页上游，明确调用、共享、数据处理范围，并提供专用测试账号。当前三类协议只用模拟器验收；网页插件不是浏览器运行器。OAuth 授权码 + PKCE 已有本地回归，自动刷新尚未实现。 |
| 真实发布与部署 | GitHub 仓库与保护分支权限、私库只读下载凭据、目标 Linux 系统及 CPU 架构、域名和 TLS、备份及告警环境。已做离线安装与模拟回滚；未运行真实 GitHub 发布、生产 systemd/sudo、ACME 或线上回滚。自动更新仅切换同 Alembic revision；跨 schema 须依部署说明在维护窗口执行。 |
| 数据与计量 | SQLite 已验证；PostgreSQL 驱动、迁移和并发须用目标实例另测。TPM 和硬额度使用估算预留与事后结算，不等同于供应商计费。计划任务须显式创建，停机期间错过的统计窗口不会补采。 |

多实例、隔离浏览器运行器、OpenTelemetry 和商业计费不在本次本地验收范围。不要把模拟闭环当作公网生产就绪证明。
