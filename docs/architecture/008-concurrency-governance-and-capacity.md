---
doc_id: ARCH-008
title: 多层并发治理、Worker 容器自适配容量与长阻塞高并发稳定性架构
status: Proposed
version: 1.0.0
created: 2026-12-07
updated: 2026-12-07
scope: Backend / Frontend / Worker Engine / Telemetry / Trace Storage / Observability / Deployment
---

# ARCH-008：多层并发治理、Worker 容器自适配容量与长阻塞高并发稳定性架构

> **前置依赖**：本文档基于 [`ARCH-002`](002-multi-tenant-and-container-architecture.md)（PG 事务级 RLS、Trace 冷热分治与五类进程软排空）、[`ARCH-005`](005-stack-modernization-caching-and-worker-resilience.md)（Valkey 9 控制面、多 Worker 抢占加固与轻量 K8s 基线）与 [`ARCH-006`](006-auth-pipeline-and-telemetry-extensibility.md)（外部运行底座 `TelemetryProvider` 双阶段异步回填）演进构建。
> **实施清单**：对应落地排期与文件改造清单见根目录实施计划 [`concurrency-governance-plan.md`](../../concurrency-governance-plan.md)。
> **设计哲学**：
> 1. **职责正交分层**：将「业务公平准入（项目/任务）」「下游容量保护（环境/外部遥测底座）」「容器物理承载（Worker 内存与 FD）」「集中返回削峰（Trace 写盘/LLM 裁判）」四类维度彻底解耦，互不遮蔽；
> 2. **长阻塞高并发安全前提**：长阻塞等待本身不占 CPU，但前提是控制面不随在途数线性轰炸数据库、重 I/O 限流绝不卡在数据库行锁事务内部；
> 3. **保守起步 + 绝对硬上限 + 一键回滚**：Worker 自动容量始终受硬上限封顶、读不到 cgroup 限制时安全回退低并发，随时可通过 `WORKER_CAPACITY_MODE=fixed` 回滚。

---

## 1. 背景、痛点与核心目标

### 1.1 现有体系在长阻塞高并发下的六大瓶颈

对照当前仓库实现（[`queue.py`](../../backend/agent_eval/services/engine/queue.py)、[`executor.py`](../../backend/agent_eval/services/engine/executor.py)、[`trace_store.py`](../../backend/agent_eval/services/storage/trace_store.py)、[`session.py`](../../backend/agent_eval/db/session.py)、[`telemetry/scheduler.py`](../../backend/agent_eval/services/telemetry/scheduler.py)），当单条用例平均耗时达到 60–300s、需要支撑 200–500 并发长阻塞任务时，现有设计存在六处结构性制约：

1. **下游容量与业务配额混杂**：
   - 环境并发是全局 `ENVIRONMENT_CONCURRENCY_LIMIT=10`，无法按各被测 Agent 系统的真实承载能力差异化配置；
   - 项目默认 `max_concurrency=5`，且环境归属项目，导致默认配置下环境槽位永远先被项目上限遮蔽；
   - 外部遥测底座（`TelemetryProvider`）无并发控制，多个高并发环境共用同一底座时极易将观测平台打挂。
2. **同项目多环境存在队头阻塞与软抢占写放大**：
   - [`queue.py`](../../backend/agent_eval/services/engine/queue.py) 的 `_claim_candidates` 仅按 `project_id` 做 `LATERAL` 抽样并按 `id ASC` 排序。当同一高并发项目下混跑低并发环境 A（如上限 2）与高并发环境 B（如上限 100）时，环境 A 的大量排队行会被批量锁定为 `RUNNING` 后又在 Redis 槽位阶段失败回滚为 `QUEUED`，放大 PG 写负载并饿死环境 B。
3. **Worker 容量与容器规格脱节**：
   - `WORKER_MAX_CONCURRENCY=20` 为写死静态值，既不能随 2Gi/4Gi 容器弹性利用，也缺乏基于 cgroup 内存与 FD 上限的安全保护。
4. **控制面随在途数线性放大，打爆 PostgreSQL 连接池**：
   - 每条在途用例各自启动 `_renew_loop`，每 `2.0s` 独立调用 `_task_still_active()`（开一次 DB 会话 + 2 条 `SELECT`）；叠加 [`session.py`](../../backend/agent_eval/db/session.py) `after_begin` 的 5 次串行 `SELECT set_config(...)`，单 Worker 200 并发仅中止轮询就会产生约 **700 条 SQL/秒**。
