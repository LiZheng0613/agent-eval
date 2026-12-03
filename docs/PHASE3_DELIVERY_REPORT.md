> **文档状态**：历史阶段报告，仅用于追溯当时交付。当前实现、版本与部署状态以 [`CURRENT_PROJECT_STATUS.md`](CURRENT_PROJECT_STATUS.md) 为准。
# Phase 3 交付报告：进程解耦、高并发流控与零停机热发布

> 阶段：Phase 3（对应 `docs/MULTI_TENANT_AGENT_PROMPT.md` v2.0 Task 3.1–3.4）
> 日期：2026-12-02
> 状态：代码完成，Checkpoint 3 全部命令已实跑通过，等待检查与提交
> 约束：R4 新增 `QUEUED`；R5 沿用 `ABORTED`；R13 保留 `batch_task` 既有租约并在 `execution_record` 叠加用例级抢占；R14 全部新增时间列为 naive `DateTime`

---

## 1. 本阶段交付范围

### Task 3.1 用例级抢占模型与心跳续租

| 交付项 | 实现位置 |
| :--- | :--- |
| `ExecutionStatus.QUEUED = "QUEUED"` | `backend/billing_qa/models/enums.py` |
| `claimed_by_worker_id` / `lease_until` / `reclaim_count` / `project_stage` | `backend/billing_qa/models/execution.py` |
| 部分索引 `ix_exec_claim_queue` / `ix_exec_lease_scan` | 同上 + 迁移 |
| Expand-only 迁移与存量 `project_stage` 回填 | `backend/migrations/versions/d5b8f3a1c7e2_phase3_case_queue_lease.py` |
| API 入队 QUEUED + Redis 唤醒 | `backend/billing_qa/services/engine/queue.py::request_task_start` |
| 15s 续租 / 60s 租约 | `queue.py::renew_lease` + `_run_claimed_case` |
| 硬超时 1200s → `ERROR(HARD_TIMEOUT)` | `core/config.py` + `queue.py::_mark_hard_timeout` |
| 孤儿回收：重排 QUEUED / 超限 `ERROR(WORKER_LOST)` | `queue.py::reclaim_orphans` |
| 批次原子收口 + 连续轮次复用 `_ensure_next_round` | `queue.py::finalize_task` |

### Task 3.2 同镜像四角色与双层并发流控

| 交付项 | 实现位置 |
| :--- | :--- |
| Worker 进程入口（注册表 / 抢占 / 续租 / 排空） | `backend/billing_qa/worker_main.py` |
| Cron 进程入口（调度 / 清理 / 孤儿回收） | `backend/billing_qa/cron_main.py` |
| API 多进程、生产不再启动进程内调度器 | `main.py` + `docker-entrypoint.sh` |
| 入口模式 `api / worker / cron / init-db / migrate / mock-*` | `backend/docker-entrypoint.sh` |
| Redis Worker 心跳 Hash（TTL 45s） | `core/control_store.py::register_worker` 等 |
| project / environment 级 Lua 原子并发槽位 | `core/control_store.py::acquire_concurrency_slot` / `release_concurrency_slot` |
| HTTP 连接池扩容 500/100 | `services/adapter/target_api.py`、`services/llm/client.py` |

### Task 3.3 长耗时用例「并存软排空」与运维 API

| 交付项 | 实现位置 |
| :--- | :--- |
| `SIGTERM` / `SIGUSR1` / Redis `DRAINING` 触发软排空 | `worker_main.py`、`queue.py::WorkerRunner` |
| 排空期间停止抢占、**绝不 cancel 在途用例**、`in_flight=0` 后退出码 0 | `queue.py::WorkerRunner.run` |
| `GET /api/v1/ops/workers` | `backend/billing_qa/api/v1/ops.py` |
| `POST /api/v1/ops/workers/{worker_id}/drain` | 同上 |
| `POST /api/v1/ops/workers/drain-old` | 同上 |
| OpsView「Worker 算力池」卡片 / 手动排空 | `frontend/src/views/OpsView.vue` |

### Task 3.4 容器编排与零停机 release.sh

| 交付项 | 实现位置 |
| :--- | :--- |
| `api` / `worker-qa` / `worker-dev` / `cron` 四角色 | `docker-compose.yml`、`docker-compose.prod.yml` |
| Worker `restart: on-failure` | 同上 |
| `ulimits.nofile=65535` + `trace_data:/data/traces` | 同上 |
| Nginx 动态上游 `upstream_api.inc` | `deploy/nginx/upstream_api.inc`、`frontend/nginx/default.conf.template` |
| API 蓝绿 + Worker 并存软排空 + 秒级返回 | `deploy/scripts/release.sh` |
| 容器内运维 CLI | `backend/billing_qa/ops_cli.py` |

