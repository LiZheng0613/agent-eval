# 数据保留与清理能力设计（全量采集 + 14/30 天保留）

> 状态：规划稿 v6（最终保留口径）  
> 前提：调用链数据是优化 Agent / 用户分析的输入，**采集阶段不允许丢字段、不允许静默截断**。  
> 策略：**全量采集 → 14 天（可配 7 天）清空调用链重字段、保留每轮对话 → 30 天删执行记录与历史批量任务 → 只保留仍在启用的计划配置**。  
> 关键约束：**30 天内用例详情必须始终可查看**；原始报文/工具调用/取数链路由 `TRACE_RETENTION_DAYS` 控制（默认 14，可改 7），**每轮 `query` / `final_answer` 对话文本保留到 `EXECUTION_RETENTION_DAYS`（默认 30）**。

---

## 1. 结论摘要

| 数据 | 默认保留期 | 配置项 | 到期动作 |
| --- | --- | --- | --- |
| 调用链明细 `turn_trace` | **14 天**（可配 7） | `TRACE_RETENTION_DAYS` | 清空重字段；`query`/`final_answer` 轻量对话保留到 30 天随执行删除 |
| 执行记录 `execution_record` | **30 天** | `EXECUTION_RETENTION_DAYS` | 删除整行 |
| 裁判明细 `judge_result` | **30 天** | 跟随 `EXECUTION_RETENTION_DAYS` | 随执行记录删除 |
| 事实结果 `fact_result` | **30 天** | 跟随 `EXECUTION_RETENTION_DAYS` | 随执行记录删除 |
| 批量任务 `batch_task`（历史任务/已停止计划） | **30 天** | `TASK_RETENTION_DAYS` | 删除任务；其执行明细一并删除 |

时间轴：

```text
0–14 天：用例详情 + 逐轮调用链 + 判分 + 事实 + 自检，全部可查
14–30 天：用例详情 + 每轮 query/final_answer + 判分 + 事实 + 自检可查；
          原始请求/响应、工具调用、取数链路不可见
30 天后：执行记录 + 历史批量任务删除；只保留仍在启用的周期计划 / 未来定时任务
```

每轮对话直接使用 `turn_trace` 的轻量行（`query` + `final_answer`），**不在 `execution_record` 重复存 `final_answer` / `last_query`**，避免冗余列和双写维护。

三个保留窗口都通过环境变量配置，不写死在代码里。调整后重启服务生效；后续如需页面在线修改，再引入 `retention_policy` 表。

---

## 2. 现状与问题定位

### 2.1 主要空间占用

| 表 | 大字段 | 说明 |
| --- | --- | --- |
| `turn_trace` | `request_payload`、`response_raw`、`raw_db_data`、`tool_calls`、`evidence`、`rendered_prompt`、`simulator_thought`、`final_answer` | 每轮完整请求/响应；SSE 还保存 `metadata`、`frames`、`content`、`extraction`。**最大头，14 天清空重字段后体积会明显下降；`query`/`final_answer` 轻量保留。** |
| `execution_record` | `case_snapshot`、`rule_result`、`judge_result`、`answer_grading`、`fact_results`、`diagnostics`、`self_check` | 每条执行冗余完整用例快照与判分明细；30 天后整条删除。 |
| `judge_result` | `judge_prompt`、`raw_response`、`reason` | 每个裁判、每条执行保存完整 Prompt 与响应；随执行记录 30 天删除。 |
| `fact_result` | `expected`、`actual` | 事实级统计依赖；随执行记录 30 天删除。 |

代码位置：

- `backend/billing_qa/models/execution.py`：`TurnTrace`、`ExecutionRecord`、`JudgeResult`。
- `backend/billing_qa/models/gold_query.py`：`FactResult`。
- `backend/billing_qa/services/engine/executor.py`：`_save_turn`、`_finalize`。
- `backend/billing_qa/services/adapter/target_api.py`：SSE 响应与原始报文构造。

### 2.2 现有能力缺口

1. `settings.task_retention_days` 已定义（`backend/billing_qa/core/config.py:82`，`.env.example:44`），但全仓库没有任何读取方。
2. 没有执行记录/任务删除接口；`task:delete` 权限已存在，但没有对应 `@router.delete`。
3. 没有后台清理任务、批量删除、库容统计或清理审计。
4. 执行记录删除后，任务详情、用例趋势、Trace 页需要明确的“已按保留策略清理”兜底。
5. `GET /tasks/{id}/metrics` 和 `unfinished_cases` 依赖执行记录实时计算；14–30 天执行记录还在，30 天后任务本身也删除，因此需要区分“明细已清理但任务保留”和“任务已删除”两种状态。
6. `batch_task` 与 `execution_record` 之间是 `ON DELETE CASCADE`，删除任务会级联删除执行记录；清理顺序必须显式控制，避免误删仍在启用的计划。

---

## 3. 保留策略

### 3.1 14 天（可配 7 天）清理什么

