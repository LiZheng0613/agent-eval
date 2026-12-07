# 并发治理重构计划：环境 / Provider / Worker / Trace 写入 / 控制面减负

> 状态：Draft（已结合代码现状完成架构评审修订），待确认后实施
> 范围：backend、frontend、deploy、docs
> 关联架构文档：[`docs/architecture/008-concurrency-governance-and-capacity.md`](docs/architecture/008-concurrency-governance-and-capacity.md)（`ARCH-008`）
> 目标：把“业务公平配额”、“下游保护”和“部署资源容量”彻底分层，消除高并发控制面放大与事务内排队隐患，让长阻塞任务可以安全地高并发运行

---

## 1. 结论与目标

当前系统把多类并发与资源保护混在一起，且在 200–500 长阻塞高并发场景下存在隐性瓶颈：

- 环境并发是全局 `ENVIRONMENT_CONCURRENCY_LIMIT=10`，无法按被测系统容量差异化配置；
- 项目默认最大并发是 5，环境又属于项目，导致环境槽位默认永远不会被先触发；
- Worker 并发是固定 `WORKER_MAX_CONCURRENCY=20`，与容器规格无关；
- 外部底座（`TelemetryProvider`）没有并发限制；
- Trace 的 JSON 序列化 + Zstd 压缩没有独立限流，且当前均在 **PostgreSQL 事务 + `FOR UPDATE` 行锁内写盘**，若直接加信号量会反向拖垮 DB 连接池；
- 每条在途用例各自每 2s 轮询一次 `_task_still_active`（每次开 DB 会话 + 5 条 `set_config` + 2 条 `SELECT`），200 并发单 Worker 仅中止轮询就会产生 ~700 SQL/s；
- `claim_batch` 仅按项目做 `LATERAL` 公平抽样，同项目下低并发环境会阻塞高并发环境并产生大量 `RUNNING → QUEUED` 软抢占写放大；
- 长阻塞用例集中返回时，除 Trace 写盘外，还会产生 LLM 裁判瞬时并发峰值，容易触发进程内熔断器导致整批 `JUDGE_UNAVAILABLE`。

本次改造目标：

1. **环境并发下沉到环境**：每个环境按对端系统容量单独设置，默认 10，并升级 `claim_batch` 按环境可用余量精准抽样防饥饿与写放大。
2. **Provider 并发下沉到底座**：在遥测调用层限制对共享外部底座的冲击，默认 20；补齐阶段 A/B 降级闭环与按超时推导 TTL。
3. **Worker 并发按容器规格自动推导**：区分「硬上限 `WORKER_MAX_CONCURRENCY`」与「无 cgroup 限制时的安全回退值 `WORKER_FALLBACK_CONCURRENCY`」，保证硬上限绝对不可被突破，保留 `fixed` 模式一键回滚。
4. **DB 事务与 Trace 重写盘解耦 + 独立写线程池限流**：重 CPU 的脱敏/序列化/压缩移出 DB 事务或受外层信号量控流，使用独立 `ThreadPoolExecutor` 避免与默认 `to_thread` 池争抢，彻底消除「锁内等信号量 → 连接池耗尽 → 租约失联」雪崩。
5. **高并发控制面减负**：`WorkerRunner` 进程级按 `task_id` 去重轮询终止态、合并 `_apply_rls` 的 5 条 `set_config` 为单条 SQL、并支持 Worker 级批量续租（`renew_leases_batch`），把 200–500 并发的常驻 DB 开销压低 1–2 个数量级。
6. **LLM 裁判集中返回保护**：增加进程级/模型级并发上限（`LLM_JUDGE_MAX_CONCURRENCY`），防止集中返回瞬间击穿 LLM 网关触发熔断。
7. **Ops 与 Prometheus 集群级可观测**：Worker 容量、推导来源、在途数、Trace 写入等待/在途、Provider 槽位获取/等待/超时经由 Valkey/Redis 注册表与指标键聚合暴露到 `/ops/workers` 与 `/metrics`。
8. 保持项目并发、任务并发的现有语义：它们是公平性和准入控制，不是下游容量。

非目标：

- 不做“一个项目一个 Worker”的项目级隔离；
- 不做自动扩缩容（HPA/KEDA）；
- 不改变端到端 At-Least-Once 执行语义；
- 本期不做跨执行的被测 Agent（`TargetApiAdapter`）全局连接池共享改造（留作后续优化项）。

---

## 2. 设计模型

| 维度 | 限制 | 保护对象 | 配置位置 | 默认值 |
|---|---|---|---|---|
| 下游保护 | 环境并发 | 对端被测系统 | `environment.max_concurrency` | 10 |
| 下游保护 | Provider 并发 | 外部遥测底座 | `telemetry_provider.max_concurrency` | 20 |
| 业务配额 | 项目最大并发 | 项目内公平性与总冲击 | `project.max_concurrency` | 5（上限放宽至 2000） |
| 业务配额 | 任务并发 | 单任务准入 | `batch_task.concurrency` | 3（上限放宽至 200） |
| 容器容量 | Worker 并发 | Worker 容器自身（内存/FD） | `WORKER_CAPACITY_MODE` + `WORKER_MAX_CONCURRENCY` / `WORKER_FALLBACK_CONCURRENCY` | 硬上限 500；回退 20 |
| 峰值削峰 | Trace 写入并发 | Worker CPU/内存与磁盘 I/O | `TRACE_WRITE_CONCURRENCY`（独立写线程池） | 4（2 vCPU）/ 8（4+ vCPU） |
| 峰值削峰 | LLM 裁判并发 | LLM 网关抗集中返回冲击 | `LLM_JUDGE_MAX_CONCURRENCY` | 16（0 表示不限） |

实际生效并发：

```text
单个用例实际并发 =
  min(
    环境并发 (environment.max_concurrency),
    项目最大并发 (project.max_concurrency),
    任务并发 (batch_task.concurrency),
    集群 Worker 总容量 (sum of effective_capacity)
  )

遥测调用并发 <= telemetry_provider.max_concurrency（跨环境共享，仅在调用底座期间持有）
单 Worker Trace 写盘并发 <= TRACE_WRITE_CONCURRENCY（不持有 DB 行锁排队）
单 Worker LLM 裁判并发 <= LLM_JUDGE_MAX_CONCURRENCY
```