5. **Trace 写盘位于 DB `FOR UPDATE` 事务内，直接限流会触发连接池雪崩**：
   - `_save_turn`、`_save_telemetry_payload`、`_finalize` 与 `_commit_result` 均在持有 DB 会话与行锁期间调用 Zstd 压缩写盘；若直接在 `TraceFileStore` 内部加信号量限流，集中返回时排队协程会先占满全部 DB 连接再等信号量，迅速饿死 `renew_lease` 并引发大面积误取消与孤儿回收。
6. **集中返回时的下游与裁判峰值缺乏削峰**：
   - 200–500 条长阻塞用例集中返回时，除了 Trace 写盘 CPU/内存峰值，还会瞬间产生数百路并发 LLM 裁判调用；现有 [`llm/client.py`](../../backend/agent_eval/services/llm/client.py) 仅有进程内 RPM 限流与 5 次连续失败熔断器，易在峰值瞬间被上游 429 击穿熔断，导致整批落入 `JUDGE_UNAVAILABLE`。

### 1.2 核心目标（Goals）与非目标（Non-Goals）

**核心目标**：

1. **环境并发下沉 + 精准抢占**：`environment.max_concurrency`（默认 10，1–1000）与 `timeout_seconds`（上限 3600s）；`claim_batch` 按环境余量抽样，消除跨环境队头阻塞。
2. **Provider 调用层并发限流**：`telemetry_provider.max_concurrency`（默认 20，1–1000），跨环境共享；只在真正调用外部底座期间持有槽位，完善阶段 A/B 降级与仅同步底座补拉闭环。
3. **Worker 容器自适配容量**：读取 cgroup v2/v1 内存与 `nofile` 自动计算 `effective_capacity`，严格区分硬上限 `WORKER_MAX_CONCURRENCY` 与无限制安全回退 `WORKER_FALLBACK_CONCURRENCY`，支持 `fixed` 一键回滚。
4. **控制面常量级减负**：合并 `_apply_rls` 的 5 条 `set_config` 为单条 SQL；Worker 进程级按 `task_id` 去重汇总终止态轮询，并支持批量续租 `renew_leases_batch`。
5. **Trace 写盘与 DB 事务解耦 + 独立写线程池**：写盘许可在获取 DB 连接前申请，使用独立 `ThreadPoolExecutor` 避免阻塞默认 `asyncio.to_thread` 池。
6. **LLM 裁判集中返回保护**：新增进程级 `LLM_JUDGE_MAX_CONCURRENCY` 信号量削峰。
7. **集群级可观测**：Worker 容量/来源/Trace 写入状态与 Provider 槽位指标经 Valkey 聚合输出至 `/ops/workers` 与 `/metrics`。

**非目标**：

- 不做“一项目一独立 Worker”的硬进程隔离；
- 不做 HPA/KEDA 自动扩缩容；
- 不改变既有端到端 At-Least-Once 执行与幂等键语义；
- 本期不做跨执行的 `TargetApiAdapter` / `Telemetry` 全局共享 `httpx.AsyncClient` 连接池改造（因涉及每执行隔离 `CookieJar` 与 mTLS 证书轮换，留待后续演进）。

---

## 2. 多层并发治理模型与架构总览

### 2.1 四维治理分层表

