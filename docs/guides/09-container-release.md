---
doc_id: GUIDE-09
title: 容器化发布方案与运维指南
status: Accepted
version: 1.3.0
created: 2026-12-03
updated: 2026-12-07
scope: Deployment / Docker / Compose / Operations
---

# 09 · 容器化发布方案与运维指南

本文档定义「企业级 AI Agent 自动化评测与质量治理平台」的标准容器化构建、交付、发布、升级、回滚与安全加固方案，覆盖以下四类典型场景：

1. **单机一键交付（标准栈）**：`frontend` + `api` + `worker-qa` + `worker-dev` + `cron` + `db-init` + 内置 `postgres` + 内置 `redis`
2. **离线演示 / 自测环境**：在上述基础上叠加 3 套内置 Mock 服务并初始化演示数据集
3. **企业生产发布（私有镜像仓库 / 外部托管库）**：只拉取版本化镜像，不触发本机构建；支持直连企业 RDS / Redis，启用只读根文件系统、能力裁剪与资源限额
4. **内网隔离（Air-Gapped）交付**：构建机导出 `.tar.gz` + `.sha256` 校验包，目标机离线 `docker load` 发布

> **发布基线**：数据库结构由一次性容器 `db-init` 执行 `alembic upgrade head` 自动同步；镜像版本由 `--version` / `APP_VERSION` 注入（示例 `v1.2.0`）。生产发布采用 API 蓝绿切换 + QA/DEV Worker 并存软排空；旧 Worker 完成在途用例后以退出码 `0` 自然退场。底层基线：PostgreSQL 18 + Valkey 9 + Python 3.14 + Nginx 1.30 + Node 26 / Vite 8 / Tailwind CSS v4 / ECharts 6 / TypeScript 5.9。详细安全隔离、并发容积与部署架构见 [`01 · 权限与多租户架构`](../architecture/01-rbac-multi-tenant-and-security.md)、[`05 · 执行引擎与并发治理`](../architecture/05-execution-engine-concurrency-and-retention.md) 与 [`07 · 部署架构与运维基线`](../architecture/07-deployment-and-operations.md)。

---

## 1. 架构与容器拓扑

```
                      ┌─────────────────────────────────────────────┐
                      │ 边缘 HTTPS 网关（可选：Nginx TLS 1.2/1.3 / LB）│
                      └──────────────────────┬──────────────────────┘
                                             │ HTTP :8080 (WEB_BIND_HOST:WEB_PORT)
                                             ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ Docker 内部桥接网络 (agent-eval / internal)                                  │
│                                                                            │
│  ┌───────────────────────────────────────┐                                 │
│  │ frontend (nginx-unprivileged:1.30)    │  UID 101 · 仅暴露 :8080          │
│  │  • /             -> Vue 3 静态 SPA    │                                 │
│  │  • /api/         -> api:8000 (WS)     │                                 │
│  │  • /mcp          -> api:8000 (SSE)    │                                 │
│  │  • /health       -> api:8000           │                                 │
│  └───────────────────┬───────────────────┘                                 │
│                      │                                                     │
│                      ▼                                                     │
│  ┌───────────────────────────────────────┐     ┌────────────────────────┐  │
│  │ api (python:3.14-slim)                │     │ db-init (一次性任务容器) │  │
│  │  • UID 10001 (agenteval 非 root)       │     │  • 建库 + alembic head │  │
│  │  • uvicorn --workers ${API_WORKERS:-2} │     │  • 内置 Prompt / RBAC  │  │
│  │  • GET /health (校验 DB + Redis)       │     │  • 完成后自动退出       │  │
│  └─────────┬─────────────────┬───────────┘     └───────────┬────────────┘  │
│            │                 │                             │               │
│            ▼                 ▼                             ▼               │
│  ┌──────────────────┐  ┌──────────────────┐                                │
│  │ postgres:18      │  │ valkey/valkey:9          │  (不暴露宿主机端口；支持切换    │
│  │  volume: pg_data │  │  requirepass     │   为企业外部托管 PG / Redis)    │
│  └──────────────────┘  └──────────────────┘                                │
│                                                                            │
│  worker-qa / worker-dev：独立 Worker 进程，消费 QUEUED 执行并支持软排空     │
│  cron：定时计划派发、平台级清理与巡检                                       │
└────────────────────────────────────────────────────────────────────────────┘
```

### 核心架构约束