重要语义：

- **环境槽位**代表“对端仍有一个未完成会话”，长阻塞等待期间**不能释放**；
- **Worker 并发**代表“本容器还能安全持有多少在途用例”，由容器 cgroup 内存与 FD 规格决定，且永远受 `WORKER_MAX_CONCURRENCY` 绝对封顶；
- **长阻塞等待**主要消耗 Socket 与少量对象内存，几乎不消耗 CPU；但高并发前提是**不能让每条在途用例各自高频轮询 DB**，也**不能让写盘信号量卡在 DB 事务行锁内**；
- **Provider 槽位**只在**真正调用外部底座**时持有，不在 Worker 抢占时持有。

---

## 3. 数据模型与迁移

### 3.1 Environment

文件：`backend/agent_eval/models/environment.py`

新增：

```python
max_concurrency: Mapped[int] = mapped_column(
    Integer,
    nullable=False,
    default=10,
    server_default=text("10"),
    comment="单环境并发上限，保护对端系统",
)
```

表级约束（添加到 `__table_args__`）：

```python
CheckConstraint(
    "max_concurrency >= 1 AND max_concurrency <= 1000",
    name="ck_environment_max_concurrency",
)
```

### 3.2 TelemetryProvider

文件：`backend/agent_eval/models/telemetry_provider.py`

新增：

```python
max_concurrency: Mapped[int] = mapped_column(
    Integer,
    nullable=False,
    default=20,
    server_default=text("20"),
    comment="单底座遥测调用并发上限，跨环境共享",
)
```

表级约束（添加到 `__table_args__`）：

```python
CheckConstraint(
    "max_concurrency >= 1 AND max_concurrency <= 1000",
    name="ck_telemetry_provider_max_concurrency",
)
```

### 3.3 Alembic 迁移

- 当前 head：`g1a2b3c4d5e6`（`g1a2b3c4d5e6_arch007_notification_subscriptions.py`）
- 新增 revision，`down_revision = "g1a2b3c4d5e6"`
- `environment.max_concurrency`：`server_default="10"`，`nullable=False`
- `telemetry_provider.max_concurrency`：`server_default="20"`，`nullable=False`
- 添加 `ck_environment_max_concurrency` 与 `ck_telemetry_provider_max_concurrency`
- `downgrade` 删除约束与列
- 验证：`alembic upgrade head`、`alembic downgrade -1`、`alembic upgrade head`、`alembic check`（确保零元数据漂移）

---

## 4. 后端改动

### 4.1 环境 Schema / API

文件：

- `backend/agent_eval/schemas/environment.py`
- `backend/agent_eval/api/v1/environments.py`
- `backend/agent_eval/api/v1/serializers.py`

改动：

- `EnvironmentBase` / `EnvironmentCreate` / `EnvironmentUpdate` / `EnvironmentOut` 增加 `max_concurrency: int = Field(default=10, ge=1, le=1000)`（Update 为 `int | None = Field(default=None, ge=1, le=1000)`）；
- `env_to_out` 按 `EnvironmentOut.model_fields` 自动序列化，确认新字段被包含；
- 创建环境未传时使用 `10`；更新环境允许单独修改并发，不影响其他字段；
- `timeout_seconds` 上限从 `600` 放宽到 `3600`（默认仍 `60`），支持单轮长阻塞接口，并在文档与前端提示多轮总耗时需小于 `CASE_HARD_TIMEOUT_SECONDS`。

### 4.2 环境协作语义

文件：

- `backend/agent_eval/api/v1/environment_collab.py`
- `frontend/src/views/SettingsView.vue`
- `backend/agent_eval/mcp/tools/...`（`manage_environment` 文档与参数透传）

规则：

- `clone-template`：新建环境使用默认 `10`，不复制模板环境的并发（协议模板只承载协议结构）；
- `sync-protocol`：只覆盖协议字段，**不覆盖** `max_concurrency`；
- 前端“复制环境”：复制 `max_concurrency`；
- L2 资产 Fork / 协作（`TelemetryProvider`）：`_copy_columns` 会自动带上 `max_concurrency`，确认跳过列表中没有它；
- MCP `manage_environment` / `manage_telemetry_provider`：payload 透传 `max_concurrency`，更新工具文档与示例。

### 4.3 队列按环境上限抢占与防队头阻塞

文件：`backend/agent_eval/services/engine/queue.py`

现状问题：

- `_eligible_environments(..., settings.environment_concurrency_limit)` 使用全局固定值；
- `claim_batch` 预检、申请槽位与 `ClaimedCase.environment_limit` 全部固定为全局值；
- `_claim_candidates` 仅按 `project_id` 做 `LATERAL` 抽样且按 `ExecutionRecord.id ASC` 排序——当同项目下存在低并发环境 A（如上限 2，排队 500 条旧用例）与高并发环境 B（上限 100，排队 100 条新用例）时，只要 A 有 1 个空位就会捞出大量 A 行标记 `RUNNING` 再回滚为 `QUEUED`，造成严重写放大并饿死环境 B。

改动：

1. `_eligible_environments(db, project_ids)` 改为查询各环境的 `Environment.max_concurrency`，返回 `dict[int, int]`（`env_id -> max_concurrency`，仅保留 DB `RUNNING` 数 `< max_concurrency` 的环境）。
2. Redis 预检改为同时计算 `env_avail: dict[int, int]`：
   ```python
   avail = await control_store.available_concurrency_slots(
       "environment", env_id, env_limit
   )
   ```
   过滤掉 `avail <= 0` 的环境；非降级模式下记录每个环境的精确余量 `env_avail[env_id]`。
3. **消除同项目跨环境队头阻塞与写放大**：
   - 在 `_claim_candidates`（或候选过滤阶段）增加按 `(project_id, environment_id)` 的公平抽样与单环境上限截断：每个环境的候选行不超过 `env_avail[env_id]`（降级模式回退保守上限），避免低并发环境把高并发环境的候选窗口吃光；
   - `scan_limit` 结合项目余量与环境余量之和的最小值收敛：`effective_avail = min(sum(project_avail.values()), sum(env_avail.values()) + no_env_budget)`。