---

## 2. 关键设计说明

1. **R13 两层租约解耦**：`batch_task.run_token` / `run_lease_until` 原样保留，负责批次与多轮链协调；`execution_record` 仅叠加用例级 `claimed_by_worker_id` / `lease_until` / `reclaim_count` / `project_stage`。Worker 用单表 `FOR UPDATE SKIP LOCKED` 抢占，不 JOIN `batch_task`。
2. **R14 时间口径**：`lease_until` 为 naive `DateTime`，写入统一 `billing_qa.db.base.now()`，避免 asyncpg aware/naive 混用。数据库实测类型为 `timestamp without time zone`。
3. **R5 终止语义**：任务终止沿用 `TaskStatus.ABORTED`；排队中的 QUEUED 行收口为 `ExecutionStatus.ABORTED`，不新造 `CANCELLED`。
4. **软排空不做取消**：`WorkerRunner.request_drain()` 只置事件并停止抢占；`run()` 在 `in_flight>0` 时 `asyncio.gather` 等待在途用例自然终态，`exit_code=0`。
5. **生产 / 单机双路径**：生产 compose 显式 `INLINE_WORKER_ENABLED=false`，API 只写 QUEUED 并由 Worker 抢占；本地开发与存量测试保持进程内执行器，避免单机无法运行，同时不改变既有 500+ 测试语义。
6. **硬超时**：执行协程超过 `CASE_HARD_TIMEOUT_SECONDS` 后先落 `ERROR(HARD_TIMEOUT)`，再取消协程并二次落库，防止 Executor 的 `CancelledError` 分支把状态改回 `ABORTED`。
7. **孤儿回收**：`cron` 每 30s 用 Redis 锁选主执行；空闲 Worker 也会兜底扫描。`reclaim_count < 2` 重排 QUEUED，否则 `ERROR(WORKER_LOST)`。
8. **批次收口**：最后一条用例终态后按 `task_id` 行锁检查 `QUEUED/RUNNING/PENDING`，无活跃行才推进 `COMPLETED` 或 `ABORTED`，并复用 `_ensure_next_round` 派发下一轮。

---

## 3. Checkpoint 3 验收结果（真实执行）

### 3.1 `python -m billing_qa.db.init_db`

```text
Running upgrade c4a7e2f9b1d3 -> d5b8f3a1c7e2, Phase 3 用例级抢占与 QUEUED 队列索引
数据库结构已升级到 head
数据表已创建/校验: 30 张
运行权限账号检查通过: billingqa_app
连通性校验通过: SELECT 1 -> 1
```

数据库列类型实测：

```text
claimed_by_worker_id:character varying:YES
lease_until:timestamp without time zone:YES
project_stage:character varying:YES
reclaim_count:integer:NO
ix_exec_claim_queue
ix_exec_lease_scan
```

### 3.2 专项测试

```text
python -m pytest -q tests/test_worker_claim_and_drain.py tests/test_task_resume.py tests/test_orphaned_executions.py
20 passed, 2 warnings in 18.24s
```

`tests/test_worker_claim_and_drain.py` 覆盖：

- 5 秒长耗时在途用例，第 1 秒触发 DRAINING；
- 旧 Worker 不再抢占第 2 条；
- 第 1 条最终 `PASS`（不是 `ABORTED`），旧 Worker `exit_code=0`；
- 新 Worker 抢占第 2 条并完成；
- `BatchTask` 原子收口 `COMPLETED`；
- 孤儿回收：第一次回 QUEUED，超限后 `ERROR(WORKER_LOST)`；
- 项目配额已满时 `claim_batch` 返回空。

### 3.3 全量测试

```text
python -m pytest -q
672 passed, 9 warnings in 146.74s (0:02:26)
```

> Phase 2 基线 665 条，本阶段新增 7 条 Worker/抢占/心跳/生产重试/中止用例。

### 3.4 静态检查

```text
python -m ruff check .
All checks passed!
```

### 3.5 前端构建

```text
cd frontend && npm run build
vue-tsc --noEmit && vite build
✓ built in 14.14s
```

### 3.6 发布脚本语法

```text
bash -n deploy/scripts/release.sh
bash -n OK

bash -n backend/docker-entrypoint.sh
entrypoint bash -n OK
```