**不删除 `turn_trace` 整行**，而是清空重字段、保留轻量对话。原因是 `final_answer` 就在 `turn_trace` 里，直接删行会把 Agent 回复也删掉。

`TRACE_RETENTION_DAYS` 控制的是**原始调用链重字段**的保留天数，默认 14 天；如果实际使用后空间仍大，直接把配置改为 7 天即可。对话文本不受这个配置影响，仍然保留到 `EXECUTION_RETENTION_DAYS`（默认 30 天）。

到期时清空：

- `request_payload` / `response_raw`（含完整 SSE 帧、响应体、提取轨迹）
- `raw_db_data` / `tool_calls` / `evidence`
- `rendered_prompt` / `simulator_thought` / `hidden_context_released`
- `generated_sql` / `api_params`（属于调用链细节）
- 逐轮 `rule_check` 可按需保留；它体积小，便于解释失败原因

到期时保留：

- `execution_id` / `turn_index` / `created_at`
- `query`（本轮用户输入）
- `final_answer`（本轮 Agent 回复）
- `input_source` / `simulator_status` / `session_id`
- `intent` / `ttft_ms` / `latency_ms` / `simulator_prompt_tokens` / `simulator_completion_tokens`

不需要给 `execution_record` 增加 `final_answer` / `last_query`：每轮对话已经在轻量 `turn_trace` 行里，执行详情直接读取 `turns` 即可；列表页不展示回复摘要，点进详情查看。

因此在 `TRACE_RETENTION_DAYS`–`EXECUTION_RETENTION_DAYS`（默认 14–30 天）之间：

- 用例详情仍可打开；
- 执行结果、总分、通过状态、耗时、token 仍可查；
- `case_snapshot` 仍可查，能还原执行时的用例配置；
- `judge_result` 的分数、维度、标签、原因仍可查；
- `fact_result` 的期望/实际/通过/证据仍可查；
- `diagnostics`、`self_check`、人工标记仍可查；
- **每轮 `query` / `final_answer` 仍可查**，可以看到上次回复了什么；
- 只有原始请求/响应、工具调用、取数链路、渲染 Prompt 不可见。

### 3.2 30 天删除什么

删除执行域的全部历史数据，并按顺序清理：

1. 剩余的 `turn_trace`（兜底）；
2. `judge_result`；
3. `fact_result`；
4. `execution_record`；
5. `batch_task`（仅限历史任务/已停止计划）。

30 天后：

- 历史批量任务从任务列表消失；`GET /tasks/{id}` 返回 404；
- 任务执行明细、任务汇总指标都不再保留；
- 用例详情的历史执行列表为空，页面提示“执行明细已按 30 天保留策略清理”；
- 用例趋势、稳定率只统计最近 30 天；
- 单条 Trace 返回 404 或“记录已清理”。

**必须保留的 `batch_task` 例外**：

- 仍在启用的周期计划（`DAILY` / `WEEKLY` 且 `schedule_active=true`）：计划行是调度配置，不是历史详情，删掉会直接停止后续调度；
- 尚未执行的未来定时任务（`SCHEDULED` 且 `next_run_at > now`）；
- 正在运行 / 等待运行的任务（`RUNNING` / `PENDING` / `SCHEDULED`，或 `control_state` 为 `RUNNING` / `ABORTING`）。

上述任务只删除其 30 天前的历史执行明细，任务/计划本身保留。计划被停止（`schedule_active=false`）后，再按 `TASK_RETENTION_DAYS` 删除。

### 3.3 建议默认矩阵

| 数据类别 | 表 | 保留期 | 到期动作 | 备注 |
| --- | --- | --- | --- | --- |
| 调用链明细 | `turn_trace` | 14 天 | 清空重字段，保留 `query`/`final_answer` 轻量行 | 最大空间头；14 天后不再回放原始链路 |
| 执行记录 | `execution_record` | 30 天 | 删除整行 | 用例详情/稳定率按此窗口 |
| 裁判明细 | `judge_result` | 30 天 | 随执行删除 | 保留到执行到期 |
| 事实结果 | `fact_result` | 30 天 | 随执行删除 | 若需更长事实统计，加日聚合 |
| 调试/沙盒执行 | `execution_record.source in (DEBUG, SANDBOX)` | 7 天 | 删除整行 | 调试数据价值低，可更短 |
| 批量任务 | `batch_task` | 30 天 | 删除任务及其明细 | 仍在启用的周期/未来计划例外保留 |
| 取证快照 | `gold_query` | 活跃版本永久 | 非活跃保留最近 20 条/用例 | 与执行记录分开治理 |
| 用例版本 | `test_case_revision` | 最近 50 版/用例 | 超出且超过 180 天删除 | 冻结/发布版本建议永久 |
| 审计日志 | `sys_audit_log` | 365 天 | 删除 | 合规可调大 |
| 候选池 | `case_candidate` | 180 天 | 删除 REJECTED/PROMOTED | 待分诊保留 |
| 判分器自检 | `grader_eval` | 180 天 | 删除 | 只保留近期结果 |