| 治理维度 | 限制项 | 保护对象 | 配置位置 | 默认值 | 持有生命周期 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **业务公平配额** | 项目最大并发 | 项目间公平性与总冲击 | `project.max_concurrency` | 5（上限 2000） | 用例抢占至执行终态 |
| **业务公平配额** | 任务并发 | 单批量任务准入速率 | `batch_task.concurrency` | 3（上限 200） | 用例抢占至执行终态 |
| **下游容量保护** | 环境并发 | 对端被测 Agent 系统 | `environment.max_concurrency` | 10（1–1000） | 用例抢占至执行终态（长阻塞期间**不释放**） |
| **下游容量保护** | 外部底座并发 | 共享观测底座（跨环境） | `telemetry_provider.max_concurrency` | 20（1–1000） | **仅在遥测 API 调用期间持有** |
| **容器物理承载** | Worker 有效容量 | Worker 容器内存与 FD | `WORKER_CAPACITY_MODE` + `WORKER_MAX_CONCURRENCY` / `WORKER_FALLBACK_CONCURRENCY` | 硬上限 500；回退 20 | Worker 进程 `_in_flight` 槽位 |
| **集中返回削峰** | Trace 写盘并发 | Worker CPU/内存与磁盘 I/O | `TRACE_WRITE_CONCURRENCY` | 4（2 vCPU）/ 8（4+ vCPU） | 仅写盘序列化/压缩/落盘期间（**不持 DB 锁排队**） |
| **集中返回削峰** | LLM 裁判并发 | 裁判 LLM 网关抗冲击 | `LLM_JUDGE_MAX_CONCURRENCY` | 16（0 表示不限） | 仅调用裁判 LLM 期间 |

### 2.2 全链路并发治理架构图

```mermaid
flowchart TB
    subgraph Quota["1. 业务配额与抢占层（queue.py + Valkey ZSET）"]
        Q1["项目并发\nproject.max_concurrency"]
        Q2["环境并发\nenvironment.max_concurrency"]
        Q3["任务并发\nbatch_task.concurrency"]
        CLAIM["claim_batch 精准抽样\n按 (project_id, environment_id) 余量防饥饿"]
        Q1 & Q2 & Q3 --> CLAIM
    end

    subgraph Worker["2. Worker 进程承载层（worker_main.py + capacity.py）"]
        CAP["resolve_worker_capacity()\ncgroup v2/v1 + nofile + 硬上限封顶"]
        CTRL["控制面减负协程\n按 task_id 去重 2s 轮询 + 15s 批量续租"]
        INF["在途协程池 _in_flight\n<= effective_capacity"]
        CAP --> INF
        CTRL -.监控与续租.-> INF
    end

    subgraph Exec["3. 用例执行与集中返回削峰层（executor.py）"]
        TGT["被测 Agent 长阻塞调用\n(timeout_seconds <= 3600s · 环境槽位持续持有)"]
        JDG["LLM 裁判削峰\nLLM_JUDGE_MAX_CONCURRENCY 信号量"]
        TWR["Trace 写盘削峰\n先获 write_permit -> 独立写线程池 -> 短事务行锁提交"]
        TSLOT["Provider 遥测调用层槽位\nprovider_slot (Valkey ZSET · 仅调用期持有)"]
        TGT --> TWR
        TGT --> JDG
        JDG --> TSLOT
    end

    subgraph Obs["4. 集群可观测层（Valkey -> API）"]
        REG["Worker 心跳注册表\neffective_capacity / source / trace_write_*"]
        MET["Valkey 轻量指标 Hash\nprovider_slot_*"]
        OPS["/ops/workers & /metrics"]
        REG & MET --> OPS
    end

    CLAIM --> INF --> TGT
    INF --> REG
    TSLOT --> MET
```

### 2.3 长阻塞集中返回与 DB 解耦时序图

```mermaid
sequenceDiagram
    participant C as 200 条在途用例协程
    participant WP as TraceFileStore.write_permit (容量 4)
    participant TP as 独立写线程池 (max_workers=4)
    participant PG as PostgreSQL (连接池 16)
    participant CTRL as Worker 控制面协程

    Note over C,PG: 长阻塞等待期间：200 协程挂起等网络响应；控制面每 2s 仅 1 次批量查 task_id、每 15s 1 次批量续租
    CTRL->>PG: 单条 SELECT (去重 task_ids) + 单条批量 UPDATE lease_until
    Note over C: 200 条对端响应集中返回
    C->>WP: 竞争 write_permit（196 条在此纯内存排队，零占用 PG 连接）
    WP-->>C: 放行 4 条获得许可
    C->>PG: 短借连接 + FOR UPDATE 校验围栏
    C->>TP: 在独立写线程池执行 JSON 脱敏 + Zstd 压缩落盘
    TP-->>C: 落盘完成
    C->>PG: 写 TurnTrace / ExecutionRecord 并立即 COMMIT 归还连接
    C->>WP: 释放 write_permit，唤醒下一批
```

---

## 3. 核心机制详细设计