- **四角色拆分**：同一后端镜像通过入口模式拆为 `api`、`worker-qa`、`worker-dev`、`cron` 四个服务。API 无状态，可多 worker（`API_WORKERS`）；调度与定时派发在 `cron`，用例执行在 Worker。
- **迁移与运行解耦**：数据库建库、Alembic 升级与内置模板 / RBAC 同步由一次性容器 `db-init` 承担，`api` 通过 `service_completed_successfully` 在迁移完成后启动，避免多实例并发执行 DDL。
- **统一时区**：`api`、`worker-*`、`cron`、`postgres`、`redis`、`frontend` 统一使用 `TZ=Asia/Shanghai`（可通过环境变量覆盖），保证 `TimestampMixin`、每日/每周定时计划与凌晨数据清理任务时间一致。

---

## 2. 交付物清单

| 路径 | 作用 |
| --- | --- |
| `backend/Dockerfile` | 后端多阶段构建（`python:3.14-slim`、依赖层缓存、非 root `agenteval`、内置 `/health` 健康检查） |
| `backend/.dockerignore` | 排除 `.venv`、`.env`、测试与缓存，防止密钥泄漏与构建膨胀 |
| `backend/docker-entrypoint.sh` | 统一入口：生产密钥前置校验、PostgreSQL 就绪等待、`api / worker / cron / init-db / init-demo / migrate / mock-*` 模式切换 |
| `frontend/Dockerfile` | 前端多阶段构建（`node:26-alpine` 构建 + `nginxinc/nginx-unprivileged:1.30-alpine` 非 root 运行） |
| `frontend/.dockerignore` | 排除 `node_modules`、`dist`、Playwright 产物 |
| `frontend/nginx/default.conf.template` | SPA 回退、静态资源分层缓存、`/api/` WebSocket 透传、`/mcp` SSE 透传、安全响应头与 CSP |
| `docker-compose.yml` | 标准全栈编排（`postgres` + `redis` + `db-init` + `api` + `worker-qa` + `worker-dev` + `cron` + `frontend`） |
| `deploy/compose/docker-compose.prod.yml` | 生产加固叠加层（禁用本机构建、只读根文件系统、`no-new-privileges`、`cap_drop: ALL`、资源限额） |
| `deploy/compose/docker-compose.external-db.yml` | 外部托管 PostgreSQL / Redis 叠加层（禁用内置 PG / Redis 容器，强制使用 `DATABASE_URL` 与 `REDIS_URL`） |
| `deploy/compose/docker-compose.demo.yml` | 离线演示叠加层（拉起 `mock-llm` / `mock-target` / `mock-capability` 并执行 `init-demo`） |
| `deploy/.env.docker.example` | 容器化环境变量模板 |
| `deploy/nginx/tls-gateway.conf.example` | 宿主机 / 边缘 HTTPS（TLS 1.2/1.3 + HSTS）反代配置示例 |
| `deploy/scripts/build.sh` | 版本化镜像构建、私有仓库推送、内网离线 `.tar.gz` + `.sha256` 打包 |
| `deploy/scripts/release.sh` | 标准化发布 / 升级 / 回滚 / 状态查询脚本（含密钥校验、自动备份、迁移、健康检查与发布历史） |
| `deploy/scripts/backup-db.sh` | 容器化 PostgreSQL 备份（`pg_dump -Fc`）与恢复（`pg_restore`） |

---

## 3. 快速准备环境配置

```bash
# 1) 复制容器环境变量模板并收紧权限（.env.docker 已加入 .gitignore）
cp deploy/.env.docker.example .env.docker
chmod 600 .env.docker

# 2) 生成高强度随机 SECRET_KEY 与密码
python3 -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(48))"
python3 -c "import secrets; print('POSTGRES_PASSWORD=' + secrets.token_urlsafe(24))"
python3 -c "import secrets; print('REDIS_PASSWORD=' + secrets.token_urlsafe(24))"
python3 -c "import secrets; print('ADMIN_PASSWORD=' + secrets.token_urlsafe(18))"
```

将生成的值填入 `.env.docker`，并根据实际部署调整：