> 14 天是调用链的默认值，可配成 7/14/21；30 天是执行记录的默认值，可配成 14/30；任务默认 30 天。三个窗口独立，但建议保持 `TRACE_RETENTION_DAYS <= EXECUTION_RETENTION_DAYS <= TASK_RETENTION_DAYS`，避免任务先于执行记录被删除导致级联误删。

---

## 4. 全量采集修正（必须先做）

### 4.1 当前会丢信息的截断点

| 位置 | 现状 | 影响 |
| --- | --- | --- |
| `backend/billing_qa/services/adapter/target_api.py:430` | SSE 只保存 `sse_result.frames[-50:]` | 超过 50 帧的早先帧丢失，调用链不完整 |
| `backend/billing_qa/services/engine/executor.py:823` | `error_message = message[:4000]` | 异常信息超过 4000 字符被截断 |
| `backend/billing_qa/services/adapter/target_api.py:284/389` | 异常文本 `response.text[:300]` | 错误响应细节可能不足以定位问题 |
| `backend/billing_qa/services/engine/executor.py:775-783` | `fact_id[:64]`、`label[:200]`、`reason[:512]`、`evidence_ref[:256]` | 事实字段被列长度截断；`expected/actual` 本体仍是完整 JSON |
| 请求头处理 | `_sanitize_headers` 脱敏 `Authorization` 等 | 这是安全要求，不属于“漏采集”；保留 |

### 4.2 修正原则

- **不在采集端做截断/降采样**；不引入 `TRACE_MAX_*_BYTES`、`FAIL_ONLY`、`frames[-N:]` 之类配置。
- SSE 保存全部帧；如果单次响应异常大，不要静默截断，而是**显式失败并告警**，由执行记录标记为采集异常。
- `error_message` 改为 `Text` 全量保存；异常响应文本在错误对象中保留完整内容，页面展示时再折叠。
- `FactResult.reason` 等字段如果确实需要完整分析，改为 `Text` 或把完整明细放进 `expected/actual` JSON，避免列长度截断。
- 请求/响应头继续脱敏，但请求体、响应体、工具调用、证据、SSE 帧全量保存。
- PostgreSQL 的 `JSON` 列本身会走 TOAST 压缩，不需要用截断换空间；容量问题交给 14 天保留期解决。

### 4.3 采集完整性验收

- 同一 SSE 响应，原始帧数 = `turn_trace.response_raw.frames` 数量（不再固定 50）。
- 长错误信息（> 4000 字符）落库后长度与原始一致。
- 大响应（例如 5 MB）能完整落库；如触发保护阈值，执行状态为采集失败且告警，而不是“成功但少数据”。
- 任何页面/导出读取到的字段，与采集时写入的字段一致。

---

## 5. 清理服务设计

### 5.1 模块划分

```text
backend/billing_qa/services/maintenance/
├── __init__.py
├── retention.py       # 保留窗口解析与安全校验
├── cleanup.py         # 清理编排、批量删除、dry-run、统计
├── archive.py         # 可选：删除前归档
└── dispatcher.py      # 后台定时调度（单实例锁）
```

新增 ORM：

- `backend/billing_qa/models/maintenance.py`
  - `MaintenanceRun`：一次清理运行的审计与结果（触发方式、操作人、dry-run、类别、统计、状态、错误、起止时间）。
  - 二期可加 `RetentionPolicy`，把窗口配置从环境变量迁到数据库。

新增 API：

- `backend/billing_qa/api/v1/maintenance.py`

### 5.2 清理步骤

1. **调用链瘦身（默认 14 天，可配 7 天）**
   - 条件：`execution_record.finished_at < now - TRACE_RETENTION_DAYS`，且执行状态不是 `RUNNING/PENDING`。
   - 动作：批量 `UPDATE turn_trace`，清空 `request_payload` / `response_raw` / `raw_db_data` / `tool_calls` / `evidence` / `rendered_prompt` / `simulator_thought` / `hidden_context_released` / `generated_sql` / `api_params`。
   - 保留：`query` / `final_answer` / `turn_index` / `input_source` / `simulator_status` / `session_id` / `intent` / `latency_ms` / `ttft_ms` / token 等轻量字段。
   - 频率：建议每天一次低峰执行；如果单日量大，改为每 6 小时一次。

2. **删除过期执行记录（默认 30 天）**
   - 条件：`finished_at < now - EXECUTION_RETENTION_DAYS`，且任务不在 `RUNNING/PENDING/SCHEDULED`，`control_state` 不在 `RUNNING/ABORTING`。
   - 顺序：先删 `turn_trace` 轻量行（随执行到期）→ `judge_result` → `fact_result` → `execution_record`。
   - 频率：每天一次，低峰执行。