### 3.1 数据模型与协作语义

1. **PostgreSQL 表字段扩展**（Alembic `down_revision = "g1a2b3c4d5e6"`）：
   - `environment.max_concurrency`：`INTEGER NOT NULL DEFAULT 10`，约束 `ck_environment_max_concurrency`（`1 <= max_concurrency <= 1000`）；
   - `telemetry_provider.max_concurrency`：`INTEGER NOT NULL DEFAULT 20`，约束 `ck_telemetry_provider_max_concurrency`（`1 <= max_concurrency <= 1000`）；
   - Schema 同步放宽：`environment.timeout_seconds` 上限 `600 → 3600`；`project.max_concurrency` 上限 `200 → 2000`；`batch_task.concurrency` 上限 `20 → 200`。
2. **环境与资产协作边界**：
   - `clone-template`（跨阶段协议模板克隆）：新环境使用默认 `max_concurrency = 10`，不沿用模板环境的并发配额；
   - `sync-protocol`（协议同步）：严禁覆盖目标环境的 `max_concurrency`；
   - 前端「复制环境」与 `TelemetryProvider` L2 Fork：保留复制 `max_concurrency`。

### 3.2 按环境余量精准抢占与消除队头阻塞

针对 [`queue.py`](../../backend/agent_eval/services/engine/queue.py) `claim_batch`：

1. `_eligible_environments(db, project_ids)` 查询各环境的 `Environment.max_concurrency`，并与当前 DB `RUNNING` 计数比对，返回 `dict[int, int]`（`env_id -> max_concurrency`）。
2. Valkey 槽位只读预检阶段同步计算每个环境的剩余可用槽位 `env_avail[env_id]`，过滤 `env_avail <= 0` 的环境。
3. 候选查询 `_claim_candidates` 在保留跨项目公平的基础上，按 `(project_id, environment_id)` 分桶并下推环境余量 `env_budget`（SQL 层将 `env_rn` 截断到 `env_avail[env_id]`），防止同项目下低并发环境挤占高并发环境配额并消除 `QUEUED → RUNNING → QUEUED` 软抢占写放大。
4. 活跃项目数大于 `scan_limit` 时，`claim_batch` 按 Worker 维护跨批次项目轮转游标（`project_order`），外层依次按 `project_rn / proj_order / env_rn / id` 排序，保证窗口逐批滑动、项目零饥饿。
5. `ClaimedCase.environment_limit` 记录抢占瞬间快照：运行中调小或调大环境并发**不中断在途用例**，新抢占用例立即按最新配置生效。
6. `ENVIRONMENT_CONCURRENCY_LIMIT` 标记为 `deprecated`，仅保留作兜底兼容。

### 3.3 高并发控制面减负（200–500 并发支撑基线）

1. **单条 SQL 注入事务级 RLS GUC**：将 [`db/session.py`](../../backend/agent_eval/db/session.py) `_apply_rls` 的 5 次串行 `connection.execute("SELECT set_config(...)")` 合并为单条 `SELECT set_config(...), ...` 语句，全平台所有 DB 事务立减 4 次网络往返。
2. **Worker 级按 `task_id` 去重汇总中止轮询**：
   - `WorkerRunner` 运行单一 `_control_poll_loop`（间隔 `2.0s`），对全部 `_in_flight` 用例的 `task_id` 去重后，先查 Valkey 控制位，再以单条 `SELECT id, status, control_state FROM batch_task WHERE id = ANY(...)` 复核；
   - 发现任务进入 `ABORTING` / `ABORTED` / 非 `RUNNING` 时，立即通过事件映射取消该任务名下所有在途协程；
   - 将 200 并发下原本 100 次会话/秒的中止轮询降至 **0.5 次会话/秒**（下降 200 倍）。
3. **Worker 级批量租约续期**：
   - 新增 `renew_leases_batch(worker_id, items: list[tuple[int, int]]) -> set[int]`，用单条 SQL 按 `(id, reclaim_count)` 围栏批量续租并返回续租成功的 `execution_id` 集合，未命中者立即取消（完全保留 `ARCH-005` Fix-2 跨代际围栏语义）；
   - 将 200 并发下每 15s 的 200 次独立 `UPDATE` 合并为 **1 次批量 `UPDATE`**。

