---
doc_id: ARCH-004
title: 数据保留策略与异步清理架构设计
status: Accepted
version: 1.1.0
created: 2026-12-03
updated: 2026-12-05
scope: Backend / Storage / Maintenance / Cron
---

# ARCH-004：数据保留策略与异步清理架构设计

> 范围：`turn_trace`、`execution_record`、`judge_result`、`fact_result`、`batch_task`、个人调测环境。
> 关键约束：执行记录默认保留 30 天；原始调用链重字段默认保留 14 天；仍在启用的周期计划、未来定时任务和运行中任务不删除。全平台跨租户清理入口权限收敛详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 5.2 节。

---

## 1. 保留窗口

| 数据 | 默认保留 | 配置 | 到期动作 |
| --- | :---: | --- | --- |
| `turn_trace` 重字段 | 14 天 | `TRACE_RETENTION_DAYS` | 清空原始报文、工具调用、证据、渲染 Prompt 等；轻量行保留 |
| `execution_record` | 30 天 | `EXECUTION_RETENTION_DAYS` | 删除执行记录及子表 |
| `judge_result` / `fact_result` | 30 天 | 跟随 `EXECUTION_RETENTION_DAYS` | 随执行记录删除 |
| `batch_task` 历史任务 | 30 天 | `TASK_RETENTION_DAYS` | 删除历史任务及其执行明细 |
| 个人调测环境 | 14 天 | `DEV_ENV_ARCHIVE_DAYS` | `PERSONAL` 环境自动归档 |

时间轴（默认）：

```text
0–14 天：用例详情 + 逐轮调用链 + 判分 + 事实 + 自检，全量可查
14–30 天：用例详情 + 每轮 query/final_answer + 判分 + 事实 + 自检可查；
          原始请求/响应、工具调用、取数链路不可见
30 天后：执行记录与历史任务删除；仍在启用的计划保留
```

### 1.1 Trace 14 天清理

不删除 `turn_trace` 整行，只清空 10 个重字段：

- `request_payload` / `response_raw`
- `raw_db_data` / `tool_calls` / `evidence`
- `rendered_prompt` / `simulator_thought` / `hidden_context_released`
- `generated_sql` / `api_params`

保留轻量字段：

- `execution_id` / `turn_index` / `created_at`
- `query` / `final_answer` / `session_id`
- `input_source` / `simulator_status` / `intent`
- `latency_ms` / `ttft_ms` / 模拟器 token

> `execution_record.final_answer` 不重复保存；对话文本来自 `turn_trace`。

### 1.2 执行记录 30 天清理

删除顺序：

```text
turn_trace → judge_result → fact_result → execution_record → batch_task
```

`batch_task` 仅删除历史任务/已停止计划，以下对象永久跳过：

- `DAILY` / `WEEKLY` 且 `schedule_active=true`
- `SCHEDULED` 且 `next_run_at > now()`
- `RUNNING` / `PENDING` / `SCHEDULED`，或 `control_state in (RUNNING, ABORTING)`
- 仍存在未完成执行记录的任务

---

## 2. 已知限制

当前采集链路仍存在截断，不能宣称“全量无静默截断”：

| 位置 | 现状 |
| --- | --- |
| `services/adapter/target_api.py` | SSE 仅保留 `frames[-50:]` |
| `services/engine/executor.py` | `error_message` 截断到 4000 字符；逐轮 `final_answer` 在 PG 截断到 1000 字符 |
| `services/adapter/target_api.py` | 异常响应文本截断到 300 字符 |
| `services/engine/executor.py` | 事实字段 `fact_id/label/reason/evidence_ref` 按列长度截断 |

因此：

- 14 天内完整 Trace 以 `.json.zst` 文件为准；PG 只保留轻量摘要。
- 14 天后完整 Trace 文件删除，`final_answer` 只剩 PG 中最多 1000 字符的轻量值。
- 后端已返回 `trace_expired`，前端应优先使用该字段判断原始链路是否过期。

---

## 3. 清理服务

### 3.1 模块划分

```text
backend/billing_qa/services/maintenance/
├── retention.py       # 保留窗口解析与安全校验
├── cleanup.py         # 清理编排、批量删除、dry-run、统计
└── dispatcher.py      # 后台定时调度（Redis 锁防重）
```

### 3.2 清理类别

| 类别 | 动作 |
| --- | --- |
| `trace_compaction` | 清空 14 天前 `turn_trace` 重字段并删除过期 Trace 文件 |
| `execution_delete` | 删除 30 天前执行记录及子表 |
| `task_delete` | 删除历史批量任务 |
| `env_archive` | 归档 DEV 阶段闲置 `PERSONAL` 环境 |

### 3.3 批量与锁

- 每批 `CLEANUP_BATCH_SIZE`，批间 `CLEANUP_SLEEP_MS`。
- 每轮最多 `CLEANUP_MAX_BATCHES_PER_CYCLE` 批，可中断、可重入。
- 项目内锁：`lock:maintenance:cleanup:p_{project_id}`。
- 全平台清理由 `cron` 执行，平台级手动触发入口为 `POST /ops/maintenance/cleanup/run`（严格校验平台级权限 `ops:cleanup`，仅 `SYSTEM_ADMIN` 可调用）。
- 只按 `finished_at` 判断，排除 `QUEUED` / `RUNNING` / `PENDING`。