- `CORS_ORIGINS`：填写正式前端域名（如 `https://qa.example.com`），禁止使用 `*`
- `REPORT_BASE_URL`：填写正式前端根地址，用于 Excel 报表中 Trace 跳转链接
- `WEB_BIND_HOST` / `WEB_PORT`：前置宿主机 Nginx / LB 时保持 `127.0.0.1:8080`；直接对外提供服务时可调整为内网监听地址
- `REGISTRATION_MODE`：账号自助注册模式，支持 `OPEN_NO_PROJECT`（默认，开放注册为无项目成员后在引导中心自助入项）、`INVITE_ONLY`（仅邀请码注册）或 `ADMIN_ONLY`（仅管理员建号）
- `MCP_AUTH_TOKEN`：仅非生产环境的静态 Bearer 令牌；生产环境 `/mcp` 强制使用用户绑定型令牌（`PROJECT`/`USER`：`ae_pat_*`，或超管专属 `GLOBAL`：`ae_adm_*`），静态令牌会被忽略
- `POSTGRES_IMAGE` / `CACHE_IMAGE`：默认 `postgres:18-alpine` / `valkey/valkey:9-alpine`；**PG 18+ 数据卷挂载点必须为 `/var/lib/postgresql`**（`docker-compose.yml` 已修正）
- `POSTGRES_STATEMENT_CACHE_SIZE`：asyncpg prepared statement 缓存（默认 `100`；外接 PgBouncer 事务池时设 `0`）
- `CACHE_ENABLED` / `CACHE_AUTHZ_TTL_SECONDS` / `CACHE_ASSET_TTL_SECONDS` / `CACHE_STATS_TTL_SECONDS`：精准只读缓存开关与 TTL；Valkey 断连自动 Fail-Open 回源 PG
- `SLOT_LOSS_POLICY`：Valkey 可达但连续丢失并发槽位的策略（`WARN` 默认 / `YIELD` 严格限流）
- `LOG_FORMAT=json`：容器生产默认单行结构化日志；`METRICS_ENABLED=true` 才挂载 `/metrics`（Nginx 已显式 403 阻断公网）
- `LOG_HOST_DIR` / `LOG_DIR`：宿主机统一日志根目录与容器内挂载点（默认 `./logs` → `/data/logs`）；`LOG_DIR` 留空时仅输出 stdout
- `LOG_LEVEL` / `LOG_FILE_MAX_BYTES` / `LOG_ERROR_SPLIT_ENABLED`：基础级别、单文件分片上限（默认 100MB）与 `WARNING+` 错误分流
- `LOG_CLEANUP_ENABLED` / `LOG_RETENTION_DAYS` / `LOG_COMPRESS_AFTER_DAYS` / `LOG_MAX_TOTAL_MB` / `LOG_CLEANUP_INTERVAL_SECONDS`：Cron 日志清理策略（默认每小时巡检、次日 gzip、保留 14 天、总量上限 2GB）

> **重要**：`SECRET_KEY` 同时用于 JWT 签发与环境/模型密钥 Fernet 加密。首次上线后请妥善保管并纳入密钥管理，随意变更会导致已落库的加密环境变量和模型 Key 无法解密。

### 3.1 统一日志目录与排障

`release.sh deploy|rollback` 会自动创建并授权 `${LOG_HOST_DIR:-./logs}/{api,worker-qa,worker-dev,cron,init-db,frontend}`：
后端子目录归属 `10001:10001`，`frontend/` 为 `0777`（跨 UID 清理，不能加 sticky bit），
并预创建 `frontend/error.log` 且设为 `0666`，确保 cron（UID `10001`）可对 Nginx（UID `101`）
创建的静态日志执行归档后原地截断。目录结构：

```text
logs/
├── api/            api-YYYY-MM-DD-<instance>-p<pid>[.<part>].log / api-error-*.log
├── worker-qa/      worker-qa-*.log / worker-qa-error-*.log
├── worker-dev/     worker-dev-*.log / worker-dev-error-*.log
├── cron/           cron-*.log / cron-error-*.log
├── init-db/        init-db-*.log
└── frontend/       access-YYYY-MM-DD.log / error.log
```

常用排障命令：

```bash
# 按请求 ID / 执行 ID 检索（JSON 单行日志；json.dumps 默认在冒号后留空格）
grep -h '"request_id": "a1b2c3d4"' logs/*/*.log
grep -h '"execution_id": 1024' logs/worker-*/*.log

# 只看异常分流文件
tail -f logs/api/api-error-*.log

# 预览 / 立即执行日志清理（不依赖 Redis）
docker compose exec -T api python -m agent_eval.ops_cli cleanup-logs --dry-run --json
docker compose exec -T api python -m agent_eval.ops_cli cleanup-logs --retention-days 14 --max-total-mb 2048
```

手动执行 `docker compose up` 而未走 `release.sh` 时，请先执行一次：

```bash
mkdir -p logs/{api,worker-qa,worker-dev,cron,init-db,frontend}
chmod 0777 logs/frontend
touch logs/frontend/error.log
chmod 0666 logs/frontend/error.log
```