### 3.4 Provider 调用层槽位与阶段 A/B 状态机闭环

1. **调用层上下文管理器（`services/telemetry/slot.py`）**：
   - 使用 Valkey ZSET 槽位 `slot:provider:{provider_id}`，全局唯一 `holder = telemetry:{instance_id}:{exec_id}:{attempt}:{rand}`；
   - **动态 TTL**：`ttl = max(60, int(call_timeout_seconds * 2 + 30))`（阶段 A 按 `sync_timeout_seconds`，阶段 B 按 `telemetry_async_timeout_seconds`）；
   - `finally` 无条件归还槽位，崩溃遗留成员由 ZSET score 自动剪除。
2. **槽位满时的行为与边界闭环**：
   - **阶段 A（`executor._run_telemetry_sync`）**：
     - 启用了异步管线（`async_enabled=True`）：`wait_seconds=0`，拿不到立即标 `PENDING` 并设置带随机抖动的 `next_retry_at`，绝不拖慢主判分；
     - **仅同步、无异步管线（如关闭 `async_detail_pipeline` 的 `GENERIC_HTTP`）**：允许短暂等待 `min(1.0, sync_timeout * 0.5)`；仍失败则标 `PENDING` 并在冷盘根键写入 `"pending_sync_fallback": True`，由阶段 B 识别并补跑 `collect_session_sync`，杜绝同步轨道永久丢失。
   - **阶段 B（`telemetry/scheduler.py`）**：
     - 增加有界并发度 `TELEMETRY_BACKFILL_CONCURRENCY`（默认 `4`），提升集中降级后的积压消化速度；
     - 拿不到 Provider 槽位跳过时，**不递增 `telemetry_attempts`**，并将 `telemetry_next_retry_at` 顺延 `5~15s`（带 jitter），避免单个拥塞底座占满 `LIMIT 50` 候选窗口饿死其他底座。
   - **手工探活 / 重拉接口**：短等 `2.0s`，超时返回 `429`。
3. **关于 `telemetry/client.py` 连接参数的明确口径**：
   - 现状 `managed_client` 为单次采集生命周期内新建并关闭的临时 `httpx.AsyncClient`，其 `limits.max_connections` 仅约束单次调用内部并发请求数，配置项规范命名为 `TELEMETRY_CLIENT_MAX_CONNECTIONS`（默认 `20`），不与跨执行的 `provider.max_concurrency` 混淆。

### 3.5 Worker 自动容量推导与绝对上限保障

在 `services/engine/capacity.py` 实现 `resolve_worker_capacity()`：

```text
if WORKER_CAPACITY_MODE == "fixed":
    effective = max(1, WORKER_MAX_CONCURRENCY)
    source = "fixed"
else:
    mem_mb = read_cgroup_memory_limit_mb()  # v2 memory.max / v1 memory.limit_in_bytes；"max" 或 >= 1<<60 视为 None
    if mem_mb is None:
        base = WORKER_FALLBACK_CONCURRENCY
        source = "fallback"
    else:
        mem_cap = max(0, mem_mb - WORKER_MEMORY_HEADROOM_MB) // WORKER_PER_CASE_MEMORY_MB
        fd_cap  = max(1, (nofile - 128) // WORKER_SOCKETS_PER_CASE)
        base    = max(WORKER_MIN_CONCURRENCY, min(mem_cap, fd_cap))
        source  = "cgroup_v2" | "cgroup_v1"
    # WORKER_MAX_CONCURRENCY 永远是绝对硬上限
    effective = max(1, min(WORKER_MAX_CONCURRENCY, base))
```

关键工程护栏：

- **回退值隔离**：无 cgroup 限制时（如本机开发或未配 `mem_limit` 的 Compose）回退至 `WORKER_FALLBACK_CONCURRENCY=20`，绝不静默飙到 `WORKER_MAX_CONCURRENCY=500`；
- **DB 池只告警不封顶**：启动期校验 `settings.postgres_pool_size + settings.resolved_postgres_max_overflow` 是否低于建议值 `min(32, max(8, effective // 10))`，不足时打 `WARNING`；
- **glibc 内存碎片抑制**：容器环境默认注入 `MALLOC_ARENA_MAX=2`。

### 3.6 Trace 写入解耦、独立线程池与 LLM 裁判削峰

