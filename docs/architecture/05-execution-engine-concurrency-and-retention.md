---
doc_id: FEATURE-05
title: 执行引擎、并发治理、多租户读缓存与数据保留
status: Accepted
version: 2.0.0
updated: 2026-12-14
scope: Worker Engine / Concurrency / Capacity / Read Cache / Trace Storage / Data Retention
---

# 05 · 执行引擎、并发治理、多租户读缓存与数据保留

本文档整合平台 **批量执行引擎、四维并发治理与容器自适配容量、多 Worker 故障接管与控制面减负、Valkey 精准多租户只读缓存、Trace 冷热物理分治及数据保留异步清理架构**。

---

## 1. 四维并发治理与长阻塞高并发架构

平台将并发治理正交拆分为四层，支撑 200–500 并发长阻塞（单条 60–300s）评测任务稳定运行：

| 治理维度 | 限制项 | 保护对象 | 配置位置 | 默认值 / 范围 | 持有生命周期 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **业务公平配额** | 项目最大并发 | 跨项目公平性 | `project.max_concurrency` | 5（1–2000） | 抢占至执行终态；**调试入口同样借用** |
| **业务公平配额** | 任务并发 | 单任务准入速率 | `batch_task.concurrency` | 3（1–200） | 抢占至执行终态 |
| **下游容量保护** | 环境并发 | 被测 Agent 承载力 | `environment.max_concurrency` | 10（1–1000） | 抢占至执行终态（长阻塞期间不释放）；**调试入口同样借用** |
| **下游容量保护** | 外部底座并发 | 共享遥测平台（跨环境） | `telemetry_provider.max_concurrency` | 20（1–1000） | **仅在遥测 API 调用期间持有** |
| **容器物理承载** | Worker 有效容量 | 容器内存与 FD 上限 | `WORKER_CAPACITY_MODE` + `WORKER_MAX_CONCURRENCY` / `WORKER_FALLBACK_CONCURRENCY` | 硬上限 500；回退 20 | Worker 进程 `_in_flight` 槽位 |
| **集中返回削峰** | Trace 写盘并发 | CPU / 内存与磁盘 I/O | `TRACE_WRITE_CONCURRENCY` | 4（2 vCPU）/ 8（4+ vCPU） | 写盘序列/压缩/落盘期间（**不持 DB 锁排队**） |
| **集中返回削峰** | LLM 裁判并发 | 裁判 LLM 网关抗冲击 | `LLM_JUDGE_MAX_CONCURRENCY` | 16（0 表示不限） | 仅调用裁判 LLM 期间 |

### 1.1 精准抢占、防队头阻塞与控制面减负

1. **按环境余量精准抽样（`services/engine/queue.py`）**：
   - `claim_batch` 在进入 `FOR UPDATE SKIP LOCKED` 前通过 Valkey 只读 Lua（`_AVAILABLE_SLOTS_SCRIPT`）预检项目与环境余量 `env_avail`，跳过满额环境并将锁定行数收敛至 `min(limit, sum_redis_avail)`，消除 `QUEUED → RUNNING → QUEUED` 软抢占写放大；
   - `_claim_candidates` 按 `(project_id, environment_id)` 分桶并下推 `env_avail` 预算，维护跨批次项目轮转游标，彻底解决同项目下低并发环境饿死高并发环境的队头阻塞；
   - `ClaimedCase.environment_limit` 保留抢占瞬间快照，运行中修改环境并发不中断在途用例。
2. **控制面常量级减负**：
   - **单条 SQL 注入 5-GUC**：`db/session.py::_apply_rls` 合并为单条 `SELECT set_config(...), ...`；
   - **按 `task_id` 去重汇总中止轮询**：`WorkerRunner._control_poll_loop` 每 2s 对全部 `_in_flight` 去重 `task_id` 一次批量复核，发现 `ABORTING`/`ABORTED` 立即取消该任务下所有在途协程；
   - **批量租约续期**：`renew_leases_batch(worker_id, items)` 每 15s 单条 SQL 按 `(id, reclaim_count)` 批量续租，200 并发由 200 次 `UPDATE` 收敛为 1 次。