（后端目录需对 UID `10001` 可写；`frontend/error.log` 需对 Nginx `101` 与 cron `10001` 同时可读写。
frontend 镜像的 `/docker-entrypoint.d/05-log-perms.sh` 也会在容器启动时兜底创建该文件并设为 `0666`。）

### 3.2 生产并发与容器容量参数

Worker 默认 `WORKER_CAPACITY_MODE=auto`：读取容器 cgroup 内存上限（Compose 由 `WORKER_MEMORY_LIMIT` 注入 `mem_limit`，K8s 由 `resources.limits.memory` 注入），扣除 `WORKER_MEMORY_HEADROOM_MB` 后按 `WORKER_PER_CASE_MEMORY_MB` 与文件句柄推导有效并发，并始终以 `WORKER_MAX_CONCURRENCY` 硬封顶；无 cgroup 时回退 `WORKER_FALLBACK_CONCURRENCY`。

`release.sh` 对 API / Worker / Cron / Frontend / Redis 内存上限支持动态计算：`.env.docker` 中留空或设为 `auto` 时，按宿主机 `/proc/meminfo` 的 `MemTotal` 比例计算并按 256M 向下取整，按单机全栈共部署预留约 30% 给 PostgreSQL / Nginx / OS：**API 25%（最低 2G）、每个 Worker 15%（最低 2G，双 Worker 合计 30%）**、Cron 5%（最低 1G）、Frontend 2%（最低 256M）、Redis 8%（最低 512M）；显式配置值优先。以 30G 宿主机为例：API 7.5G、每个 Worker 4.5G、Cron 1.5G、Redis 2.25G、Frontend 512M。K8s 清单默认 API / Worker limit 为 `4Gi`，需按节点规格调整。

| 参数 | 默认值 | 作用与联动 |
| :--- | :--- | :--- |
| `WORKER_CAPACITY_MODE` | `auto` | `auto` 按容器规格推导；`fixed` 直接使用 `WORKER_MAX_CONCURRENCY` |
| `WORKER_MEMORY_LIMIT` | 动态（最低 `2g`） | Compose `worker-qa` / `worker-dev` 的 `mem_limit`，是 `auto` 模式的 cgroup 输入；`release.sh` 按宿主机内存 15% 动态计算，显式值优先 |
| `WORKER_MAX_CONCURRENCY` | `500` | 单 Worker 绝对硬上限，任何自动推导结果都不得突破 |
| `WORKER_FALLBACK_CONCURRENCY` | `20` | 无 cgroup / 无法识别容器规格时的安全回退值 |
| `WORKER_MIN_CONCURRENCY` | `10` | 容量推导下限（硬上限更小时以硬上限为准） |
| `WORKER_MEMORY_HEADROOM_MB` | `512` | 为解释器/线程池/缓冲区预留的内存余量 |
| `WORKER_PER_CASE_MEMORY_MB` | `8` | 单在途用例的估算内存占用 |
| `MALLOC_ARENA_MAX` | `2` | 限制 glibc malloc arena 数量，压缩多线程内存碎片与 RSS 峰值 |
| `TRACE_WRITE_CONCURRENCY` | `4` | 同时进入 Trace 写盘 + DB 事务的协程上限，必须小于 Worker 连接池可用连接数 |
| `LLM_JUDGE_MAX_CONCURRENCY` | `16` | 进程级 LLM 裁判信号量上限；`0` 表示不限制（按环境/网关能力单独评估） |
| `TELEMETRY_BACKFILL_CONCURRENCY` | `8` | 阶段 B 遥测回填的有界并发（跨底座进程级上限，单底座另受 Provider `max_concurrency` 约束）；受 Provider 槽位与锁安全窗口双重保护 |
| `CASE_LEASE_RENEW_SECONDS` | `15` | 进程级批量续租周期；`CASE_LEASE_SECONDS` 必须显著大于该值 |
| `CASE_HARD_TIMEOUT_SECONDS` | `1200` | 单用例硬超时；Compose `stop_grace_period` 必须大于该值（当前 `1300s`） |

> **容量红线**：`stop_grace_period` 必须大于 `CASE_HARD_TIMEOUT_SECONDS`，否则 Docker 会在软排空完成前发送 `SIGKILL`，把正在收口的用例直接杀掉；`TRACE_WRITE_CONCURRENCY` 必须小于 Worker 连接池预算（`POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW`），避免写盘许可持有者互相等待 DB 连接。建议按 `WORKER_MEMORY_LIMIT ≈ (WORKER_PER_CASE_MEMORY_MB × 目标并发) + WORKER_MEMORY_HEADROOM_MB` 反推容器规格。