1. **Trace 写入解耦**：
   - `TraceFileStore` 提供按事件循环懒绑定（`WeakKeyDictionary`）的 `write_permit()` 异步上下文管理器（支持同协程嵌套调用防死锁）与独立 `ThreadPoolExecutor(max_workers=settings.trace_write_concurrency)`；
   - `_save_turn`、`_save_telemetry_payload`、`_finalize` 与 `_commit_result` 在进入 `SessionLocal()` 之前先获取 `write_permit()`，保证等待写盘的协程**零占用 DB 连接与行锁**；
   - 默认值按 vCPU 合理匹配：2 vCPU 设 `TRACE_WRITE_CONCURRENCY=4`，4+ vCPU 设 `8`。
2. **LLM 裁判集中返回削峰**：
   - 在裁判调用入口新增按事件循环懒绑定的并发信号量 `LLM_JUDGE_MAX_CONCURRENCY`（默认 `16`，`0` 不限），避免集中返回瞬间击穿上游 LLM 并发限流并误触发熔断器。

### 3.7 跨进程可观测性（Worker / Cron → Valkey → API）

由于 Worker 与 Cron 不暴露 HTTP 端口：

- **Worker 维度**：通过 `WorkerRunner._registry_payload` 随心跳写入 Valkey，新增 `max_concurrency`、`effective_capacity`、`capacity_source`、`memory_limit_mb`、`per_case_memory_mb`、`db_pool_size`、`trace_write_concurrency`、`trace_write_inflight`、`trace_write_wait_ms_avg`；`/ops/workers` 汇总返回 `total_capacity` 与 `total_in_flight`；
- **Provider 维度**：Worker / Cron 通过 `control_store` 原子累加 `provider_slot_acquire_total`、`provider_slot_timeout_total`、`provider_slot_wait_ms_sum` 至 Valkey 指标 Hash，API [`metrics.py`](../../backend/agent_eval/core/metrics.py) 在 `/metrics` 抓取时统一聚合输出。

---

## 4. 容量规划与长阻塞部署参数

### 4.1 吞吐与并发换算

$$\text{所需并发} \approx \frac{\text{目标每小时任务数}}{3600} \times \text{平均单任务耗时（秒）}$$

以平均耗时 `300s` 为例：`500 条/h ≈ 42 并发`，`1000 条/h ≈ 83 并发`，`2000 条/h ≈ 167 并发`，`6000 条/h ≈ 500 并发`。

### 4.2 推荐容器与配置基线

| 规模档位 | 推荐 Worker 拓扑 | 单副本规格 | `POSTGRES_POOL_SIZE` | `TRACE_WRITE_CONCURRENCY` | `LLM_JUDGE_MAX_CONCURRENCY` |
| :--- | :--- | :--- | ---: | ---: | ---: |
| 常规（≤ 50 并发） | 1 副本 × 20–50 | 2 vCPU / 2Gi | 8 | 4 | 16 |
| 中高（100–200 并发） | 1–2 副本 × 100–150 | 2–4 vCPU / 4Gi | 16 | 4–8 | 16–24 |
| 高并发长阻塞（500 并发） | 4–5 副本 × 100–125 | 4 vCPU / 4Gi | 16–24（需核对 PG `max_connections`） | 8 | 16–24 |

> **长阻塞超时联动红线**：默认保持 `CASE_HARD_TIMEOUT_SECONDS=1200` 与容器 `stop_grace_period: 1300s` / K8s `terminationGracePeriodSeconds: 1300`。当业务需要把 `CASE_HARD_TIMEOUT_SECONDS` 调高至 `1800–3600` 时，**必须同步将优雅停机宽限期调大至 `>= CASE_HARD_TIMEOUT_SECONDS + 100s`**，否则发版排空会触发 `SIGKILL` 强杀在途用例。

---

## 5. 安全与稳定性风险矩阵

