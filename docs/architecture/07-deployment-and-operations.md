---
doc_id: FEATURE-07
title: 容器化部署、单机 K8s 与生产运维指南
status: Accepted
version: 2.0.0
updated: 2026-12-07
scope: Deployment / Docker Compose / Blue-Green / Kubernetes / Systemd / Logging / Operations
---

# 07 · 容器化部署、单机 K8s 与生产运维指南

本文档整合平台 **生产技术栈基线、五类进程容器化编排、`release.sh` 零停机蓝绿发布与回滚、单机 Kubernetes Kustomize 快速上云、无 Docker Linux `systemd + Nginx` 备选方案、统一日志治理及核心安全/容量参数速查**。

---

## 1. 当前技术栈基线与容器拓扑

| 层级 | 生产基线 | 关键说明 |
| :--- | :--- | :--- |
| **数据库** | `postgres:18-alpine` | **卷挂载点必须为 `/var/lib/postgresql`**（PG 18 官方变更）；双账号分离（`agenteval` 迁移 + `agenteval_app` 低权限 `NOBYPASSRLS`）；`trace_uid` 使用 Python 3.14 `uuid.uuid7()` |
| **控制面与读缓存** | `valkey/valkey:9-alpine`（兼容托管 Redis 8） | 保留 Compose 服务名 `redis`；强制 `--requirepass` + AOF 持久化 |
| **后端应用** | `python:3.14-slim`（非 root UID `10001`） | 同一镜像拆为 5 类进程：`db-init`、`api`、`worker-qa`、`worker-dev`、`cron` |
| **前端与网关** | Node 26 + Vite 8 + Vue 3.5 + Tailwind v4 / `nginxinc/nginx-unprivileged:1.30-alpine`（UID `101`） | 托管 SPA、反代 `/api/*`（WS）、`/mcp`（SSE）、阻断公网 `/metrics`（403） |

### 五类进程职责与加固基线（`docker-compose.yml` + `deploy/compose/docker-compose.prod.yml`）

| 服务 | 启动入口 | 关键资源、探针与安全配置 |
| :--- | :--- | :--- |
| **`db-init`** | `init-db` | 一次性任务容器（`restart: "no"`）；以 `MIGRATION_DATABASE_URL` 执行 `alembic upgrade head`、双角色初始化与内置种子，完成后退出 |
| **`api`** | `api` | 低权限 `agenteval_app`、`INLINE_WORKER_ENABLED=false`、`read_only: true`、`cap_drop: ALL`、`no-new-privileges`、`/health/live` & `/health/ready` 探针、`SIGTERM` 优雅摘流 |
| **`worker-qa` / `worker-dev`** | `worker`（`WORKER_STAGE_FILTER=QA\|DEV`） | 同加固基线；`restart: on-failure`（软排空 `exit 0` 不自动拉起）；`stop_grace_period: 1300s`（必须大于 `CASE_HARD_TIMEOUT_SECONDS`）；挂载 `trace_data:/data/traces` |
| **`cron`** | `cron` | 定时计划入队（不在 cron 直跑批量任务）、孤儿回收、审批过期扫描、Telemetry 异步回填、通知 Outbox 投递、数据与日志 TTL 清理 |
| **`frontend`** | Nginx `:8080` | `read_only: true`、挂载 `deploy/nginx/upstream_api.inc:ro` 支持蓝绿热切、`/nginx-health` 探针 |

> **叠加层编排**：`deploy/compose/docker-compose.prod.yml`（生产只读与能力裁剪加固）、`deploy/compose/docker-compose.external-db.yml`（切外部托管 PG/Redis）、`deploy/compose/docker-compose.demo.yml`（拉起 3 套内置 Mock 并初始化演示数据）。

---

## 2. 零停机蓝绿发布、升级与回滚

### 2.1 准备 `.env.docker`

```bash
cp deploy/.env.docker.example .env.docker && chmod 600 .env.docker
python3 -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(48))"
```