### 3.7 编排静态校验

使用 Docker Compose v2.29.7 独立 CLI（无需 Docker daemon）执行 `config -q`：

```text
docker compose -f docker-compose.yml -f docker-compose.prod.yml config -q
→ exit 0

docker compose -f docker-compose.yml -f docker-compose.demo.yml config -q
→ exit 0

docker compose -f docker-compose.yml -f docker-compose.prod.yml -f docker-compose.external-db.yml config -q
→ exit 0（补齐 DATABASE_URL / REDIS_URL 后）
```

同时确认生产编排中 `worker-qa` / `worker-dev` 为 `restart: on-failure`，四个后端角色均带 `nofile` 与 `trace_data:/data/traces`。

### 3.8 真实容器实测（腾讯云 OpenCloudOS 9.6）

远程环境：腾讯云 OpenCloudOS 9.6 测试机，Docker `29.7.2` + Docker Compose `5.4.0`，3.6 GB 内存 + 2 GB swap。

构建与启动：

```text
docker compose -f docker-compose.yml -f docker-compose.demo.yml build
→ billing-qa/backend:v9.9.9-test
→ billing-qa/frontend:v9.9.9-test

docker compose ... up -d
→ postgres / redis / api / worker-qa / worker-dev / cron / frontend 全部健康
→ db-init: 30 张表、迁移到 head、billingqa_app 校验通过
```

Worker 注册表（真实 Redis）：

```text
b9c10b649393-...  ACTIVE  DEV  v9.9.9-test  0
390d3e5bb97b-...  ACTIVE  QA   v9.9.9-test  0
```

真实任务 E2E：

```text
login OK
projects: ask-bill-dev(1,DEV) / ask-bill-qa(2,QA) ...
task created: 1 RUNNING
task final: COMPLETED pass=1 fail=0
executions: [(1, 'PASS', 1, None)]
E2E OK
```

容器内软排空（SIGTERM 命中在途用例）：

```text
task: 4
in_flight_before_signal: True
signal: 0
final: COMPLETED pass=1 fail=0
executions: [('PASS', None)]
worker_state: exited 0
DRAIN E2E OK
```

Redis `DRAINING` 信号：

```text
POST /api/v1/ops/workers/{id}/drain → {"status":"DRAINING"}
14s 后 docker inspect → status=exited exit=0
```

`release.sh` 真实零停机发布：

```text
./deploy/scripts/release.sh deploy --version v9.9.9-test2
real 0m18.226s
→ API 蓝绿 bqb-api-v9.9.9-test2 健康
→ 新旧 Worker 并存，drain-old 排空 2 个旧版 Worker
→ 前端健康检查通过
→ 版本 v9.9.9-test2 deploy 成功（脚本返回 < 20s）
```

容器实测发现并修复的 Phase 3 问题：

1. 前端镜像缺少 `nginx/upstream_api.inc`，导致 `docker build` 失败；已补充镜像内默认上游文件。
2. Worker 心跳先写 `ACTIVE` 再读远端状态，会覆盖 ops 写入的 `DRAINING`，导致 Redis 排空信号失效；已改为先读后写，并补充回归测试。
3. 生产前端 `read_only` 下 `/etc/nginx/conf.d` tmpfs 未设 `mode=1777`，Nginx 无法生成 `default.conf`，导致 502；已修复。
4. `release.sh` 蓝绿容器使用 `docker run` 时未显式传 `DATABASE_URL` / `REDIS_URL`，会回退成迁移超管或 localhost；已补齐。
5. 国内构建补充 `PIP_INDEX_URL` / `NPM_REGISTRY` / `APT_MIRROR` / `APK_MIRROR` 构建参数（默认仍为官方源）。

### 3.8.1 生产分离模式专项补强

针对本轮审核的三个问题，补充实现并验证：

1. **并发槽位续期**：
   - 15s 续租循环同时续期 DB `lease_until` 与 Redis project/environment 槽位；
   - 槽位改为 ZSET（member=`worker_id:execution_id`，score=过期时间），正常用例持续续期，崩溃成员在下一次抢占时按 score 自动剪除；
   - 槽位 TTL 从 1800s 调整为 90s，崩溃后最多 90s 释放；
   - 真实 Redis 实测：`acquire=True`、同项目第二个 `acquire=False`、`renew=True`、释放后可再次获取。