| 风险编号 | 风险描述 | 影响面 | 架构级防护与缓解措施 | 自动化验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| **CG-01** | Trace 写盘信号量卡在 DB `FOR UPDATE` 行锁事务内导致连接池耗尽 | 租约续期失败、大面积误取消与孤儿回收 | 强制在进入 `SessionLocal()` 前获取 `trace_store.write_permit()`，并使用独立写线程池 | 低连接池（如 `pool_size=2`）+ 50 并发写盘 + 并发租约续期集成单测 |
| **CG-02** | 无 cgroup 内存上限（本地或未配 `mem_limit` 的 Compose）导致 `auto` 误飙 500 并发 | 本地/轻量宿主机 OOM | 拆分 `WORKER_FALLBACK_CONCURRENCY=20`，`cgroup` 为 `"max"` 或超大值时走安全回退；`WORKER_MAX_CONCURRENCY` 永远作为绝对封顶 | `test_worker_capacity.py` 覆盖 v2 `"max"`、v1 超大值及 `max < min` 场景 |
| **CG-03** | 同项目低并发环境阻塞高并发环境并引发软抢占回滚风暴 | 吞吐跌落、PG WAL/MVCC 膨胀 | `claim_batch` 按环境可用余量 `env_avail` 精准截断抽样 | `test_environment_concurrency.py` 验证混跑不饥饿与低回滚率 |
| **CG-04** | Provider 槽位满导致无异步管线的 `GENERIC_HTTP` 同步轨道永久丢失 | 遥测数据静默缺失 | 阶段 A 短等后标 `PENDING` + `pending_sync_fallback` 标记，阶段 B 识别并补跑 `collect_session_sync`；阶段 B 跳过不递增 `attempts` | `test_provider_concurrency.py` 覆盖 `GENERIC_HTTP` 无异步管线降级补拉 |
| **CG-05** | 200+ 并发在途用例集中返回时打爆 LLM 裁判网关触发熔断 | 整批用例误落 `JUDGE_UNAVAILABLE` | 新增 `LLM_JUDGE_MAX_CONCURRENCY` 进程级并发信号量削峰 | 裁判并发压测与信号量上限单测 |
| **CG-06** | 多租户边界与环境协作越权修改并发上限 | 跨项目资源滥用或协议同步误改并发 | `Environment.max_concurrency` 遵循既有 `StrictProjectScopedMixin` + PG `FORCE RLS` 与 `environment:write` 权限；`sync-protocol` 显式排除并发字段 | RLS 越权单测与 `environment_collab` 协议同步单测 |

---

## 6. 自动化验收标准

1. **数据模型与迁移**：在全新 scratch 库依次执行 `alembic upgrade head` → `alembic downgrade -1` → `alembic upgrade head` → `alembic current`，均须成功且 `current` 停在 `h3c4d5e6f7a8 (head)`；`pytest -q tests/test_r2_wp08_migration_governance.py` 通过。`alembic check` 的历史基线 comment/default/index 漂移属已知豁免，但必须确认 ARCH-008 两表两列两约束（`environment.max_concurrency`、`telemetry_provider.max_concurrency` 及 `ck_environment_max_concurrency` / `ck_telemetry_provider_max_concurrency`）零漂移；存量环境默认 `10`、存量 Provider 默认 `20`。已执行过旧版 `h3c4d5e6f7a8`（双前缀约束）的环境不在自动改名范围内，需重建或按发布说明手动 rename。
2. **环境与队列隔离**：同项目下环境 A（上限 1）排队 100 条与环境 B（上限 5）混跑时，环境 B 满速执行且 `claim_rollback_total` 无显著放大；运行中修改环境上限不影响在途用例快照。
3. **Provider 槽位与闭环**：跨环境共享同一 Provider 时严格不超过 `provider.max_concurrency`；阶段 A 降级不影响主判分；仅同步底座降级后由阶段 B 成功补拉；阶段 B 跳过不消耗重试次数。
4. **控制面减负与 DB 解耦**：200 并发稳态期 Worker 控制面 DB 查询按 `task_id` 去重合并且批量续租保留 `reclaim_count` 围栏；集中返回写盘时不耗尽 DB 连接池。
5. **容量自适配与回滚**：`auto` / `fixed` / `fallback` 全覆盖，`WORKER_MAX_CONCURRENCY` 不可被 `WORKER_MIN_CONCURRENCY` 反向突破；Ops 页面与 `/metrics` 正确展示容量、来源与限流指标。
6. **阶梯压测**：50 → 100 → 200 → 500 并发长阻塞压测无 OOM、无 `lease_renew_failed` 误取消、无裁判误熔断。