3. **删除过期批量任务（默认 30 天）**
   - 候选条件（满足其一即可）：
     - 立即执行任务：`schedule_type=IMMEDIATE` 且 `finished_at < now - TASK_RETENTION_DAYS`；
     - 一次性定时任务：`schedule_type=SCHEDULED` 且已执行完（`finished_at` 非空）且早于窗口；
     - 已停止的周期计划：`schedule_type in (DAILY, WEEKLY)`、`schedule_active=false`，且 `updated_at` 早于窗口；
     - 计划派生的历史执行任务：`schedule_source_id is not null`，且 `finished_at` 早于窗口。
   - 排除条件（任一命中即跳过）：
     - `status in (RUNNING, PENDING, SCHEDULED)`；
     - `control_state in (RUNNING, ABORTING)`；
     - 周期计划 `schedule_active=true`；
     - 未来定时任务 `next_run_at > now`；
     - 任务仍有未完成的执行记录（兜底保护）。
   - 顺序：先确认该任务的 `execution_record` 已删除或同步删除，再删除 `batch_task`；删除任务会通过 `ON DELETE CASCADE` 兜底清理残余执行记录。
   - 频率：每天一次，低峰执行；单批删除，避免自引用外键 `schedule_source_id` / `round_prev_id` 的长事务。

4. **辅助数据清理**
   - `gold_query`：非活跃且超过窗口，保留最近 20 条/用例。
   - `test_case_revision`：超过 180 天且超出每用例 50 版；冻结/发布版本跳过。
   - `sys_audit_log`：超过 365 天。
   - `case_candidate`：REJECTED/PROMOTED 超过 180 天。
   - `grader_eval`：超过 180 天。

5. **统计维护**
   - 清理后对相关表执行 `ANALYZE`。
   - 按需在维护窗口执行 `VACUUM` / `pg_repack`；不在线跑 `VACUUM FULL`。

### 5.3 批量删除 SQL 形态

```sql
-- 14 天：批量清空 turn_trace 重字段，保留 query/final_answer 轻量对话
WITH victims AS (
    SELECT t.id
    FROM turn_trace t
    JOIN execution_record e ON e.id = t.execution_id
    WHERE e.finished_at < :trace_cutoff
      AND e.status NOT IN ('RUNNING', 'PENDING')
    ORDER BY t.id
    LIMIT :batch_size
    FOR UPDATE SKIP LOCKED
)
UPDATE turn_trace t
SET request_payload = NULL,
    response_raw = NULL,
    raw_db_data = NULL,
    tool_calls = NULL,
    evidence = NULL,
    rendered_prompt = NULL,
    simulator_thought = NULL,
    hidden_context_released = NULL,
    generated_sql = NULL,
    api_params = NULL
FROM victims v
WHERE t.id = v.id;

-- 30 天：先选执行 victim，再按子表顺序删除
WITH victims AS (
    SELECT id
    FROM execution_record
    WHERE finished_at < :execution_cutoff
      AND status NOT IN ('RUNNING', 'PENDING')
    ORDER BY id
    LIMIT :batch_size
    FOR UPDATE SKIP LOCKED
)
SELECT id FROM victims;

-- 30 天：删除历史批量任务（排除仍在启用的计划与未来任务）
WITH victims AS (
    SELECT id
    FROM batch_task
    WHERE id IN (
        -- 立即执行/已结束的任务
        SELECT id FROM batch_task
        WHERE schedule_type = 'IMMEDIATE'
          AND finished_at < :task_cutoff
        UNION ALL
        -- 已执行完的一次性定时任务
        SELECT id FROM batch_task
        WHERE schedule_type = 'SCHEDULED'
          AND finished_at < :task_cutoff
        UNION ALL
        -- 已停止的周期计划
        SELECT id FROM batch_task
        WHERE schedule_type IN ('DAILY', 'WEEKLY')
          AND schedule_active = false
          AND updated_at < :task_cutoff
        UNION ALL
        -- 计划派生的历史执行任务
        SELECT id FROM batch_task
        WHERE schedule_source_id IS NOT NULL
          AND finished_at < :task_cutoff
    )
      AND status NOT IN ('RUNNING', 'PENDING', 'SCHEDULED')
      AND control_state NOT IN ('RUNNING', 'ABORTING')
      AND NOT (schedule_type IN ('DAILY', 'WEEKLY') AND schedule_active = true)
      AND (next_run_at IS NULL OR next_run_at <= now())
      AND NOT EXISTS (
          SELECT 1 FROM execution_record e
          WHERE e.task_id = batch_task.id
            AND (e.status IN ('RUNNING', 'PENDING') OR e.finished_at IS NULL)
      )
    ORDER BY id
    LIMIT :batch_size
    FOR UPDATE SKIP LOCKED
)
DELETE FROM batch_task t
USING victims v
WHERE t.id = v.id;
```

注意事项：