3. **Trace 写盘与 DB 事务解耦 + 独立写线程池**：
   - `TraceFileStore.write_permit()`（支持同协程嵌套防死锁）在进入 `SessionLocal()` **之前**获取许可，配合独立 `ThreadPoolExecutor(max_workers=TRACE_WRITE_CONCURRENCY)`，保证集中返回时排队写盘协程零占用 PG 连接池与行锁；
   - **行锁临界区禁止 Redis 往返**：终态 / 轮次落库仅在短事务内做 `SELECT ... FOR UPDATE` 围栏复核与 DB 列写入，任务终止意图复核改读同事务 `batch_task.control_state`，Redis 控制位与 epoch 刷新全部移到提交之后，避免 5s socket 超时拖住行锁。
4. **Provider 调用层槽位（`services/telemetry/slot.py`）**：
   - Valkey ZSET `slot:provider:{provider_id}`，动态 TTL `max(60, call_timeout * 2 + 30)`；阶段 A 槽位满立即降级 `PENDING`（仅同步底座标记 `pending_sync_fallback=True` 交阶段 B 补拉）；阶段 B 拿不到槽位顺延 5–15s 且**不递增 `telemetry_attempts`**；集群级指标通过 Valkey 聚合输出至 `/ops/workers` 与 `/metrics`。
5. **调试入口借用同一治理槽位（`services/engine/debug_slot.py`）**：
   - 单条用例调试 `POST /cases/{id}/debug`、调试发送消息 `POST /environments/{id}/debug-chat` 与同域代理调试 `domain-debug/{id}/debug-chat` 在 API 进程内执行、不经 Worker 认领，此前完全绕过四维治理；现统一借出与批量任务**完全相同**的 `slot:project:{project_id}` + `slot:environment:{env_id}`（上限取 `project.max_concurrency` / `environment.max_concurrency`），与批量任务共享被测 Agent 承载力，防止大量操作人员同时调试击穿下游；
   - 满额时在 `DEBUG_SLOT_WAIT_SECONDS`（默认 5s，0 = 立即拒绝）内带抖动短轮询，仍失败返回 `429 DEBUG_CONCURRENCY_LIMIT`；槽位持有至本次调试结束（单条调试 TTL = `CASE_HARD_TIMEOUT_SECONDS + 60`，调试发送消息 TTL = `environment.timeout_seconds + 30`），`finally` 无条件归还；
   - **fail-open**：Valkey 瞬断时记录 `DEBUG_SLOT_DEGRADED` 后放行，但仍以 DB 侧 `RUNNING` 计数封顶（与 `claim_batch` 的 AUDIT-024 兜底一致，Valkey 重启窗口内不会按满额放行）；指标 `debug_slot_acquire_total` / `debug_slot_timeout_total` 写入 Valkey `metrics:debug_slot`。

### 1.2 Worker 容器自适配容量（`services/engine/capacity.py`）

```text
if WORKER_CAPACITY_MODE == "fixed":
    effective = max(1, WORKER_MAX_CONCURRENCY)
else:
    mem_mb = read_cgroup_memory_limit_mb()  # 读取 cgroup v2/v1；无限制回退 WORKER_FALLBACK_CONCURRENCY (20)
    mem_cap = max(0, mem_mb - WORKER_MEMORY_HEADROOM_MB) // WORKER_PER_CASE_MEMORY_MB
    fd_cap  = max(1, (nofile - 128) // WORKER_SOCKETS_PER_CASE)
    base    = max(WORKER_MIN_CONCURRENCY, min(mem_cap, fd_cap))
    effective = max(1, min(WORKER_MAX_CONCURRENCY, base))  # 硬上限绝对封顶
```

- 推荐吞吐换算：$\text{所需并发} \approx \frac{\text{目标每小时任务数}}{3600} \times \text{平均单任务耗时（秒）}$；
- 长阻塞联动红线：`stop_grace_period` / `terminationGracePeriodSeconds` 必须 `>= CASE_HARD_TIMEOUT_SECONDS + 100s`（默认 1300s vs 1200s）；`TRACE_WRITE_CONCURRENCY` 必须小于 Worker DB 连接池预算；容器默认注入 `MALLOC_ARENA_MAX=2` 抑制 glibc 内存碎片。

---

## 2. 多 Worker 故障接管与代际围栏

