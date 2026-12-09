---
doc_id: GUIDE-10
title: 单机部署指南（systemd 与 Nginx 备选方案）
status: Accepted
version: 1.0.0
created: 2026-12-03
updated: 2026-12-05
scope: Deployment / Linux / systemd / Nginx
---

# 10 · 单机部署指南（systemd 与 Nginx 备选方案）

本文面向单机/单节点生产部署（Linux）。开发环境（Windows + 三套 Mock 服务 + Vite）的启动方式见根目录 `README.md`。

> **当前推荐**：生产与演示环境推荐使用容器化四角色部署（`api / worker-qa / worker-dev / cron`），支持 PG RLS、蓝绿 API 与 Worker 软排空。部署细节以 [`09 · 容器化发布方案与运维指南`](09-container-release.md) 为准；本文的 systemd 方式保留为无 Docker 环境的备选方案。文档总导航见 [`docs/README.md`](../README.md)。

## 1. 部署拓扑

```
Browser ──HTTPS──> Nginx ──┬── /                     -> frontend/dist（静态资源）
                           ├── /api/                 -> 127.0.0.1:8000（含 WebSocket Upgrade）
                           └── /health               -> 127.0.0.1:8000
                                   │
                               FastAPI（uvicorn api）
                                   ├── worker-qa / worker-dev（队列消费）
                                   ├── cron（定时派发 / 清理 / 孤儿回收）
                                   ├── PostgreSQL 16
                                   └── Redis 7（控制面 / 进度事件）
```

- 前端为纯静态 SPA，构建后由 Nginx 托管。
- 后端按四角色运行：`api` 只承载 HTTP / WebSocket / MCP，可启动多个 uvicorn worker；`worker-qa` / `worker-dev` 消费 `QUEUED` 执行；`cron` 负责定时计划、平台清理与孤儿租约回收。
- 多实例部署时必须共享同一个 PostgreSQL 与 Redis，Worker 通过用例级租约、Cron 通过 Redis 分布式锁防重。

## 2. 前置检查

| 项 | 要求 |
| --- | --- |
| Python | 3.11+ |
| Node.js | 18+（仅构建阶段需要） |
| PostgreSQL | 16，UTF-8 编码 |
| Redis | 7 |
| 系统 | Linux（systemd），2 vCPU / 4 GB 起；按并发与用例规模上调 |
| 网络 | 后端需可访问被测系统与 LLM 服务；浏览器需可访问 Nginx |

## 3. 后端部署

### 3.1 安装

```bash
sudo useradd -r -s /bin/false agenteval || true
sudo mkdir -p /opt/agent-eval && sudo chown -R agenteval:agenteval /opt/agent-eval
sudo -u agenteval git clone <repo-url> /opt/agent-eval/app
cd /opt/agent-eval/app/backend

sudo -u agenteval python3 -m venv .venv
sudo -u agenteval .venv/bin/pip install --upgrade pip
sudo -u agenteval .venv/bin/pip install -e .
```

### 3.2 配置

```bash
sudo -u agenteval cp .env.example .env
sudo -u agenteval chmod 600 .env
# 编辑 .env：数据库、Redis、SECRET_KEY、管理员密码、CORS
```

生成安全密钥：

```bash
python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(48))
PY
```

将输出写入 `SECRET_KEY`；该值同时用于 JWT 与 Fernet 加密，**变更后已加密的环境变量 / 模型 Key 将无法解密**，需重新录入。

### 3.3 初始化与迁移

```bash
# 首次：创建数据库 + 升级表结构 + 出厂基线（内置 Prompt V1 / 权限 / 内置角色；不预制项目，生产不建议带 --demo）
sudo -u agenteval .venv/bin/python -m agent_eval.db.init_db

# 结构有变更时（开发阶段生成，部署时升级）
sudo -u agenteval .venv/bin/alembic upgrade head
```

> 表结构只有一条链路：`init_db` 负责建库后调用 `alembic upgrade head`（实现见 `agent_eval/db/migrations.py`），空库会按 `migrations/versions` 从零建表，不再使用 `create_all` 或 `alembic stamp`。已在生产运行且执行过初始化或升级的库，后续只需 `alembic upgrade head`。建库账号需具备 `CREATEDB` 权限；若使用受限账号，请先由 DBA 创建 `agent_eval` 库（UTF-8）再执行初始化。

### 3.4 从 MySQL 迁移已有数据（可选）

仅切换数据库、无需保留旧数据时可跳过本节。需要保留 MySQL 中的环境、模型、用例与执行记录时：

> 切换代码前，请先在旧版本代码上对 MySQL 执行 `alembic upgrade head`，确保源库表结构与当前 ORM 完全一致；否则迁移脚本可能因缺列失败。