核心必填与安全开关：
- `APP_ENV=prod`、`DEBUG=false`、`ENFORCE_RLS_RUNTIME_CHECK=true`、`MCP_ALLOW_DEV_BYPASS=false`、`INLINE_WORKER_ENABLED=false`、`DEFAULT_PROJECT_CODE=`（留空）；
- `SECRET_KEY` 同时用于 JWT 与数据库密钥 Fernet 加密，**上线后切勿随意更换**；
- `CORS_ORIGINS` 填正式域名（严禁 `*`）；`REPORT_BASE_URL` 填前端根地址；
- `POSTGRES_STATEMENT_CACHE_SIZE=100`（外接 PgBouncer 事务池时设 `0`）。

### 2.2 构建与发布命令（`deploy/scripts/`）

```bash
# 1) 构建并推送镜像仓库 / 或导出离线包（.tar.gz + .sha256）
./deploy/scripts/build.sh --tag v1.3.0 --registry registry.corp.local/qa --platform linux/amd64 --push
./deploy/scripts/build.sh --tag v1.3.0 --registry agent-eval --platform linux/amd64 --export deploy/dist

# 2) 标准化蓝绿发布（自动校验密钥 -> 升级前自动 pg_dump 备份 -> db-init 迁移 -> 新 API 探活切换 upstream_api.inc -> 拉起新 Worker 并 drain-old 软排空旧 Worker -> 更新 cron/frontend）
./deploy/scripts/release.sh deploy --version v1.3.0 --pull
./deploy/scripts/release.sh deploy --version v1.3.0 --pull --external-db       # 外部托管 PG/Redis
./deploy/scripts/release.sh deploy --version v1.3.0 --offline-bundle deploy/dist/agent-eval-v1.3.0.tar.gz
./deploy/scripts/release.sh deploy --version demo --build --demo --skip-backup # 全链路演示环境

# 3) 状态查询、回滚与数据库备份恢复
./deploy/scripts/release.sh status
./deploy/scripts/release.sh rollback --version v1.2.0
./deploy/scripts/backup-db.sh backup /data/backups/agent-eval
./deploy/scripts/backup-db.sh restore /data/backups/agent-eval/agent_eval_YYYYMMDD_HHMMSS.dump
```

边缘 HTTPS 终结模板见 `deploy/nginx/tls-gateway.conf.example`（宿主机网关保持 `WEB_BIND_HOST=127.0.0.1`）。

---

## 3. 单机 Kubernetes 快速上云（`deploy/k8s/base/`）

提供单节点即可一键拉起的极简 Kustomize 清单（`replicas: 1`，所有 Pod `runAsNonRoot: true`、`readOnlyRootFilesystem: true`、`capabilities.drop: [ALL]`、`seccompProfile: RuntimeDefault`）：

```bash
cp deploy/k8s/base/secret.example.yaml /tmp/ae-secret.yaml   # 替换全部 CHANGE_ME_* 占位
kubectl apply -f /tmp/ae-secret.yaml
kubectl apply -k deploy/k8s/base
kubectl wait --for=condition=complete job/db-init --timeout=600s
kubectl get pods -w
```

包含 `statefulset-postgres.yaml`（PG 18 `/var/lib/postgresql`）、`statefulset-valkey.yaml`（Valkey 9 AOF）、`job-db-init.yaml`、`deployment-api/worker-qa/worker-dev/cron/frontend.yaml`、`pvc.yaml`、`services.yaml` 与 `ingress.example.yaml`。

---

## 4. 无 Docker 单机 Linux 备选部署（systemd + Nginx）