```mermaid
sequenceDiagram
    participant WA as Worker A (原持有者)
    participant PG as PostgreSQL (行锁 + 围栏)
    participant CR as Cron (reclaim_orphans)
    participant WB as Worker B (接管者)

    WA->>PG: CLAIM (worker=WA, reclaim_count=0, lease=+60s)
    Note over WA: Worker A OOM / 失联超时 (>60s)
    CR->>PG: reclaim_orphans() -> status=QUEUED, reclaim_count=1 + 发唤醒信号
    WB->>PG: CLAIM (worker=WB, reclaim_count=1)
    WB->>PG: _adopt_execution() 行锁校验围栏 + 原子清空旧 TurnTrace/JudgeResult/FactResult 与冷盘 Trace
    Note over WA: 即使 Worker A 假死苏醒
    WA->>PG: renew_lease(worker=WA, reclaim_count=0) -> 0 行命中 -> 立即 cancel()
```

- **接管清场**：`_adopt_execution()` 在持有 `ExecutionRecord` `FOR UPDATE` 行锁且通过 `(claimed_by_worker_id, expected_reclaim_count)` 围栏校验后，若 `reclaim_count > 0`，同事务删除旧 `turn_trace`/`judge_result`/`fact_result`、清零汇总列并调用 `reset_execution_trace()` 重置冷盘文件；
- **防同 ID 脑裂**：`worker_main.py` 为每个启动实例拼接唯一 `#<6位hex>` 后缀（兼容蓝绿发布 `ops_cli drain-old` 与 `release.sh` 前缀匹配），`renew_lease` 强制校验 `(worker_id, reclaim_count)`；
- **槽位丢失分级策略（`SLOT_LOSS_POLICY`）**：Valkey 瞬断时仅告警重试不误杀长用例；Valkey 可达但连续 3 次丢槽位时，`WARN`（默认）继续跑完当前用例，`YIELD` 主动取消并让回 `QUEUED`，同事务删除本次被中止尝试已写入的 `turn_trace` / `judge_result` / `fact_result` 并复位 `turns_used=0`（不递增 `reclaim_count`，不消耗故障重试额度）；
- **幂等键**：每次执行每轮提供运行时变量 `idempotency_key = exec-{execution_id}-r{reclaim_count}-t{turn_index}`。

---

## 3. Valkey 精准多租户只读缓存（`core/cache.py`）

复用既有 Valkey/Redis 连接池，采用 **Epoch 版本号 O(1) 主动失效 + 短 TTL 兜底 + 强租户命名空间 + 零明文密钥 + Fail-Open 回源 PG**（无 Redis 或 `CACHE_ENABLED=false` 自动直穿 PG）：

| 缓存域 | Cache Key 命名空间 | 默认 TTL | Singleflight | 主动失效触发点 |
| :--- | :--- | :---: | :---: | :--- |
| **1. 三层 RBAC 权限快照** | `cache:authz:u{uid}:p{pid}:v{eu}.{ep}.{ed}.{er}` | `60s` | 否 | 用户/角色/项目/团队成员或启停写操作 `bump_epoch`（不绕过 `token_version`/PAT 吊销与 PG 5-GUC 注入） |
| **2. L2 资产只读解析** | `cache:l2:{kind}:p{pid}:d{did}:a{active}:v{plat}.{dom}.{prj}:{code}` | `120s` | 否 | L2 资产增改删/复制到本团队/共享/下线停用后按作用域 `bump_epoch`；**仅存脱敏/密文标量字段，严禁明文密钥落缓存** |
| **3. 大盘与项目总览聚合** | 团队大盘 `cache:stats:p{pid}:...`；项目总览 **`cache:domains_overview:u{uid}:...`**（按用户隔离防泄露） | `15–30s` | 是（5s 互斥；等待方指数退避约 2.9s 后回源，与锁 TTL 对齐） | 任务终态、清理完成、用例/审批/项目与团队变更时 `bump_epoch` |
| **4. Worker 进程微缓存** | 进程内有界 `OrderedDict`（≤512 项） | `5s` | — | 缓存 `BatchTask.qps_limit` 等高频点查只读元数据 |

- **严禁缓存的对象**：`execution_record` 队列/租约状态、`batch_task.control_state`、`approval_request` 审批状态、`gold_query` 取证核验、`sys_api_token` 吊销状态与 JWT 黑名单、任何明文密钥或敏感环境变量值。

---

## 4. Trace 冷热物理分治与数据保留清理

### 4.1 冷热剥离与目录分治