```bash
# 1) 创建空的 PostgreSQL 目标库（也可先执行 init_db，它会建库并升级表结构）
createdb -U postgres agent_eval

# 2) 建表结构（不会写入种子数据）
cd /opt/agent-eval/app/backend
sudo -u agenteval .venv/bin/alembic upgrade head

# 3) 安装旧库驱动
sudo -u agenteval .venv/bin/pip install -e ".[mysql-import]"

# 4) 导入数据：按外键顺序复制、保留主键、重置自增序列
sudo -u agenteval env MYSQL_SOURCE_URL='mysql+pymysql://root:root@127.0.0.1:3306/agent_eval?charset=utf8mb4' \
  .venv/bin/python scripts/migrate_mysql_to_postgres.py --truncate
```

迁移完成后建议抽查用例数量、版本快照与执行记录，并执行一次 `python scripts/api_smoke.py` 验证读写。迁移期间请停止旧服务写入；`SECRET_KEY` 必须与旧环境一致，否则已加密的环境变量与模型 Key 无法解密。

> PostgreSQL 默认大小写敏感：各表 `code` 唯一约束按原值比较；列表关键字搜索已使用 `ILIKE` 保持不区分大小写的体验。JSON 列在 PostgreSQL 中使用 `JSON` 类型，如需更高效的 JSON 查询可后续迁移到 `JSONB`。

### 3.5 systemd 服务

`/etc/systemd/system/agent-eval.service`：

```ini
[Unit]
Description=Billing QA Platform API
After=network.target postgresql.service redis.service

[Service]
Type=simple
User=agenteval
Group=agenteval
WorkingDirectory=/opt/agent-eval/app/backend
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/agent-eval/app/backend/.venv/bin/python -m uvicorn agent_eval.main:app \
    --host 127.0.0.1 --port 8000 --workers ${API_WORKERS:-2} --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=always
RestartSec=3
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now agent-eval
sudo systemctl status agent-eval
curl -s http://127.0.0.1:8000/health
```

> **systemd 备选方案必须同时启动 Worker 与 Cron**，否则 API 只接收请求、`QUEUED` 执行不会运行。最小配置：
>
> ```bash
> # QA / DEV Worker 各一个进程（或按并发拆多个）
> WORKER_STAGE_FILTER=QA  .venv/bin/python -m agent_eval.worker_main
> WORKER_STAGE_FILTER=DEV .venv/bin/python -m agent_eval.worker_main
>
> # 定时计划、数据清理、孤儿租约回收
> .venv/bin/python -m agent_eval.cron_main
> ```
>
> 生产推荐直接使用容器编排 `api / worker-qa / worker-dev / cron`，避免自建 systemd 漏进程。

日志默认同时写入 stdout 与统一目录（`LOG_DIR`，本地/单机默认 `backend/logs/<service>/`），
stdout 继续交给 journald：

```bash
journalctl -u agent-eval -f
```

统一目录按服务拆分（`api` / `worker-qa` / `worker-dev` / `cron` / `init-db`），
每个进程独占 `<service>-YYYY-MM-DD-<instance>-p<pid>[.<part>].log`，
`WARNING+` 另存一份 `*-error-*.log`。`cron` 进程默认每小时自动执行：

- 跨天日志 gzip 压缩（保留原 mtime）；
- 超过 `LOG_RETENTION_DAYS`（默认 14 天）自动删除；
- 总占用超过 `LOG_MAX_TOTAL_MB`（默认 2048MB）按最旧优先淘汰；
- Nginx `frontend/error.log` 永不直接删除，超过 50MB 时快照归档并截断。

应急巡检/清理（不依赖 Redis / PG）：

```bash
.venv/bin/python -m agent_eval.ops_cli cleanup-logs --dry-run --json
.venv/bin/python -m agent_eval.ops_cli cleanup-logs --retention-days 14 --max-total-mb 2048
```

> 若不需要落盘（例如由 systemd-journald / 集群日志 Agent 统一采集），设置 `LOG_DIR=`（空字符串）即可仅输出 stdout。

## 4. 前端构建与 Nginx

```bash
cd /opt/agent-eval/app/frontend
npm ci
npm run build          # 生成 dist/
```

Nginx 站点示例（`/etc/nginx/conf.d/agent-eval.conf`）：

```nginx
server {
    listen 80;
    server_name qa.example.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name qa.example.com;

    ssl_certificate     /etc/nginx/certs/qa.example.com.pem;
    ssl_certificate_key /etc/nginx/certs/qa.example.com.key;

    root /opt/agent-eval/app/frontend/dist;
    index index.html;

    # SPA 路由回退
    location / {
        try_files $uri $uri/ /index.html;
    }

    location /api/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # WebSocket 实时大盘
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }

    location /health {
        proxy_pass http://127.0.0.1:8000;
    }
}
```