- 每批 `commit`，批间 `sleep(cleanup_sleep_ms)`，避免 WAL/IO 突刺。
- 每轮最多 `cleanup_max_batches_per_cycle` 批，处理不完下次继续；可中断、可重入。
- 只按 `finished_at` 判断，且排除运行中状态；不能只看 `started_at`。
- 与任务生命周期联动：任务 `RUNNING/PENDING/SCHEDULED` 或 `control_state=RUNNING/ABORTING` 时跳过。
- 子表显式删除比依赖 `ON DELETE CASCADE` 更可控，也便于先归档。
- 14 天清理不能删 `execution_record`，也不能清空其上的 `case_snapshot` / `judge_result` / `fact_results`，否则会破坏“30 天内用例详情可查”的约束。

### 5.4 单日量大时的优化：按天分区

`turn_trace` 只有 14 天保质期，如果单日写入量很大，**按 `created_at` 做日分区 + `DROP PARTITION`** 比批量 `DELETE` 更优：

- 到期直接 `DROP TABLE turn_trace_2026_11_16`，不产生大量死元组，空间立即释放。
- 代价：`turn_trace` 主键需调整为 `(id, created_at)`，ORM 与外键需要评估；分区表的外键/唯一约束组合较复杂。
- 建议：一期先批量 `DELETE`，观察单日数据量与清理耗时；如果每天清理超过维护窗口，再上分区。

### 5.5 分布式锁与调度

复用 `backend/billing_qa/core/control_store.py`：

- 锁名：`maintenance:cleanup`
- TTL：`CLEANUP_LOCK_TTL_SECONDS`（建议 3600）
- 运行期间续租；拿不到锁返回「已有实例在执行」。
- `CleanupDispatcher` 参照 `services/engine/schedule.py` 的 `ScheduleDispatcher`，在 `main.py` 的 `lifespan` 中启动/停止。
- 提供 CLI：`backend/scripts/cleanup_data.py --dry-run --category trace --before 14d`，便于低峰手动执行。

### 5.6 dry-run 与预览

`preview` 不写库，返回：

- 待删除的 `turn_trace` 行数、`execution_record` 行数；
- 最早/最晚时间；
- 预计释放空间（采样 `pg_column_size` 或表大小估算）；
- 因运行中任务被跳过的数量；
- 当前窗口配置。

真实执行前，前端二次确认并展示待删除数量。

### 5.7 归档（可选，默认关闭）

如果 14/30 天后数据不再用于分析，归档不是默认需求。若后续有合规/追溯诉求，可在删除前按批导出：

```text
archive/2026/11/turn_trace_20261116_000001.jsonl.gz
archive/2026/11/execution_20261130_000001.jsonl.gz
```

要求：写完、`fsync`、校验行数/大小后才删除源数据；归档失败则跳过删除并告警。

---

## 6. 对统计与页面的影响

### 6.1 统计窗口

执行记录 30 天删除后，以下入口的“全部历史”语义会变化：

| 入口 | 现状 | 建议 |
| --- | --- | --- |
| 大盘 / 执行统计 | 支持 `all_time=true` | 默认窗口 30 天；`all_time` 改为“近 30 天（保留上限）”或隐藏 |
| 用例详情趋势 | 「查看全部历史」「导出全部历史」 | 文案改为“近 30 天可保留历史”，或按保留窗口截断 |
| 用例稳定率 | 近 N 次执行 | 保留窗口内计算；30 天后自然只剩最近记录 |
| 任务详情 | 执行明细列表 | 14–30 天明细为空但任务还在，提示“执行明细已清理”；30 天后任务本身删除，返回 404 |
| 单条 Trace | 逐轮调用链 | 14 天后原始报文/工具调用显示已清理，但每轮 `query`/`final_answer` 仍可看 |

如果产品仍需要长期通过率趋势，建议二期增加按日聚合表 `execution_daily_stat` / `fact_daily_stat`，在删除前刷新；一期先把窗口对齐，避免“看起来有全部、其实只有 30 天”。

### 6.2 30 天内用例详情必须可查看

14 天清理只清空 `turn_trace` 的重字段，因此 `CaseDetailView` 的以下区域不受影响：

- 执行记录列表（来自 `execution_record`）
- 执行结果/状态/总分/耗时/Token
- 用例快照 `case_snapshot`
- 判分聚合 `judge_result`、答案契约 `answer_grading`
- 事实结果 `fact_result` / `fact_results`
- 诊断 `diagnostics`
- 追问自检 `self_check`（含结论，不依赖 `turn_trace` 行）
- 人工标记
- **每轮 `query` / `final_answer`**（`turn_trace` 轻量行直接提供）

只有以下区域会变空：

- 原始请求/响应报文
- 逐轮工具调用、SQL、取数证据
- 渲染后的模拟器 Prompt / 模拟器思考

### 6.3 页面兜底建议