4. 申请槽位使用环境自身配置：
   ```python
   await control_store.acquire_concurrency_slot(
       "environment",
       env_id,
       env_limit,  # 来自 environment.max_concurrency
       settings.concurrency_slot_ttl_seconds,
       holder,
   )
   ```
5. `ClaimedCase.environment_limit` 保存抢占时快照：
   - 续租与释放继续使用快照，运行中修改环境配置**不中断在途用例**；
   - 新用例抢占立即按最新 `environment.max_concurrency` 生效。
6. 兼容与内联模式说明：
   - `ENVIRONMENT_CONCURRENCY_LIMIT` 保留为配置字段，仅作为兜底/回退并标注 deprecated；
   - 明确说明 `INLINE_WORKER_ENABLED=true` 仅限本地单机开发与历史单测兼容，生产统一走独立 Worker 队列链路。

### 4.4 高并发控制面减负（200–500 并发必备）

文件：

- `backend/agent_eval/services/engine/queue.py`
- `backend/agent_eval/db/session.py`

现状瓶颈：

- 当前每条在途用例的 `_renew_loop` 每 `ABORT_POLL_SECONDS=2.0s` 独立调用 `_task_still_active(task_id)`，打开一次 DB 会话并执行 2 条 `SELECT`；
- `db/session.py` 的 `_apply_rls` 在 `after_begin` 中串行执行 5 条独立 `SELECT set_config(...)`；
- 单 Worker 200 并发时，仅中止轮询就会产生 **100 次会话/秒 ≈ 700 条 SQL/秒**。

改动：

1. **合并 `_apply_rls` 的 5 次往返为 1 条 SQL**：
   参照同文件 `apply_rls_context()`，在 `_apply_rls` 中用单条 `SELECT set_config(...), set_config(...), ...` 一次性设置 5 个事务级 GUC，立刻减少全系统每次事务 4 次网络往返。
2. **Worker 级按 `task_id` 去重汇总终止态监控**：
   - 在 `WorkerRunner` 内维护单一后台协程 `_control_poll_loop`（间隔 `ABORT_POLL_SECONDS=2.0s`）：
     - 收集当前 `_in_flight` 中所有在途用例的**去重 `task_id` 集合**；
     - 先查 Valkey/Redis 控制位，再对剩余活跃 `task_id` 用**单条 `SELECT id, status, control_state FROM batch_task WHERE id = ANY(...)`** 批量复核；
     - 命中终止态（`ABORTING` / `ABORTED` / 非 `RUNNING`）时，直接触发该任务名下所有在途协程的取消事件；
   - `_renew_loop` 不再每 2s 各自开 DB 会话查询 `BatchTask`，仅关注租约与槽位续期。
3. **Worker 级批量租约续期（`renew_leases_batch`）**：
   - 新增批量续租函数：单条 SQL 按 `(id, reclaim_count)` 条件批量更新本 Worker 全部在途用例的 `lease_until`，并返回实际续租成功的 `id` 集合；未命中的 `id` 立即触发对应协程取消（保留 `reclaim_count` 围栏语义 100% 不变）；
   - 将 200 并发下每 15s 的 200 次 `UPDATE` 收敛为 **1 次批量 `UPDATE`**。

### 4.5 Provider 并发限流与阶段 A/B 闭环

文件：

- `backend/agent_eval/services/telemetry/slot.py`（新增）
- `backend/agent_eval/services/engine/executor.py`
- `backend/agent_eval/services/telemetry/scheduler.py`
- `backend/agent_eval/services/telemetry/runner.py`
- `backend/agent_eval/services/telemetry/client.py`
- `backend/agent_eval/schemas/telemetry.py`
- `backend/agent_eval/api/v1/telemetry_providers.py`

实现方式：**在遥测调用层限流，不在 Worker 抢占层限流。**

1. **新增上下文管理器 `provider_slot`**：
   ```python
   @asynccontextmanager
   async def provider_slot(
       provider_id: int,
       limit: int,
       holder: str,
       *,
       timeout_seconds: float,
       wait_seconds: float = 0.0,
   ) -> AsyncIterator[bool]:
       ...
   ```
   - 使用 `control_store.acquire_concurrency_slot("provider", provider_id, limit, ttl, holder)`；
   - `holder` 全局唯一，例如 `telemetry:{worker_or_cron_id}:{execution_id}:{attempt}:{uuid4().hex[:8]}`；
   - **TTL 按本次调用实际超时推导**：`ttl = max(60, int(timeout_seconds * 2 + 30))`（阶段 A 用 `sync_timeout_seconds`，阶段 B 用 `telemetry_async_timeout_seconds`，避免长回填在调用未结束前槽位提前过期）；
   - `wait_seconds > 0` 时带抖动短轮询等待，超时返回 `False`（不抛异常）；退出 `finally` 无条件释放槽位。
2. **拿不到槽位时的分级策略与状态机闭环**：
   - **阶段 A 同步遥测**（`executor._run_telemetry_sync`）：
     - 若底座开启了异步回填（`async_enabled=True`）：`wait_seconds=0.0`，拿不到槽位立即降级标记 `PENDING` + `next_retry_at = now() + delays[0] + random_jitter`，**绝不阻断主判分 SLA**；
     - **特殊情况补齐（仅同步、无异步管线的 `GENERIC_HTTP` 等）**：允许极短等待（如 `wait_seconds=min(1.0, sync_timeout * 0.5)`）；若仍拿不到槽位，标记 `PENDING` 并在冷盘根键记录 `"pending_sync_fallback": True`，阶段 B（`telemetry/scheduler.py`）识别该标记后补跑 `collect_session_sync`，彻底消除「未开 `async_detail_pipeline` 时阶段 B 直接误标 `ENRICHED` 导致同步轨道丢失」的断层。
   - **阶段 B 后台回填**（`telemetry/scheduler.py`）：
     - 拿不到 Provider 槽位时本轮跳过，**不递增 `telemetry_attempts`**（不消耗最大重试次数），同时将 `telemetry_next_retry_at` 顺延 `5~15s`（带随机抖动），防止某一个拥塞底座的记录长期占满 `LIMIT 50` 候选窗口导致其他底座饥饿；
     - 阶段 B 保持有界并发（例如按配置 `TELEMETRY_BACKFILL_CONCURRENCY=4` 并发处理不同候选，受 `provider_slot` 与锁截止时间双重保护），提升集中降级后的积压消化速度。
   - **手动探活 / 手工重拉**（`telemetry_providers.py` / `telemetry/refresh`）：
     - 短暂等待（如 `wait_seconds=2.0`），超时返回 `429 Too Many Requests` 友好提示。