---

## 4. 镜像构建与分发

### 4.1 推送到企业私有仓库（在线交付）

```bash
chmod +x deploy/scripts/*.sh

./deploy/scripts/build.sh \
  --tag v1.0.0 \
  --registry registry.corp.local/qa \
  --platform linux/amd64 \
  --push
```

### 4.2 导出离线镜像包（内网隔离交付）

在构建机打包：

```bash
./deploy/scripts/build.sh \
  --tag v1.0.0 \
  --registry agent-eval \
  --platform linux/amd64 \
  --export deploy/dist
```

将以下文件拷贝至目标服务器：

- `deploy/dist/agent-eval-v1.0.0.tar.gz`
- `deploy/dist/agent-eval-v1.0.0.tar.gz.sha256`
- 仓库中的根 `docker-compose.yml`、`deploy/compose/` 与 `deploy/` 目录

> 如需全栈完全离线，请同步在有网环境导出基础依赖镜像：`postgres:18-alpine`、`valkey/valkey:9-alpine`。

---

## 5. 发布与部署场景

### 场景 A：生产标准发布（镜像仓库 + 内置 PG/Redis）

```bash
./deploy/scripts/release.sh deploy --version v1.0.0 --pull
```

脚本自动执行以下流水线：

1. 校验 `.env.docker` 安全配置（生产模式拒绝默认 `SECRET_KEY` 与 `CHANGE_ME_*` 占位密码）与 Compose 语法；
2. 拉取指定版本镜像；
3. 启动并等待 `postgres`、`redis` 健康；如为升级发版，自动先执行 `backup-db.sh backup`；
4. 运行一次性 `db-init` 容器执行建库、Alembic 迁移与内置数据同步；
5. 启动/切换蓝绿 `api`，再启动 QA/DEV Worker 并软排空旧 Worker；
6. 启动 `cron` 与 `frontend`，轮询 `GET /health`（公开最小契约 `{"status":"ok","redis_mode":"redis"}`）与 `GET /health/ready`（PG + Valkey 就绪返回 200，SIGTERM 摘流/依赖断开返回 503）后写入 `deploy/.release-history`。

### 场景 B：生产发布（企业外部托管 PostgreSQL + Redis）

先在 `.env.docker` 中配置 `DATABASE_URL` 与 `REDIS_URL`，然后执行：

```bash
./deploy/scripts/release.sh deploy --version v1.0.0 --pull --external-db
```

### 场景 C：离线内网发布

```bash
./deploy/scripts/release.sh deploy \
  --version v1.0.0 \
  --offline-bundle deploy/dist/agent-eval-v1.0.0.tar.gz
```

脚本会自动校验 `.sha256`，解压导入镜像并完成迁移与上线。

### 场景 D：单机源码直建发布

```bash
./deploy/scripts/release.sh deploy --version v1.0.0 --build
```

### 场景 E：离线全链路演示（含内置三套 Mock 服务）

```bash
./deploy/scripts/release.sh deploy --version demo --build --demo --skip-backup
```

启动后访问 `http://127.0.0.1:8080`，使用 `.env.docker` 中配置的 `ADMIN_USERNAME` / `ADMIN_PASSWORD` 登录即可直接体验完整批量测试流程。

---

## 6. 日常升级、回滚与运维

### 6.1 查看运行状态与发布历史

```bash
./deploy/scripts/release.sh status
```

### 6.2 标准版本升级

1. 确认变更日志是否含数据库结构迁移（`backend/migrations/versions/`）；
2. 执行升级发布（脚本会在迁移前自动对内置 PostgreSQL 做 `pg_dump -Fc` 快照；使用外部数据库时请先通过云平台或 DBA 完成快照备份）：

```bash
./deploy/scripts/release.sh deploy --version v1.2.0 --build --demo
```

3. 升级完成后运行冒烟校验：

```bash
curl -fsS http://127.0.0.1:8080/health
```

### 6.3 快速回滚

- **兼容型迁移 / 纯代码变更回滚**（一键切回上一版本镜像）：

```bash
./deploy/scripts/release.sh rollback --version v1.1.0
```

- **不可逆表结构变更回滚**：

```bash
# 1) 恢复升级前自动生成的数据库备份
./deploy/scripts/backup-db.sh restore deploy/backups/agent_eval_YYYYMMDD_HHMMSS.dump

# 2) 回滚应用镜像至上一版本
./deploy/scripts/release.sh rollback --version v1.1.0
```