- 不需要后端新增 `trace_expired` / `trace_retention_days` 字段：前端直接判断 `turn_trace.request_payload` 和 `turn_trace.response_raw` 是否为空。如果本轮存在 `query` / `final_answer`，但 `request_payload` / `response_raw` 为 `null`，就在调用链区域显示“原始调用链已超过保留期清理”，对话区继续正常展示。
- 不需要给 `CaseExecutionItem` 增加 `final_answer` 摘要：列表保持现状，点击执行详情查看每轮回复即可，避免为列表再引入冗余字段和查询。
- `CaseDetailView` 执行记录为空且用例存在历史时，显示“执行明细已按 30 天保留策略清理”，不要显示成“从未执行”。
- `TaskDetailView`：
  - 14–30 天：任务还在但执行明细为空，实时指标回退到 `batch_task.summary`，并提示明细已清理；
  - 30 天后：任务已删除，`GET /tasks/{id}` 返回 404，前端跳回任务列表并提示“任务已超过 30 天保留期清理”；
  - `unfinished_cases` 对终态任务直接返回 0，避免已完成任务被误判为可续做。
- 任务列表不再展示已删除任务；仍在启用的周期计划保留，但其“历次执行”为空时提示“历史执行已清理”。

---

## 7. 配置项建议

```ini
# ============ 数据保留与清理 ============
# 总开关；默认开启，每天由后台任务自动触发
CLEANUP_ENABLED=true
# 只统计不删除；首次上线建议 true，确认后改 false 即长期自动清理
CLEANUP_DRY_RUN=true
# 每日自动清理时刻（服务器本地时间，HH:MM）
CLEANUP_RUN_AT=03:00
# 批处理参数
CLEANUP_BATCH_SIZE=500
CLEANUP_MAX_BATCHES_PER_CYCLE=200
CLEANUP_SLEEP_MS=50
CLEANUP_LOCK_TTL_SECONDS=3600

# 核心保留窗口（天）——三个都做成配置
# TRACE_RETENTION_DAYS：只控制原始调用链重字段（报文/SSE/工具调用/取数证据）的保留期；
# 每轮 query/final_answer 对话文本跟随 EXECUTION_RETENTION_DAYS，不受此值影响。
# 默认 14，空间压力大时可直接改为 7。
TRACE_RETENTION_DAYS=14
# 执行记录 + 轻量对话（每轮 query/final_answer）+ 裁判/事实的保留期
EXECUTION_RETENTION_DAYS=30
# 历史批量任务保留期；仍在启用的周期/未来计划不受此限制
TASK_RETENTION_DAYS=30

# 可选：调试/沙盒更短
SANDBOX_EXECUTION_RETENTION_DAYS=7

# 辅助数据
AUDIT_LOG_RETENTION_DAYS=365
CASE_REVISION_KEEP_PER_CASE=50
CASE_REVISION_RETENTION_DAYS=180
GOLD_QUERY_KEEP_PER_CASE=20
CANDIDATE_RETENTION_DAYS=180
GRADER_EVAL_RETENTION_DAYS=180

# 统计窗口（建议与 EXECUTION_RETENTION_DAYS 对齐）
STATS_DEFAULT_WINDOW_DAYS=30

# 可选归档
ARCHIVE_ENABLED=false
ARCHIVE_DIR=./data/archive
ARCHIVE_FORMAT=jsonl.gz
```

配置校验建议：

- `TRACE_RETENTION_DAYS >= 1`
- `EXECUTION_RETENTION_DAYS >= TRACE_RETENTION_DAYS`
- `TASK_RETENTION_DAYS >= EXECUTION_RETENTION_DAYS`，避免任务先于执行记录删除导致级联误删
- 三者都支持通过环境变量覆盖，不要求重启后立即清理；下一次调度生效。
- `TASK_RETENTION_DAYS` 原配置已存在但未使用，本次直接复用，不再新增同义配置。

---

## 8. API 与权限

新增 `backend/billing_qa/api/v1/maintenance.py`：

| 方法 | 路径 | 说明 | 权限 |
| --- | --- | --- | --- |
| GET | `/maintenance/storage` | 表大小、行数、最早/最晚时间、可清理估算 | `maintenance:read` |
| GET | `/maintenance/retention` | 当前保留策略（含调用链/执行记录/任务三个窗口） | `maintenance:read` |
| POST | `/maintenance/cleanup/preview` | dry-run 统计 | `maintenance:read` |
| POST | `/maintenance/cleanup/run` | 触发清理（可 dry-run） | `maintenance:write` |
| GET | `/maintenance/cleanup/status` | 最近运行状态 | `maintenance:read` |
| GET | `/maintenance/runs` | 清理历史 | `maintenance:read` |

权限：

- 在 `core/permissions.py` 增加 `MAINTENANCE_READ = "maintenance:read"`、`MAINTENANCE_WRITE = "maintenance:write"`。
- 默认授予 `SYSTEM_ADMIN`。
- 手动清理写 `sys_audit_log`，`action=maintenance:cleanup`，记录类别、dry-run、行数、时间窗。

---

## 9. 数据模型与迁移

1. `maintenance_run` 表：
   - `id`、`job_name`、`trigger`（MANUAL/SCHEDULE）、`operator`、`dry_run`
   - `status`（RUNNING/SUCCESS/FAILED/PARTIAL）、`categories` JSON、`stats` JSON
   - `started_at`、`finished_at`、`error_message`