```bash
sudo nginx -t && sudo systemctl reload nginx
```

前端构建产物中的 API 地址为同源相对路径（`/api/v1`），无需额外配置环境变量；若前后端跨域部署，需同时调整 `CORS_ORIGINS` 与前端反向代理。

## 5. 安全加固清单

- [ ] 替换 `SECRET_KEY`、`ADMIN_PASSWORD`，关闭 `DEBUG`，设置 `APP_ENV=prod`
- [ ] PostgreSQL 使用独立账号并最小权限（仅 `agent_eval` 库的 DML/DDL）
- [ ] Redis 设置密码/ACL，禁止公网暴露
- [ ] 全站 HTTPS，`CORS_ORIGINS` 仅保留正式域名
- [ ] Nginx 增加请求体大小、超时与限流配置
- [ ] `.env` 权限 600，`logs/`（如自行落盘）禁止公网访问
- [ ] 定期轮换管理员密码；轮换 `SECRET_KEY` 前先备份并重录加密配置

## 6. 备份与恢复

需要备份的只有 PostgreSQL；Redis 仅存任务控制标志与进度事件，丢失后任务需重跑。

```bash
# 备份（自定义格式，适合大库与并行恢复）
pg_dump -U postgres -Fc agent_eval > /backup/agent_eval_$(date +%F).dump

# 恢复
pg_restore -U postgres -d agent_eval --clean --if-exists /backup/agent_eval_2026-01-01.dump
```

也可使用纯 SQL 备份：

```bash
pg_dump -U postgres -Fp agent_eval | gzip > /backup/agent_eval_$(date +%F).sql.gz
gunzip -c /backup/agent_eval_2026-01-01.sql.gz | psql -U postgres -d agent_eval
```

建议保留 7~30 天，并定期演练恢复。

## 7. 监控与巡检

| 项 | 方式 |
| --- | --- |
| 存活 | `GET /health`（返回 `status / redis / env`） |
| 接口文档 | `/api/v1/docs`（生产可限制访问） |
| 任务健康 | 大盘「运行中」数量、失败率、P95 时延；异常时查看 Trace |
| 日志 | `journalctl -u agent-eval`（WARNING 及以上重点关注执行取消、熔断、外部接口超时） |
| 磁盘 | PostgreSQL 数据目录、备份目录、Nginx 日志 |

## 8. 升级与回滚

```bash
cd /opt/agent-eval/app
sudo -u agenteval git fetch --all
sudo -u agenteval git checkout <tag-or-commit>

cd backend
sudo -u agenteval .venv/bin/pip install -e .
sudo -u agenteval .venv/bin/alembic upgrade head
sudo systemctl restart agent-eval

cd ../frontend
npm ci && npm run build
sudo systemctl reload nginx
```

回滚：

1. 切回上一版本代码并 `pip install -e .`；
2. 若已执行不可逆迁移，需用备份恢复数据库；
3. 重启服务并验证 `/health`、登录、一次小批量任务。

## 9. 容器化发布

仓库已内置完整的容器化构建、编排与发布脚本，详见 [`09 · 容器化发布方案与运维指南`](09-container-release.md)：

- 镜像定义：`backend/Dockerfile`（多阶段 `python:3.14-slim`、非 root `agenteval`、入口按 `api / worker / cron / init-db` 拆分）与 `frontend/Dockerfile`（`node:26-alpine` 构建 + `nginxinc/nginx-unprivileged:1.30-alpine` 托管与反代）；
- 编排文件：`docker-compose.yml`（标准栈）、`deploy/compose/docker-compose.prod.yml`（生产安全加固）、`deploy/compose/docker-compose.external-db.yml`（对接外部托管 PostgreSQL / Redis）、`deploy/compose/docker-compose.demo.yml`（离线三 Mock 演示栈）；
- 交付与运维脚本：`deploy/scripts/build.sh`（版本化构建 / 推仓 / 离线 `.tar.gz` 导出）、`deploy/scripts/release.sh`（前置安全校验 / 发版前自动备份 / `db-init` 迁移 / 探活 / 一键回滚）、`deploy/scripts/backup-db.sh`（PostgreSQL 备份与恢复）。

快速启动示例：

```bash
cp deploy/.env.docker.example .env.docker
chmod 600 .env.docker
# 编辑 .env.docker，替换全部密钥与密码
./deploy/scripts/release.sh deploy --version v1.0.0 --build
```

## 10. 部署后验收

```bash
curl -s https://qa.example.com/health
cd /opt/agent-eval/app/backend
.venv/bin/python scripts/api_smoke.py
```

再通过浏览器完成一次登录 + 新建批量任务 + 打开 Trace，确认 WebSocket 与静态资源均正常。