1. **后端**：Python 3.14 虚拟环境 `pip install -e .`，配置 `backend/.env`（低权限 `DATABASE_URL` + 迁移用 `MIGRATION_DATABASE_URL`），执行 `python -m agent_eval.db.init_db` 完成建库与迁移；
2. **进程托管**：配置 4 个独立 `systemd` 服务单元（`agent-eval-api`、`agent-eval-worker-qa`、`agent-eval-worker-dev`、`agent-eval-cron`），以非 root 账号运行，Worker 设置 `TimeoutStopSec=1300`；
3. **前端与反代**：`cd frontend && npm ci && npm run build`，将 `dist/` 交由宿主机 Nginx 托管，反代 `/api/`（开启 WebSocket `Upgrade/Connection`）、`/mcp`（关闭 `proxy_buffering`，超时 `3600s`），阻断 `/metrics`（403）并配置 `pg_dump -Fc` 定时备份。

---

## 5. 统一日志目录、监控探针与核心参数速查

### 5.1 统一日志目录与排障

`release.sh` 自动初始化 `${LOG_HOST_DIR:-./logs}/{api,worker-qa,worker-dev,cron,init-db,frontend}`（后端属主 `10001:10001`，`frontend/` `0777` + `error.log` `0666` 供 cron 轮转清理）；默认单文件 100MB 分片、次日 gzip、保留 14 天、总量上限 2GB：

```bash
grep -h '"request_id": "a1b2c3d4"' logs/*/*.log
grep -h '"execution_id": 1024' logs/worker-*/*.log
tail -f logs/api/api-error-*.log
docker compose exec -T api python -m agent_eval.ops_cli cleanup-logs --dry-run --json
```

### 5.2 健康探针与可观测性

- **公开最小探针**（严禁暴露内部细节）：`GET /health/live`（仅事件循环存活）、`GET /health/ready`（PG + Valkey + 非摘流态返回 200，否则 503）、`GET /health`；
- **鉴权运维诊断**：`GET /api/v1/ops/health`（`ops:platform:read`，含缓存命中率与 EventBus 状态）、`GET /api/v1/ops/workers`（`ops:workers:read`，含容量、来源、在途数与 Trace 写盘指标）；
- **Prometheus 指标**：`METRICS_ENABLED=true` 开启内网 `GET /metrics`（Nginx 默认阻断公网访问）。

### 5.3 核心并发与运维环境变量速查

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `WORKER_CAPACITY_MODE` | `auto` | `auto` 按 cgroup 推导；`fixed` 直接取 `WORKER_MAX_CONCURRENCY` |
| `WORKER_MAX_CONCURRENCY` / `WORKER_FALLBACK_CONCURRENCY` / `WORKER_MIN_CONCURRENCY` | `500` / `20` / `10` | 硬上限 / 无 cgroup 回退 / 推导下限 |
| `WORKER_MEMORY_LIMIT` / `WORKER_MEMORY_HEADROOM_MB` / `WORKER_PER_CASE_MEMORY_MB` | 动态（最低 `2g`） / `512` / `8` | 容器内存规格（`release.sh` 按宿主机内存 15% 动态计算）与单在途用例估算 |
| `TRACE_WRITE_CONCURRENCY` / `LLM_JUDGE_MAX_CONCURRENCY` / `TELEMETRY_BACKFILL_CONCURRENCY` | `4` / `16` / `8` | Trace 写盘 / 裁判削峰 / 遥测阶段 B 并发上限 |
| `CASE_LEASE_SECONDS` / `CASE_LEASE_RENEW_SECONDS` / `CASE_HARD_TIMEOUT_SECONDS` | `60` / `15` / `1200` | 租约、批量续租周期与单用例硬超时 |
| `APPROVAL_TTL_DAYS` | `14` | 审批单自动过期天数（`USER_REGISTRATION` 不过期） |
| `CACHE_ENABLED` / `CACHE_AUTHZ_TTL_SECONDS` / `CACHE_ASSET_TTL_SECONDS` / `CACHE_STATS_TTL_SECONDS` | `true` / `60` / `120` / `30` | Valkey 多租户只读缓存开关与 TTL |
| `SLOT_LOSS_POLICY` / `LOG_FORMAT` / `METRICS_ENABLED` | `WARN` / `json` / `false` | 槽位丢失策略、结构化日志与指标开关 |