2. 不新增 `execution_record` 回复列；对话文本继续由 `turn_trace.query/final_answer` 提供。
3. 清理索引：
   - `execution_record (finished_at)` 或 `(status, finished_at)`。
   - 现有 `ix_execution_started` 覆盖不了 `finished_at` 过滤；建议新增。
   - `turn_trace` 已有 `ix_turn_trace_exec_turn(execution_id, turn_index)`，清理够用。
4. 二选一：
   - 一期不建聚合表，统计窗口直接对齐 30 天；
   - 若要保留“全部历史”，再加 `execution_daily_stat`、`fact_daily_stat`。
5. 删除执行记录/任务后：
   - `GET /executions/{id}` 返回 404，前端提示“记录已按保留策略清理”。
   - 14–30 天任务详情执行列表不为空（轻量对话仍在），但原始链路区域显示已清理。
   - 30 天后 `GET /tasks/{id}` 返回 404，前端跳回任务列表并提示“任务已超过 30 天保留期清理”。
   - 仍在启用的周期计划保留，但其历史执行列表为空时提示“历史执行已清理”。
6. 若后续做日分区：
   - `turn_trace` 按 `created_at` 日分区，`DROP PARTITION` 替代 `DELETE`；
   - 需要评估主键 `(id, created_at)` 与外键兼容性，建议二期单独做。

---

## 10. 可观测性与告警

日志：

- `cleanup.start` / `cleanup.batch` / `cleanup.category.done` / `cleanup.finish`
- 每批记录类别、行数、耗时、累计释放估算。

指标：

- 最近一次清理状态、耗时、删除行数；
- 各表大小与增长速度；
- 待清理行数；
- 数据库磁盘使用率、死元组数、表膨胀率。

告警：

- 磁盘使用率 > 80%；
- 清理连续失败 2 次；
- 待清理行数持续增长但清理未推进；
- 单批耗时超过阈值。

---

## 11. 安全与回滚

- 默认 dry-run；真实删除需显式开关 + 页面二次确认 + 权限。
- 永不删除 `RUNNING/PENDING/SCHEDULED` 任务及其执行记录。
- 永不删除仍在启用的周期计划（`DAILY/WEEKLY` + `schedule_active=true`）和未来定时任务（`next_run_at > now`）。
- 永不删除 `gold_query.is_active=true`、已冻结/已发布用例版本。
- 归档开启时，归档校验失败不删除。
- 手动清理写审计日志。
- 开启真实删除前至少完成一次全库备份，并验证恢复。
- 配置回滚：关闭 `CLEANUP_ENABLED` 即可停止后续清理；把 `TRACE_RETENTION_DAYS` 调大只能阻止后续删除，已被删除的调用链不可恢复。

---

## 12. 分阶段实施

| 阶段 | 内容 | 验收 |
| --- | --- | --- |
| P0 采集完整性 | 去掉 SSE `frames[-50:]`、`error_message[:4000]` 等截断；确认全量落库 | 长响应/长错误完整；帧数一致 |
| P1 可观测与预览 | 库容统计、保留策略（14/30/30 可配）、dry-run 预览、CLI | 预览不写库；返回待删行数 |
| P2 调用链 14 天瘦身 | 批量清空 `turn_trace` 重字段、保留 `query`/`final_answer`；单实例锁、调度器 | 14 天后原始链路不可回放；30 天内每轮对话和最后一轮回复仍可查 |
| P3 执行记录与任务 30 天清理 | 删除 `execution_record` + 子表 + 历史 `batch_task`；页面兜底；统计窗口对齐 | 30 天外执行/历史任务不再出现；稳定率窗口正确；活动计划不被误删 |
| P4 可选优化 | 归档、按日聚合、日分区、pg_repack | 按实际容量决定 |

建议顺序：先 P0 修正采集，再 P1 dry-run 一周，确认每天删除量与释放空间，然后开 P2/P3。

---

## 13. 验收用例

- 第 15 天：用例详情、执行结果、判分、事实、自检、人工标记全部可查看；每轮 `query`/`final_answer` 和最后一轮回复仍可看；原始报文/工具调用/取数链路显示已清理。
- 第 29 天：用例详情仍正常；执行记录列表、稳定率、趋势包含该执行；执行详情仍能看到最后回复。
- 第 31 天：执行记录已删除；历史批量任务也从任务列表消失；`GET /tasks/{id}` 返回 404；仍在启用的周期计划仍保留并可继续调度。
- 运行中的任务即使用户把窗口调到 1 天，也不会被清理。
- `TRACE_RETENTION_DAYS=14`、`EXECUTION_RETENTION_DAYS=30`、`TASK_RETENTION_DAYS=30` 修改后，下一次调度按新窗口执行。
- 将 `TRACE_RETENTION_DAYS` 改为 7 后：第 8 天原始报文/工具调用被清空，但每轮 `query`/`final_answer` 仍保留到第 30 天。
- 删除历史任务时不会误删仍在启用的周期计划、未来定时任务或运行中任务。
- dry-run 行数与真实执行行数一致（允许并发新增的小差异）。
- 两个实例同时触发清理，只有一个执行。
- 清理中断后下次可继续，不重复删除、不报主键冲突。
- 全量采集验收：SSE 帧数、长错误、大响应均不丢数据。
- 清理后 30 天通过率/事实通过率与清理前一致。