### 6.4 数据库定时备份（crontab 示例）

```cron
0 2 * * * cd /opt/agent-eval/app && ENV_FILE=/opt/agent-eval/app/.env.docker ./deploy/scripts/backup-db.sh backup /data/backups/agent-eval >> /var/log/agent-eval-backup.log 2>&1
```

### 6.5 启用宿主机 HTTPS 终结

将 `deploy/nginx/tls-gateway.conf.example` 复制到宿主机 `/etc/nginx/conf.d/agent-eval.conf`，替换证书路径与域名后重载 Nginx；同时保持 `.env.docker` 中 `WEB_BIND_HOST=127.0.0.1`，确保容器端口仅对本机网关可见。

---

## 7. 安全加固检查表

- [ ] `.env.docker` 权限为 `600`，且未纳入版本控制
- [ ] `SECRET_KEY`、`POSTGRES_PASSWORD`、`REDIS_PASSWORD`、`ADMIN_PASSWORD` 均已替换为高强度随机值
- [ ] `APP_ENV=prod`、`DEBUG=false`、`CORS_ORIGINS` 仅列出正式域名（非 `*`）
- [ ] 容器以非 root 运行（后端镜像 UID 10001、frontend UID 101），生产叠加 `deploy/compose/docker-compose.prod.yml` 开启 `read_only`、`cap_drop: ALL`、`no-new-privileges`
- [ ] `postgres` 与 `redis` 不对外映射宿主机端口；若使用外部数据库，启用 TLS（`?ssl=require` / `rediss://`）并遵循最小权限数据库账号
- [ ] 边缘网关启用 TLS 1.2/1.3 与 HSTS；如暴露 `/mcp`，生产必须要求用户绑定型令牌（`Authorization: Bearer ae_pat_*` 或超管 `ae_adm_*`），且 `MCP_ALLOW_DEV_BYPASS=false`
- [ ] 已配置定期 PostgreSQL 备份并完成至少一次 `backup-db.sh restore` 演练

---

## 8. 单机 Kubernetes 快速上云（极简基线）

`deploy/k8s/base/` 提供**单节点即可一键拉起**的 Kustomize 清单（全部应用组 `replicas: 1`，不含 HPA/PDB/反亲和等重型多 AZ 编排）：

```bash
# 1) 准备 Secret（替换全部 CHANGE_ME_* 占位）
cp deploy/k8s/base/secret.example.yaml /tmp/ae-secret.yaml
kubectl apply -f /tmp/ae-secret.yaml

# 2) 可选：按集群实际存储类修改 PVC 或通过 overlay patch
kubectl apply -k deploy/k8s/base

# 3) 等待迁移 Job 与 Pod 就绪
kubectl wait --for=condition=complete job/db-init --timeout=600s
kubectl get pods -w
```

清单包含：

- `statefulset-postgres.yaml`：`postgres:18-alpine`，数据卷挂载 `/var/lib/postgresql`；
- `statefulset-valkey.yaml`：`valkey/valkey:9-alpine`，AOF 持久化 + 密码校验；
- `job-db-init.yaml`：`alembic upgrade head` + 双角色初始化；
- `deployment-api.yaml`：`/health/live` + `/health/ready` 探针、`preStop` 摘流、`terminationGracePeriodSeconds: 1300`；
- `deployment-worker-qa.yaml` / `deployment-worker-dev.yaml` / `deployment-cron.yaml`：单副本、共享 `trace-data` PVC；
- `deployment-frontend.yaml`：Nginx 1.30 非 root，`/metrics` 403 阻断；
- `services.yaml` / `ingress.example.yaml`：ClusterIP 服务与 WS/MCP 长连接 Ingress 示例。

安全基线：所有 Pod `runAsNonRoot: true`、容器 `readOnlyRootFilesystem: true`、`allowPrivilegeEscalation: false`、`capabilities.drop: [ALL]`，并通过 `seccompProfile: RuntimeDefault`。

> 现阶段仍坚持单机形态：本地/PVC `/data/traces` + 单实例 PostgreSQL 18 + 单实例 Valkey 9。对象存储（`S3_OBJECT`）、只读副本分流（`DATABASE_READ_URL`）、Valkey Sentinel/Cluster 与 KEDA/HPA 留待后续独立立项（见 [`07 · 部署架构与运维基线`](../architecture/07-deployment-and-operations.md)）。