2. **生产模式单用例重试**：
   - `INLINE_WORKER_ENABLED=false` 时 `retry_cases` 只落 `case_retry_request` 并发布唤醒，不再启动进程内 worker；
   - `WorkerRunner` 每轮调用 `promote_retry_requests`，把请求原子转为 QUEUED 执行行，完成后 `complete_retry_request` 收口 DONE；
   - 容器实测：FAIL 用例重试后产生 attempt 2（source=RETRY），任务最终 COMPLETED。
3. **全 QUEUED 任务终止**：
   - 容器实测停止 DEV Worker 后创建任务，确认执行行为 QUEUED；
   - 调用 abort → 任务与执行记录同时 ABORTED，无残留 QUEUED/RUNNING。
4. **生产启动防呆**：
   - `APP_ENV=prod` 且 `API_WORKERS>1` 时若 `INLINE_WORKER_ENABLED=true`，入口脚本与 `main.py` 双重拒绝启动；
   - 容器实测退出码 `1`，错误信息明确提示绕过 Worker 池配额与软排空。
5. **release.sh 容器参数复核**：
   - API / Worker 均挂载 `trace_data:/data/traces`；
   - `--ulimit nofile=65535:65535`；
   - Worker `--restart on-failure`；
   - `DATABASE_URL` 使用 `billingqa_app` 低权限账号，`REDIS_URL` 显式注入。

### 3.9 运行期抽查

运维路由已注册：

```text
/api/v1/ops/workers
/api/v1/ops/workers/{worker_id}/drain
/api/v1/ops/workers/drain-old
/api/v1/ops/workers/health
```

真实 Redis 验证 Worker 注册表与并发槽位：

```text
registered [('verify-worker', 'ACTIVE', 'vX')]
status DRAINING
slots True False True
```

含义：注册表写入后可读、DRAINING 状态可切换；项目槽位上限 1 时第二次借出被拒绝，归还后可再次借出。

---

## 4. 变更文件清单

### 后端

- `backend/billing_qa/models/enums.py`
- `backend/billing_qa/models/execution.py`
- `backend/migrations/versions/d5b8f3a1c7e2_phase3_case_queue_lease.py`
- `backend/billing_qa/core/config.py`
- `backend/billing_qa/core/control_store.py`
- `backend/billing_qa/services/engine/queue.py`（新增）
- `backend/billing_qa/services/engine/executor.py`
- `backend/billing_qa/services/engine/scheduler.py`
- `backend/billing_qa/worker_main.py`（新增）
- `backend/billing_qa/cron_main.py`（新增）
- `backend/billing_qa/ops_cli.py`（新增）
- `backend/billing_qa/api/v1/ops.py`（新增）
- `backend/billing_qa/api/v1/router.py`
- `backend/billing_qa/api/v1/tasks.py`
- `backend/billing_qa/main.py`
- `backend/billing_qa/services/adapter/target_api.py`
- `backend/billing_qa/services/llm/client.py`
- `backend/docker-entrypoint.sh`
- `backend/tests/test_worker_claim_and_drain.py`（新增）

### 部署

- `docker-compose.yml`
- `docker-compose.prod.yml`
- `docker-compose.demo.yml`
- `docker-compose.external-db.yml`
- `deploy/scripts/release.sh`
- `deploy/nginx/upstream_api.inc`（新增）
- `frontend/nginx/upstream_api.inc`（新增，镜像内默认上游）
- `deploy/.env.docker.example`
- `frontend/Dockerfile`
- `frontend/nginx/default.conf.template`
- `backend/Dockerfile`（国内镜像源构建参数）

### 前端

- `frontend/src/views/OpsView.vue`
- `frontend/src/api/index.ts`
- `frontend/src/types.ts`

---

## 5. 上线注意

1. 生产 `.env.docker` 必须显式 `INLINE_WORKER_ENABLED=false`（compose 已默认）。
2. `release.sh` 依赖 `deploy/nginx/upstream_api.inc` 的 bind mount；如自定义 compose 网络名，请确保 `COMPOSE_PROJECT_NAME` 与 `TRACE_VOLUME` 一致。
3. 旧 Worker 收到 DRAINING 后不会立即消失，会按 `CASE_HARD_TIMEOUT_SECONDS` 上限跑完在途用例；发布脚本不会等待，属于预期行为。
4. 已在腾讯云 OpenCloudOS 9.6 完成真实 Docker 构建、四角色启动、任务执行、SIGTERM/Redis 双通道软排空与 `release.sh` 蓝绿发布验证；本机仍不保留 Docker daemon。

---

**Checkpoint 3**：以上命令均已实跑通过。请检查后确认提交。