3. **关于 `telemetry/client.py` 连接池的正确语义**：
   - 现状 `managed_client` 是**单次采集生命周期内新建并关闭的临时 `httpx.AsyncClient`**，其 `max_connections=20` 仅限制**单次插件调用内部并发子请求数**（并非跨执行的全局共享连接池）；
   - 本期不误将其与跨执行的 `provider.max_concurrency` 混为一谈：配置项明确命名为 `TELEMETRY_CLIENT_MAX_CONNECTIONS=20`（单次调用内最大连接数）；跨执行的进程级 `httpx.AsyncClient` 复用池涉及 mTLS 证书轮换与配置热更新失效，纳入后续演进（并在文档中注明单次调用新建 TLS 连接在 20+ Provider 并发时的压测观测点）。
4. **指标采集（经 Redis 聚合，避免 Worker/Cron 孤岛）**：
   - 采集 `provider_slot_acquire_total`、`provider_slot_timeout_total`、`provider_slot_wait_ms_sum` / `count`，通过 Redis 轻量 Hash 指标键汇总，由 API `/metrics` 统一暴露（详见 §4.8）。

### 4.6 Worker 自动容量推导

新增文件：`backend/agent_eval/services/engine/capacity.py`

配置新增（`backend/agent_eval/core/config.py`）：

```env
WORKER_CAPACITY_MODE=auto              # auto | fixed
WORKER_MAX_CONCURRENCY=500             # 绝对硬上限（auto / fixed / fallback 均不可超过）
WORKER_FALLBACK_CONCURRENCY=20         # 读不到有效 cgroup 内存上限时的安全默认值
WORKER_MIN_CONCURRENCY=10              # auto 推导下限（仍受 WORKER_MAX_CONCURRENCY 封顶）
WORKER_MEMORY_HEADROOM_MB=512          # 给 Python 运行时/依赖/碎片预留的内存余量
WORKER_PER_CASE_MEMORY_MB=8            # 单用例内存预算，需按压测数据校准
WORKER_SOCKETS_PER_CASE=2              # 对端 + LLM/遥测 Socket 估算
TRACE_WRITE_CONCURRENCY=4              # 2 vCPU 默认 4；4 vCPU 以上建议 8~16
TELEMETRY_CLIENT_MAX_CONNECTIONS=20    # 单次遥测客户端内部连接上限
TELEMETRY_BACKFILL_CONCURRENCY=4       # Cron 阶段 B 异步回填并发度
LLM_JUDGE_MAX_CONCURRENCY=16           # 单 Worker 裁判 LLM 最大并发（0 表示不限）
```

自动推导公式（**严格保证 `WORKER_MAX_CONCURRENCY` 为绝对上限**）：

```text
1. fixed 模式：
   effective = max(1, WORKER_MAX_CONCURRENCY)
   capacity_source = "fixed"

2. auto 模式读取 cgroup 内存上限：
   - cgroup v2: /sys/fs/cgroup/memory.max（值为 "max" 或 >= 1<<60 视为无限制）
   - cgroup v1: /sys/fs/cgroup/memory/memory.limit_in_bytes（>= 1<<60 视为无限制）
   - 若读不到有效限制：
       base_capacity = WORKER_FALLBACK_CONCURRENCY
       capacity_source = "fallback"
   - 若读到有效限制 memory_limit_mb：
       usable_mb       = max(0, memory_limit_mb - WORKER_MEMORY_HEADROOM_MB)
       memory_capacity = usable_mb // WORKER_PER_CASE_MEMORY_MB
       fd_capacity     = max(1, (nofile - 128) // WORKER_SOCKETS_PER_CASE)
       raw_capacity    = min(memory_capacity, fd_capacity)
       base_capacity   = max(WORKER_MIN_CONCURRENCY, raw_capacity)
       capacity_source = "cgroup_v2" | "cgroup_v1"

3. 绝对硬上限封顶（防止运维应急调小 WORKER_MAX_CONCURRENCY < MIN 时被反向抬高）：
   effective = max(1, min(WORKER_MAX_CONCURRENCY, base_capacity))
```

说明：

- **不要用 DB 池大小作为 Worker 硬上限**（前提是已按 §4.4 完成控制面减负与 §4.7 完成 Trace 写盘和 DB 事务解耦）；
- 启动期 DB 连接池健康检查：检查实际生效的 `settings.postgres_pool_size`（注意：`WORKER_POSTGRES_POOL_SIZE` 只是 `docker-compose.yml` 映射到容器内 `POSTGRES_POOL_SIZE` 的外层变量，应用内字段名为 `settings.postgres_pool_size`）；
  - 建议池大小 `recommended_pool = min(32, max(8, effective // 10))`；
  - 若 `settings.postgres_pool_size + settings.resolved_postgres_max_overflow < recommended_pool`，启动日志打印 `WARNING` 提示调优；
- 生产容器建议默认配置 `MALLOC_ARENA_MAX=2`，抑制多协程 + 线程池下 glibc arena 内存碎片膨胀。

接入：

- 文件：`backend/agent_eval/worker_main.py`（注意真实路径在包根目录，而非 `services/engine/`）；
- 启动时调用 `resolve_worker_capacity()` 并传入 `WorkerRunner`；
- 启动日志打印结构化字段：
  ```text
  effective_capacity=187 capacity_source=cgroup_v2
  memory_limit_mb=2048 headroom_mb=512 per_case_memory_mb=8
  fd_limit=65535 db_pool_size=12 db_max_overflow=10
  trace_write_concurrency=4 llm_judge_max_concurrency=16
  ```