---

## 4. API 与权限

| 方法 | 路径 | 说明 | 权限与作用域 |
| --- | --- | --- | --- |
| GET | `/maintenance/retention` | 当前项目保留策略 | 项目级 `maintenance:read` |
| POST | `/maintenance/cleanup/preview` | 预览当前项目待清理数量 | 项目级 `maintenance:read` |
| POST | `/maintenance/cleanup/run` | 执行当前项目清理（支持 dry-run） | 项目级 `maintenance:write` |
| GET | `/maintenance/runs` | 当前项目最近清理运行记录 | 项目级 `maintenance:read` |
| POST | `/ops/maintenance/cleanup/run` | 全平台跨项目清理（含已停用项目） | **平台级 `ops:cleanup`**（`require_platform_permission`，不可通过 `X-Project-Id` 项目权限绕过） |

- `maintenance:read` 已包含在项目只读权限中，项目观察者与域观察者均可查看当前项目。
- `maintenance:write` 默认授予项目维护者/负责人、域负责人与系统管理员，且强制锁定 `project_id = current_project.id`。
- `ops:cleanup` 为纯平台级运维权限（仅 `SYSTEM_ADMIN`），详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 5.2 节。
- 手动清理写 `sys_audit_log`：项目内清理记 `maintenance.cleanup`（附 `project_id` / `domain_id`），全平台清理记 `ops.cleanup`。

### 4.1 Preview 返回

```json
{
  "trace_retention_days": 14,
  "execution_retention_days": 30,
  "task_retention_days": 30,
  "trace_rows": 0,
  "execution_rows": 0,
  "task_rows": 0,
  "generated_at": "..."
}
```

不返回最早/最晚时间、预计释放空间或跳过数量。

---

## 5. 数据模型

`maintenance_run`：

| 字段 | 说明 |
| --- | --- |
| `job_name` | 默认 `data_cleanup` |
| `trigger_type` | `MANUAL` / `SCHEDULE` / `CLI` |
| `operator` | 操作人 |
| `dry_run` | 是否只统计 |
| `status` | `RUNNING` / `SUCCESS` / `FAILED` |
| `categories` | 本次处理的类别 |
| `stats` | 各类别处理行数 |
| `started_at` / `finished_at` / `error_message` | 运行时间与错误 |

清理索引：

- `execution_record` 已有 `ix_execution_finished`。
- `turn_trace` 已有 `ix_turn_trace_exec_turn(execution_id, turn_index)`。

---

## 6. 页面兜底

- 原始报文为空且 `trace_expired=true`：调用链区域显示“原始调用链已超过保留期清理”，对话区继续展示轻量轮次。
- 执行记录为空但用例有历史：提示“执行明细已按 30 天保留策略清理”，不要显示“从未执行”。
- 任务详情：
  - 14–30 天：任务保留，执行明细为空时回退 `batch_task.summary`；
  - 30 天后：`GET /tasks/{id}` 返回 404，前端提示任务已清理。
- 统计入口“全部历史”实际受 30 天保留窗口限制，页面应注明口径。

---

## 7. 配置

```ini
TRACE_RETENTION_DAYS=14
EXECUTION_RETENTION_DAYS=30
TASK_RETENTION_DAYS=30
DEV_ENV_ARCHIVE_DAYS=14

CLEANUP_ENABLED=true
CLEANUP_DRY_RUN=true
CLEANUP_RUN_AT=03:00
CLEANUP_BATCH_SIZE=500
CLEANUP_MAX_BATCHES_PER_CYCLE=200
CLEANUP_SLEEP_MS=50
CLEANUP_LOCK_TTL_SECONDS=3600
```

校验：

- `TRACE_RETENTION_DAYS >= 1`
- `EXECUTION_RETENTION_DAYS >= TRACE_RETENTION_DAYS`
- `TASK_RETENTION_DAYS >= EXECUTION_RETENTION_DAYS`
- 修改后下一次调度生效。

---

## 8. 运行与验证

```bash
cd backend

# 查看待清理数量
python scripts/cleanup_data.py --preview

# 干跑（只写运行记录，不删数据）
python scripts/cleanup_data.py --dry-run

# 真实执行
python scripts/cleanup_data.py --execute

# 只处理指定类别
python scripts/cleanup_data.py --execute --category trace
python scripts/cleanup_data.py --execute --category execution --category task
```

代码位置：

- `backend/billing_qa/core/config.py`
- `backend/billing_qa/models/maintenance.py`
- `backend/billing_qa/services/maintenance/`
- `backend/billing_qa/api/v1/maintenance.py`
- `backend/scripts/cleanup_data.py`
- `backend/tests/test_maintenance_retention.py`
- `backend/tests/test_maintenance_cleanup_integration.py`

---

## 9. 安全与回滚

- 默认 `CLEANUP_DRY_RUN=true`；确认统计后再改为 `false`。
- 永不删除运行中/等待中任务、启用中的周期计划、未来定时任务。
- 永不删除 `gold_query.is_active=true` 与已冻结/已发布用例版本。
- 清理失败写 `maintenance_run.status=FAILED` 并保留错误摘要，下一轮重试。
- 关闭 `CLEANUP_ENABLED` 可停止后续清理；调大保留窗口只能阻止后续删除，已删除数据不可恢复。
- 开启真实删除前至少完成一次全库备份并验证恢复。