- **PostgreSQL 热字段**：保留状态、评分、耗时、轻量对话摘要（`turn_trace.final_answer` 截断 1000 字符；`execution_record.case_snapshot` 复用 `test_case_revision`）；
- **冷盘 Zstd 归档**：10 个重型调用链字段（`request_payload`、`response_raw`、`raw_db_data`、`tool_calls`、`evidence`、`rendered_prompt`、`simulator_thought`、`hidden_context_released`、`generated_sql`、`api_params`）及外部 `telemetry_tracks` 经 Zstd（默认级别 3）原子写入：
  `{TRACE_STORAGE_DIR}/{domain_code}/{stage_lower}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst`（读取强校验路径前缀防穿越，落盘前统一 `redact_secrets`）。
- **历史目录兼容清理**：项目晋升 / 换域后，留存清理与存储统计按 `p_{project_id}` 宽松扫描历史 `{domain}/{stage}/p_{project_id}/` 目录，避免旧目录成为既不读也不清的永久孤儿。
- **流式裁剪导出**：`GET /api/v1/tasks/{task_id}/export` 支持 `verdict` / `include` / `compress=gzip` 流式压缩与 60s 锁定单项目下载票据。
- **导出内存按字节预算约束**：结果导出（任务 JSONL / XLSX / 多轮报表、用例历史导出）两级分批——外层按 500 条游标分页控制 PG 侧 ORM 数量，内层由 `plan_hydrate_chunks` 只读 zstd 帧头估算每条 Trace 解压体积，按 `EXPORT_HYDRATE_BUDGET_BYTES`（默认 32MB，按 JSON 字节数计）切 hydrate 子批，逐子批「解压回填 → 建行 → 产出 → 释放 ORM 上的回填值」。内存峰值由字节预算而非条数决定：单条 Trace 十几 MB、整批数 GB 的任务也不会整批解压驻留导致 OOM。
- **并发导出限流**：多用户同时下载时峰值会按并发数叠加，导出在「解压回填 → 建行 → 释放」阶段持有进程级名额 `hydrate_slot`（`EXPORT_HYDRATE_CONCURRENCY`，默认 1，多 worker 时为该值 × worker 数），超出的导出在子批之间排队、交错推进；名额不覆盖向客户端发送阶段，慢客户端不占名额。`json.loads` 持 GIL，并发解压几乎不提速，实测默认 1 不损失总吞吐。

### 4.2 保留窗口与异步清理（`services/maintenance/`）

| 清理类别 | 默认保留 | 环境变量 | 到期动作与保护规则 |
| :--- | :---: | :--- | :--- |
| `trace_compaction` | 14 天 | `TRACE_RETENTION_DAYS` | 清空 `turn_trace` 10 个重字段并删除冷盘 `.json.zst`，保留轻量轮次行；前端据 `trace_expired=true` 优雅降级 |
| `execution_delete` | 30 天 | `EXECUTION_RETENTION_DAYS` | 按 `turn_trace → judge_result → fact_result → execution_record` 顺序分批删除（仅按 `finished_at` 判断，永不删运行/排队中记录） |
| `task_delete` | 30 天 | `TASK_RETENTION_DAYS` | 删除历史已终结批量任务；永久跳过启用中的 `DAILY/WEEKLY` 计划、未来 `SCHEDULED` 任务与仍有未完结执行的任务 |
| `env_archive` | 14 天 | `DEV_ENV_ARCHIVE_DAYS` | 自动归档 DEV 阶段长期闲置的 `PERSONAL` 环境 |

- **安全校验**：强制 `TASK_RETENTION_DAYS >= EXECUTION_RETENTION_DAYS >= TRACE_RETENTION_DAYS >= 1`，留存跨字段配置在写入与清理前均强制校验；永不删除 `gold_query.is_active=true` 与用例版本；默认 `CLEANUP_DRY_RUN=true` 确认后再开启真实清理；
- **接口与权限**：团队内 `/maintenance/*` 需团队 `maintenance:read` / `maintenance:write`（锁单团队 `lock:maintenance:cleanup:p_{pid}`）；平台跨团队（含停用项目/团队）清理走 `cron` 或 `POST /ops/maintenance/cleanup/run`（平台级 `ops:cleanup`，仅 `SYSTEM_ADMIN`）；支持命令行 `python scripts/cleanup_data.py --preview | --dry-run | --execute`。