- `WorkerRunner._registry_payload` 增加：
  - `max_concurrency`（配置硬上限）
  - `effective_capacity`（实际生效容量）
  - `capacity_source`（`cgroup_v2` / `cgroup_v1` / `fallback` / `fixed`）
  - `memory_limit_mb`
  - `per_case_memory_mb`
  - `db_pool_size`
  - `trace_write_concurrency`
  - `trace_write_inflight` / `trace_write_wait_ms_avg`（最新心跳窗口观测）
- `ops.py:_worker_out` 透传上述字段；`/ops/workers` 汇总增加 `total_capacity` 与 `total_in_flight`（按在线 `ACTIVE` Worker 统计）。

### 4.7 Trace 写入解耦与独立限流

文件：

- `backend/agent_eval/services/storage/trace_store.py`
- `backend/agent_eval/services/engine/executor.py`
- `backend/agent_eval/services/telemetry/scheduler.py`

核心改造（解决「事务内等信号量拖死 DB 池」与「默认 `to_thread` 池争抢」两大隐患）：

1. **DB 事务与 Trace 写盘信号量解耦**：
   - **关键约束**：绝不允许大量协程先借用 DB 连接 + 持有 `FOR UPDATE` 行锁，再在事务内部排队等待 `TraceFileStore` 写入信号量！
   - 改造 `_save_turn`、`_save_telemetry_payload`、`_finalize`（`executor.py`）与 `_commit_result`（`telemetry/scheduler.py`）：
     - 方案：在**获取 `SessionLocal()` 之前**先通过 `async with trace_store.write_permit():` 获取写入许可（或将脱敏/序列化/压缩等重 CPU 工作放在事务外执行并受许可限流），拿到许可后再短借 DB 会话校验围栏并落盘提交；
     - 这样任意时刻最多只有 `TRACE_WRITE_CONCURRENCY` 个写盘协程会同时进入 DB 事务，其余排队协程**零占用 DB 连接与行锁**，彻底保护租约续期与队列抢占。
2. **独立有界写线程池 + 按事件循环懒绑定信号量**：
   - `TraceFileStore` 是模块级单例，信号量按 `asyncio.get_running_loop()` 通过 `WeakKeyDictionary` 懒初始化（防止 pytest 多事件循环报 loop mismatch）；
   - 写盘（`save_execution_trace` / `write_turn_payload`）提交到 `TraceFileStore` 专属的 `ThreadPoolExecutor(max_workers=settings.trace_write_concurrency, thread_name_prefix="trace-write")`，不再与 `read_execution_trace` 及其他 `asyncio.to_thread` 任务争抢只有 `min(32, cpu_count + 4)` 个线程的默认池；
   - `append_or_save_execution_trace` 直接委托 `save_execution_trace`，许可只在单一入口或支持可重入计数（避免嵌套调用死锁）；
   - 进程退出钩子（`worker_main.py` / `main.py` / `cron_main.py`）优雅关闭写线程池。
3. **可观测埋点**：
   - 统计 `trace_write_wait_ms`、`trace_write_inflight`、`trace_write_total`，暴露给 `WorkerRunner._registry_payload` 及集群指标。

### 4.8 LLM 裁判并发保护与集群可观测聚合

文件：

- `backend/agent_eval/services/llm/client.py`
- `backend/agent_eval/services/engine/judge.py`
- `backend/agent_eval/core/metrics.py`
- `backend/agent_eval/core/control_store.py`
- `backend/agent_eval/api/v1/ops.py`

改动：

1. **LLM 裁判并发信号量**：
   - 在 `judge.py`（或 `LLMClient` 裁判入口）增加按事件循环懒初始化的进程级信号量 `LLM_JUDGE_MAX_CONCURRENCY`（默认 `16`，`0` 表示不限制）；
   - 当 200 条长阻塞用例集中返回时，裁判调用被平滑削峰至 16 并发，避免瞬间打爆 LLM 网关并发并触发 5 次连续失败熔断（`LLMCircuitOpenError`）。