---

## 14. 待确认问题

> 已确认：保留**每轮** `query` / `final_answer`，不只保留最后一轮；`TRACE_RETENTION_DAYS` 默认 14，可按需改为 7。

1. 仍在启用的周期计划/未来定时任务必须保留，否则会停止后续调度；请确认这个例外。
2. 14–30 天之间是否只保留 `judge_result` 的分数/原因，也清空 `judge_prompt` / `raw_response`？当前建议**不清空**，保持执行记录完整到 30 天；如空间仍大，再加 `JUDGE_RAW_RETENTION_DAYS=14`。
3. “全部历史”入口是否可以改为“近 30 天（保留上限）”，还是必须保留长期趋势（需要按日聚合）？
4. 调试/沙盒执行是否用更短窗口（如 7 天）？
5. 是否需要删除前归档？默认建议关闭，避免把容量问题转移到磁盘。
6. 清理权限只给系统管理员，还是运维角色也可执行？

---

## 15. 已落地实现

### 配置

```ini
TRACE_RETENTION_DAYS=14
EXECUTION_RETENTION_DAYS=30
TASK_RETENTION_DAYS=30
CLEANUP_ENABLED=true
CLEANUP_DRY_RUN=true
CLEANUP_RUN_AT=03:00
CLEANUP_BATCH_SIZE=500
CLEANUP_MAX_BATCHES_PER_CYCLE=200
CLEANUP_SLEEP_MS=50
CLEANUP_LOCK_TTL_SECONDS=3600
```

默认 `CLEANUP_ENABLED=true`、`CLEANUP_DRY_RUN=true`：服务启动后会在每天 `CLEANUP_RUN_AT`（默认 03:00）自动触发一次；首次上线先看 dry-run 统计，确认后把 `CLEANUP_DRY_RUN` 改为 `false`，之后长期自动清理，不需要手工触发。CLI 仅用于应急/验证：

```bash
# 查看待清理数量
python scripts/cleanup_data.py --preview

# 干跑（只写运行记录，不删数据）
python scripts/cleanup_data.py --dry-run

# 真实执行（覆盖 CLEANUP_DRY_RUN）
python scripts/cleanup_data.py --execute

# 只处理调用链 / 执行记录 / 历史任务
python scripts/cleanup_data.py --execute --category trace
python scripts/cleanup_data.py --execute --category execution
python scripts/cleanup_data.py --execute --category task
```

### 代码位置

- `backend/billing_qa/core/config.py`：保留窗口与清理批处理配置。
- `backend/billing_qa/models/maintenance.py`：`maintenance_run` 运行审计。
- `backend/billing_qa/services/maintenance/`：策略、清理服务、后台调度器。
- `backend/billing_qa/api/v1/maintenance.py`：`/maintenance/retention`、`/cleanup/preview`、`/cleanup/run`、`/runs`。
- `backend/billing_qa/core/permissions.py`：`maintenance:read` / `maintenance:write`。
- `backend/migrations/versions/b6d1e3f5a7c9_add_maintenance_run.py`：新表与清理索引。
- `backend/scripts/cleanup_data.py`：CLI。
- `backend/tests/test_maintenance_retention.py`：策略/入口单元测试。

### 上线前

1. 执行 `python -m alembic upgrade head`（或 `python -m billing_qa.db.init_db`）应用迁移。
2. 保持 `CLEANUP_ENABLED=true`、`CLEANUP_DRY_RUN=true`，观察每天 03:00 的 dry-run 统计；也可先手动 `--preview` 核对。
3. 确认无误后设置 `CLEANUP_DRY_RUN=false`，之后每天自动清理，无需手工触发。
4. 多实例部署时依靠 `control_store` 的 `maintenance:cleanup` 锁保证只有一个实例真正执行。

### 测试覆盖

定时任务与清理服务的测试见：

- `backend/tests/test_maintenance_retention.py`
- `backend/tests/test_maintenance_cleanup_integration.py`

覆盖场景：

- 每日触发时间计算（当天/跨天）；
- `CLEANUP_ENABLED` 开关；
- `tick()` 实际调用 `CleanupService.run(trigger="SCHEDULE")`；
- 14 天只清空重字段、保留 `query/final_answer`；
- 30 天删除执行记录、裁判、事实、历史任务；
- 近期数据不删；
- 运行中任务、活动周期计划、未来定时任务不删；
- 有近期执行记录的任务不删；
- dry-run 不修改数据；
- 分布式锁互斥；
- 单批 `batch_size/max_batches_per_cycle` 限制；
- 运行失败写入 `maintenance_run.status=FAILED`；
- 第二次运行幂等，返回 0 行。