2. **跨进程 Prometheus 指标聚合**：
   - 因 Worker / Cron 不暴露 HTTP 端口，新增指标不能仅停留在进程内全局变量：
     - Worker 维度指标（`effective_capacity`、`in_flight`、`trace_write_inflight`、`trace_write_wait_ms`）随 Worker 心跳写入 Valkey 注册表，由 [metrics.py](file:///d:/project/batch_test/backend/agent_eval/core/metrics.py) 抓取时聚合输出；
     - Provider 槽位指标（`provider_slot_acquire_total`、`provider_slot_timeout_total`、`provider_slot_wait_ms_sum`）由 Worker / Cron 通过 `control_store.incr_metric(...)` 写入 Valkey 轻量 Hash（带 TTL），由 API `/metrics` 聚合输出。

### 4.9 项目 / 任务上限放宽

文件：

- `backend/agent_eval/api/v1/workspaces.py`
- `backend/agent_eval/schemas/task.py`
- 前端相应表单

改动：

- `ProjectCreate` / `ProjectUpdate` 的 `max_concurrency` 从 `le=200` 放宽到 `le=2000`（默认仍为 `5`）；
- `BatchTask` 的 `concurrency` 从 `le=20` 放宽到 `le=200`（默认仍为 `3`）；
- 前端输入框 `max` 同步更新，且任务并发填写 `> 20` 时展示醒目提示（提醒确认目标环境容量，并以环境并发作为下游保护兜底）。

---

## 5. 前端改动

### 5.1 环境设置

文件：

- `frontend/src/types.ts`
- `frontend/src/api/index.ts`
- `frontend/src/api/onboarding.ts`
- `frontend/src/views/SettingsView.vue`

改动：

- `Environment` / `EnvironmentPayload` 增加 `max_concurrency`；
- 新建/编辑弹窗增加“并发上限”，默认 `10`，范围 `1–1000`；
- `timeout_seconds` 输入上限同步放宽至 `3600`（附提示：长阻塞任务需确保多轮总耗时小于集群 `CASE_HARD_TIMEOUT_SECONDS`）；
- 提示文案：
  ```text
  并发上限用于保护对端系统；实际生效并发同时受项目并发、任务并发、Worker 池总容量约束。
  ```
- 列表/详情展示 `并发 10` 标签；
- 复制环境时复制 `max_concurrency`；从协议模板克隆时重置为默认 `10`。

### 5.2 外部底座

文件：`frontend/src/views/components/TelemetryProvidersPanel.vue`

改动：

- `TelemetryProvider` 类型增加 `max_concurrency`；
- 新建/编辑表单增加“并发上限”，默认 `20`，范围 `1–1000`；
- 表格/详情展示该值；文案说明该限制跨环境共享，仅在调用遥测接口期间占用。

### 5.3 Ops Worker 池

文件：

- `frontend/src/views/OpsView.vue`
- `frontend/src/types.ts`

改动：

- `WorkerInfo` 增加 `max_concurrency`、`effective_capacity`、`capacity_source`、`memory_limit_mb`、`db_pool_size`、`trace_write_concurrency`、`trace_write_inflight`；
- 表格增加“容量 / 在途 / 利用率 / 来源 / Trace 写入”；
- 汇总区显示平台总容量 `total_capacity` 与总利用率；
- 对 `in_flight / effective_capacity > 0.85` 的行做黄色预警提示。

### 5.4 项目设置

文件：`frontend/src/views/ProjectSettingsView.vue`

改动：

- “最大并发”输入上限改为 `2000`；
- 增加说明：项目并发是公平性与总冲击上限，不是 Worker 容器容量；
- 提示：如果项目并发小于环境并发，实际会在项目层先限流，环境上限不会先触发。

### 5.5 任务表单

文件：

- `frontend/src/views/components/TaskCreateModal.vue`
- `frontend/src/views/components/TaskRuntimeConfigModal.vue`
- `frontend/src/views/CasesView.vue`

改动：

- 任务并发 `max` 同步从 `20` 改为 `200`，保持默认 `3` 不变；
- 输入值 `> 20` 时显示温和提醒（说明受目标环境并发与项目并发约束）。

---

## 6. 配置与部署

### 6.1 配置模板

文件：

- `deploy/.env.docker.example`
- `docker-compose.yml`
- `deploy/k8s/base/configmap.yaml`
- `deploy/k8s/base/deployment-worker-qa.yaml` / `deployment-worker-dev.yaml`
- `backend/.env.example`

新增：

```env
WORKER_CAPACITY_MODE=auto
WORKER_MAX_CONCURRENCY=500
WORKER_FALLBACK_CONCURRENCY=20
WORKER_MIN_CONCURRENCY=10
WORKER_MEMORY_HEADROOM_MB=512
WORKER_PER_CASE_MEMORY_MB=8
WORKER_SOCKETS_PER_CASE=2
TRACE_WRITE_CONCURRENCY=4
TELEMETRY_CLIENT_MAX_CONNECTIONS=20
TELEMETRY_BACKFILL_CONCURRENCY=4
LLM_JUDGE_MAX_CONCURRENCY=16
MALLOC_ARENA_MAX=2
```

保留并标注 deprecated：

```env
# Deprecated：仅作旧配置兼容与兜底，实际抢占已下沉至 environment.max_concurrency
ENVIRONMENT_CONCURRENCY_LIMIT=10
```

### 6.2 容器资源与优雅停机联动

- K8s Worker 默认 `2 vCPU / 2Gi`；Docker Compose 同步补充可选的 `WORKER_MEMORY_LIMIT`（如默认 `2g`），避免无 cgroup 限制长期落入 `fallback`；
- 单 Worker 稳定跑 200+ 并发建议 `4Gi` 内存；500 并发优先多副本（如 `4 副本 × 125`）；
- `WORKER_POSTGRES_POOL_SIZE`（映射为容器内 `POSTGRES_POOL_SIZE`）当前 compose 默认 `6`，200+ 并发建议调至 `16–24`，并核对 PG `max_connections` 蓝绿双倍期预算；
- 保持 `nofile=65535` 与 `MALLOC_ARENA_MAX=2`；
- **硬超时与优雅停机联动红线**：默认保持 `CASE_HARD_TIMEOUT_SECONDS=1200` 与 `stop_grace_period: 1300s` / `terminationGracePeriodSeconds: 1300`；若长阻塞集群调大 `CASE_HARD_TIMEOUT_SECONDS`（如 `1800` 或 `3600`），**必须同步调大** `stop_grace_period` / `terminationGracePeriodSeconds` 至 `>= CASE_HARD_TIMEOUT_SECONDS + 100s`。

### 6.3 文档

- 新增：[`docs/architecture/008-concurrency-governance-and-capacity.md`](docs/architecture/008-concurrency-governance-and-capacity.md)（`ARCH-008`）
- 同步更新：
  - [`docs/README.md`](docs/README.md)（登记 `ARCH-008`）
  - [`docs/architecture/005-stack-modernization-caching-and-worker-resilience.md`](docs/architecture/005-stack-modernization-caching-and-worker-resilience.md)（补充指向 `ARCH-008` 的并发治理与控制面减负演进说明）
  - [`docs/architecture/006-auth-pipeline-and-telemetry-extensibility.md`](docs/architecture/006-auth-pipeline-and-telemetry-extensibility.md)（补充 `TelemetryProvider.max_concurrency` 与调用层槽位治理引用）
  - 实施完成后同步更新 `README.md` 与 `docs/guides/003-container-release.md` 的生产运维参数表。

---

## 7. 容量建议

### 7.1 Little's Law 吞吐公式

```text
所需并发 ≈ 每小时任务数 ÷ 3600 × 平均单任务耗时（秒）
```

按平均耗时 300 秒：

| 目标吞吐 | 所需并发 |
|---:|---:|
| 100 条/小时 | 8 |
| 500 条/小时 | 42 |
| 1000 条/小时 | 83 |
| 2000 条/小时 | 167 |
| 3000 条/小时 | 250 |
| 6000 条/小时 | 500 |

### 7.2 2Gi Worker 参考（含 `MALLOC_ARENA_MAX=2`）

| 单用例内存预算 | 2Gi 容器理论容量（512MB headroom） | 建议实际值 |
|---:|---:|---:|
| 2 MB | ~750 | 300–500 |
| 4 MB | ~380 | 200–300 |
| 8 MB | ~190 | 100–150 |
| 16 MB | ~95 | 50–80 |

建议：

- 单 Worker 先跑 100–200；
- 需要 500 并发优先 `3–5 个副本 × 100–150`；
- `TRACE_WRITE_CONCURRENCY` 2 vCPU 设 `4`、4 vCPU 设 `8`，并用独立写线程池压住返回峰值；
- `LLM_JUDGE_MAX_CONCURRENCY` 按上游裁判 LLM 网关承载力设置（默认 `16`）；
- `WORKER_PER_CASE_MEMORY_MB` 必须以实测 RSS 峰值校准，不要长期沿用估算值。

### 7.3 长阻塞任务

- 环境 `timeout_seconds` 必须大于最长单轮等待（如 600–900）；
- `CASE_HARD_TIMEOUT_SECONDS` 保持全局默认 `1200`，仅长阻塞集群按需调整到 `1800–3600` 并同步调大 `stop_grace_period` / `terminationGracePeriodSeconds`；
- 超时调大后，故障请求占用槽位更久，必须配合探活、重试上限和告警；
- 阻塞等待期间环境槽位不释放，因为它代表对端仍在处理。

---

## 8. 测试计划

### 8.1 后端单元 / 集成

新增或更新：

- `backend/tests/test_environment_concurrency.py`
  - 环境字段默认值 / 范围校验（1–1000）与 `timeout_seconds`（最大 3600）；
  - 环境 A 限制 1、环境 B 限制 5，同项目下环境 A 排队 100 条不阻塞环境 B，且 `claim_rollback_total` 不放大；
  - 修改环境上限后，新用例立即生效、在途用例保持快照不中断。
- `backend/tests/test_provider_concurrency.py`
  - 两个环境绑定同一 Provider，Provider 限制 1 时串行；
  - 槽位正常释放、异常释放、TTL 按阶段 A/B 超时推导；
  - 阶段 A 降级 `PENDING` 不影响主判分；仅同步（无异步管线）的 `GENERIC_HTTP` 降级后可被阶段 B 补拉；
  - 阶段 B 拿不到槽位跳过时不递增 `telemetry_attempts` 并顺延 `next_retry_at`。
- `backend/tests/test_worker_capacity.py`
  - 伪造 cgroup v2（数值与 `"max"`）与 cgroup v1（数值与超大值）；
  - `auto` / `fixed` / `fallback`（验证 `fallback` 走 `WORKER_FALLBACK_CONCURRENCY` 而非 `500`）；
  - 验证 `WORKER_MAX_CONCURRENCY < WORKER_MIN_CONCURRENCY` 时以硬上限为准；
  - `registry_payload` 字段与 `settings.postgres_pool_size` 警告日志断言。
- `backend/tests/test_trace_write_limit.py`
  - 并发写入不超过 `TRACE_WRITE_CONCURRENCY`，运行在独立写线程池；
  - 无嵌套调用死锁（`append_or_save_execution_trace` → `save_execution_trace`），多事件循环下信号量不报错；
  - 验证高并发写盘排队时不占用 DB 连接池（低 `pool_size` 下模拟 50 并发写盘 + 租约续期不超时）。
- `backend/tests/test_worker_control_plane_scale.py`
  - 验证 50+ 在途用例同属 1 个任务时，2s 控制面轮询合并为单次按 `task_id` 查询；
  - 验证批量续租 `renew_leases_batch` 保留 `reclaim_count` 围栏语义。
- 更新 `backend/tests/test_worker_takeover_resilience.py` 等使用全局环境上限的测试。

### 8.2 迁移

- `alembic upgrade head`
- `alembic downgrade -1`
- `alembic upgrade head`
- `alembic check`
- 验证存量环境 `max_concurrency=10`、存量 Provider `max_concurrency=20`。

### 8.3 前端

- 环境表单默认值 / 校验（并发 1–1000、超时上限 3600）；
- 复制环境携带并发字段，模板克隆回退默认 10；
- Provider 表单默认值 / 校验；
- Ops Worker 表格渲染容量、来源、利用率与黄色预警；
- 现有 `frontend/e2e/copy.spec.ts` 增加并发字段断言。

### 8.4 压测

分阶梯验证（使用长阻塞 Mock 被测接口，如模拟 60–300s 阻塞后集中返回）：

1. 50 并发：记录 Worker RSS、DB 活跃连接数/QPS、p95；
2. 100 并发：重复；
3. 200 并发：重点观察集中返回瞬间的 `trace_write_wait_ms`、DB 连接等待、LLM 裁判并发、租约续期延迟；
4. 500 并发（优先多副本）：观察 `provider_slot_timeout_total`、队列延迟、OOM、零误回收。

验收标准：

- 无 OOM / 容器重启，无 `lease_renew_failed` 误取消；
- 200 并发稳态期 Worker 控制面 DB QPS `< 5 QPS`（不再随在途数线性暴涨）；
- 集中返回瞬间 DB 连接池不超时、LLM 裁判不误触发熔断；
- 环境上限、Provider 上限、Trace 写入上限均准确生效。

---

## 9. 上线顺序

1. **数据库迁移**：新增列与约束，向后兼容；
2. **控制面减负与 Trace 解耦**：上线 `_apply_rls` 合并、Worker 汇总控制轮询/批量续租、Trace 写盘移出 DB 持锁排队与独立线程池；
3. **后端队列与限流**：环境按自身上限抢占 + 防队头阻塞、Provider 调用层槽位、LLM 裁判并发保护、集群指标聚合；
4. **前端**：环境 / Provider / 项目 / 任务 / Ops Worker 容量视图上线；
5. **配置收敛**：开启 `WORKER_CAPACITY_MODE=auto`、`MALLOC_ARENA_MAX=2` 与安全回退值；
6. **阶梯压测与校准**：50 → 100 → 200 → 500 校准 `WORKER_PER_CASE_MEMORY_MB`；
7. **监控 24h** 后再放开生产高并发。

回滚：

- `WORKER_CAPACITY_MODE=fixed` + 降低 `WORKER_MAX_CONCURRENCY` 立即收敛；
- `LLM_JUDGE_MAX_CONCURRENCY=0` 可关闭裁判并发限流；
- 环境 / Provider 字段与数据库列可保留，无需立即 downgrade。

---

## 10. 已决策项与最终确认清单

> 已结合代码评审将原待确认项收敛为默认推荐方案，如无异议将直接按此实施：

1. **`WORKER_PER_CASE_MEMORY_MB=8`**：采用保守初值 8 MB，拆分 `WORKER_FALLBACK_CONCURRENCY=20` 防无 cgroup 限制误跑 500，并默认开启 `MALLOC_ARENA_MAX=2` 后按压测校准。
2. **Provider 槽位满策略**：阶段 A 默认降级 `PENDING` 交给阶段 B 后台重试（不阻断判分）；对无异步管线的仅同步底座补齐阶段 B 同步补拉路径；阶段 B 跳过不消耗 `telemetry_attempts` 并带 jitter 顺延。
3. **任务并发上限**：同步从 `20` 放宽至 `200`，前端输入 `> 20` 时提示确认，实际受环境并发与项目并发兜底。
4. **`TRACE_WRITE_CONCURRENCY`**：改用独立写线程池并移出 DB 事务等待；2 vCPU 默认 `4`，4+ vCPU 建议 `8`。
5. **长阻塞超时联动**：环境 `timeout_seconds` 上限放宽到 `3600`；`CASE_HARD_TIMEOUT_SECONDS` 全局默认保持 `1200` 不变，长阻塞集群按需覆盖并同步调大 `stop_grace_period` / `terminationGracePeriodSeconds`。

---

## 11. 文件清单

### 后端

- `backend/agent_eval/models/environment.py`
- `backend/agent_eval/models/telemetry_provider.py`
- `backend/agent_eval/schemas/environment.py`
- `backend/agent_eval/schemas/telemetry.py`
- `backend/agent_eval/schemas/task.py`
- `backend/agent_eval/api/v1/environments.py`
- `backend/agent_eval/api/v1/environment_collab.py`
- `backend/agent_eval/api/v1/telemetry_providers.py`
- `backend/agent_eval/api/v1/workspaces.py`
- `backend/agent_eval/api/v1/ops.py`
- `backend/agent_eval/api/v1/serializers.py`
- `backend/agent_eval/db/session.py`
- `backend/agent_eval/core/config.py`
- `backend/agent_eval/core/control_store.py`
- `backend/agent_eval/core/metrics.py`
- `backend/agent_eval/worker_main.py`
- `backend/agent_eval/services/engine/queue.py`
- `backend/agent_eval/services/engine/capacity.py`（新增）
- `backend/agent_eval/services/engine/executor.py`
- `backend/agent_eval/services/engine/judge.py`
- `backend/agent_eval/services/telemetry/slot.py`（新增）
- `backend/agent_eval/services/telemetry/scheduler.py`
- `backend/agent_eval/services/telemetry/runner.py`
- `backend/agent_eval/services/telemetry/client.py`
- `backend/agent_eval/services/storage/trace_store.py`
- `backend/migrations/versions/<new_revision>_concurrency_governance.py`

### 前端

- `frontend/src/types.ts`
- `frontend/src/api/index.ts`
- `frontend/src/api/onboarding.ts`
- `frontend/src/views/SettingsView.vue`
- `frontend/src/views/ProjectSettingsView.vue`
- `frontend/src/views/OpsView.vue`
- `frontend/src/views/components/TelemetryProvidersPanel.vue`
- `frontend/src/views/components/TaskCreateModal.vue`
- `frontend/src/views/components/TaskRuntimeConfigModal.vue`
- `frontend/src/views/CasesView.vue`

### 部署 / 文档

- `deploy/.env.docker.example`
- `docker-compose.yml`
- `deploy/k8s/base/configmap.yaml`
- `deploy/k8s/base/deployment-worker-qa.yaml`
- `deploy/k8s/base/deployment-worker-dev.yaml`
- `backend/.env.example`
- `docs/architecture/008-concurrency-governance-and-capacity.md`（新增）
- `docs/architecture/005-stack-modernization-caching-and-worker-resilience.md`
- `docs/architecture/006-auth-pipeline-and-telemetry-extensibility.md`
- `docs/README.md`
- `README.md`（实施落地后同步参数表）

---

## 12. 验收标准

- [ ] 环境表可单独配置并发（默认 10，范围 1–1000）与超时（上限 3600s）；
- [ ] 同项目下两个环境设置不同并发（如 1 与 50）互不阻塞，且无明显软抢占回滚写放大；
- [ ] 项目默认 5 不再对环境并发造成理解遮蔽，项目与环境页面有明确语义提示；
- [ ] Provider 可单独配置并发（默认 20，范围 1–1000），跨环境共享生效；
- [ ] Provider 槽位仅在遥测调用期间持有，阶段 A 降级不影响主判分，阶段 B 跳过不消耗重试次数且支持仅同步底座补拉；
- [ ] Worker 启动日志、`/ops/workers` 与 `/metrics` 可见 `effective_capacity`、`capacity_source`、`trace_write_*` 与 `provider_slot_*`；
- [ ] `WORKER_CAPACITY_MODE=fixed` 可立即回滚，`WORKER_MAX_CONCURRENCY` 永远为绝对上限，无 cgroup 限制时安全回退 `WORKER_FALLBACK_CONCURRENCY`；
- [ ] Trace 写入使用独立写线程池限流且不持有 DB 行锁排队，高并发集中返回时不饿死 DB 连接池与租约续期；
- [ ] Worker 控制面按 `task_id` 去重轮询 + 批量续租 + 单次 `set_config` 生效，200 并发稳态 DB 开销低平；
- [ ] LLM 裁判受 `LLM_JUDGE_MAX_CONCURRENCY` 保护，集中返回不误触发熔断；
- [ ] 50 / 100 / 200 / 500 阶梯压测结果有记录，无 OOM 与租约误回收；
- [ ] 迁移可升级、可回滚，`alembic check` 通过；
- [ ] 现有测试全绿，新增测试完整覆盖各层治理逻辑。
