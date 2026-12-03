> **文档状态**：历史阶段报告，仅用于追溯当时交付。当前实现、版本与部署状态以 [`CURRENT_PROJECT_STATUS.md`](CURRENT_PROJECT_STATUS.md) 为准。
# Phase 2 交付报告：Trace 冷热剥离、Zstd 落盘与面向 Agent 的流式裁剪导出

> 日期：2026-12-02
> 规范：`docs/MULTI_TENANT_AGENT_PROMPT.md` v2.0（Phase 2 Task 2.1–2.4）
> 状态：Phase 2 已完成，Checkpoint 2 机器验收全部通过，**未执行 Git Commit**，等待人工检查。

---

## 1. 完成任务核对

| Task | 状态 | 说明 |
|---|---|---|
| 2.1 容器卷权限与 `TraceFileStore` | ✅ | `zstandard` 依赖；Dockerfile 创建 `/data/traces` 并 chown 10001；compose 命名卷 `trace_data`；单执行 `.json.zst`、原子写入、路径穿越防护、`asyncio.to_thread` 压缩/解压 |
| 2.2 `TurnTrace` / `ExecutionRecord` 冷热分离 | ✅ | 新增 `trace_blob_ref`、`payload_size_bytes`；`case_snapshot` 改可空；10 个重字段落盘；`final_answer` PG 仅保留前 1000 字；统一 `hydrate_*` 透明回读 |
| 2.3 按项目 TTL 清理引擎 | ✅ | bypass 查询活跃项目 → 逐项目 scoped session 清理；每项目独立 `MaintenanceRun`；优先 unlink 过期 `.json.zst` 与空目录；DEV PERSONAL 环境 14 天自动归档 |
| 2.4 流式压缩 + 裁剪导出 + MCP | ✅ | JSONL `compress=gzip` 增量压缩；`verdict` PG 窄表过滤；`include` 模块裁剪；MCP 新增失败聚合摘要与导出下载信息工具 |

---

## 2. 核心实现

### 2.1 落盘引擎

新增 `backend/billing_qa/services/storage/trace_store.py`：

- 路径契约：
  `{trace_storage_dir}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst`
- 写入：同目录 `.tmp.{uuid}` + `os.replace` 原子替换；
- 读取：解析后的绝对路径必须位于 `trace_storage_dir` 下，且首段必须匹配 `p_{project_id}`；
- 压缩/解压通过 `asyncio.to_thread` 执行，不阻塞事件循环；
- 支持按项目扫描过期文件、删除空目录、dry-run 计数。

配置新增：

```text
TRACE_STORAGE_DIR=/data/traces
TRACE_ZSTD_LEVEL=3
TRACE_INLINE_FALLBACK=true
DEV_ENV_ARCHIVE_DAYS=14
```

### 2.2 冷热分离

迁移：`backend/migrations/versions/c4a7e2f9b1d3_phase2_trace_cold_storage.py`

- `turn_trace.trace_blob_ref`（`String(512)` NULL）
- `turn_trace.payload_size_bytes`（`Integer` NULL）
- `execution_record.trace_blob_ref`（`String(512)` NULL）
- `execution_record.case_snapshot` 改为 nullable（不删旧列，Expand-and-Contract）

写入路径：

- `executor._create_execution()`：先 flush 拿执行 ID，把冻结快照写入 `.json.zst`，PG `case_snapshot=NULL`；
- `executor._save_turn()`：10 个重型字段 + 完整 `final_answer` 写入同一执行文件；PG 只写 `query`、`final_answer[:1000]`、`intent`、`ttft_ms`、`latency_ms`、`simulator_status`、`rule_check`、`trace_blob_ref` 等轻量列；
- `executor._finalize()`：把状态/分数/完成时间等 meta 合并进轨迹文件，并回写 `execution_record.trace_blob_ref`；
- 落盘失败且 `TRACE_INLINE_FALLBACK=true` 时自动回退旧内联列；关闭回退则抛出存储错误。

读取路径：

- `services/storage/hydrate.py`：
  - `hydrate_turns()` 按 `(project_id, ref)` 分组，同一执行只解压一次；
  - `load_case_snapshot()` 依次尝试 PG 内联 → 轨迹文件 → `test_case_revision`；
  - `hydrate_execution_detail()` 供详情页 / 原始报文 / 导出统一调用。
- `build_execution_detail`、`/executions/{id}/raw`、任务结果导出均透明回读，前端零改动。

### 2.3 项目级 TTL 清理

`services/maintenance/cleanup.py`：

- `open_bypass_session()` 查询全部活跃 Project；
- 每个项目使用 `open_scoped_session(project.id)` 与 `RetentionPolicy.for_project(project)`；
- 每个项目独立写一条 `MaintenanceRun(project_id=project.id)`；
- `CATEGORY_TRACE` 先删除项目目录下过期 `.json.zst` 与空目录，再对旧内联行做兜底 `UPDATE ... SET NULL`（新数据无写放大）；
- 新增 `CATEGORY_ENV_ARCHIVE`：DEV 项目中 `visibility='PERSONAL'` 且 `last_used_at/created_at` 超过 14 天的环境自动 `is_archived=True`。

### 2.4 流式裁剪导出

`GET /api/v1/tasks/{task_id}/export` 新增：

- `compress=none|gzip`：`zlib.compressobj(wbits=16+MAX_WBITS)` 边产出边压缩，返回 `application/gzip` 与 `.jsonl.gz`；
- `verdict=FAIL,ERROR,lucky_pass`：先在 PG 窄表过滤目标 `execution_id`，再回捞 `.json.zst`；
- `include=summary,turns,tools,judge,raw`：默认 `summary,turns,tools,judge`，不输出极重原始 SSE 帧；`raw` 才输出 `request_payload/response_raw/raw_db_data/case_snapshot` 等。

新增轻量接口：

- `GET /api/v1/tasks/{task_id}/failure-summary`：状态 / 错误类型 / 根因计数 + Top 失败用例，不加载 Trace 原文。

MCP 新增：

- `get_task_failure_summary`：批次失败聚合摘要；
- `get_task_export_info`：带 `verdict/include/compress` 的 60 秒下载链接；
- `export_results` 同步支持 `compress/verdict/include`。

---

## 3. Checkpoint 2 验收结果

### 3.1 初始化 / 迁移

```bash
cd backend && python -m billing_qa.db.init_db
```

结果：

```text
数据表已就绪，共 30 张
运行时低权限账号已就绪: billingqa_app
权限目录、内置角色与引导管理员已同步
默认业务域、项目与项目成员已同步
```

### 3.2 Phase 2 专项测试

```bash
cd backend && python -m pytest -q tests/test_trace_storage.py tests/test_task_result_export.py tests/test_maintenance_cleanup_integration.py
```

结果：**39 passed, 1 warning in 2.36s**

### 3.3 全量测试

```bash
cd backend && python -m pytest -q
```

结果：**665 passed, 8 warnings in 141.63s**

### 3.4 Ruff

```bash
cd backend && python -m ruff check .
```

结果：**All checks passed!**

---

## 4. 实际落盘证据

使用本机 PostgreSQL 17.6 + 真实 Mock 被测服务执行 `DEMO-SINGLE-001` 后直读：

```text
status= PASS
pg_case_snapshot_is_none= True
execution_trace_ref= p_1/2026-12/t_adhoc/exec_825.json.zst
turn_count= 1
turn_pg_heavy_is_none= True
turn_trace_ref= p_1/2026-12/t_adhoc/exec_825.json.zst
turn_payload_size_bytes= 2010
hydrated_case_code= DEMO-SINGLE-001
hydrated_request_url= http://127.0.0.1:8002/api/v1/agent/chat
hydrated_sql= SELECT phone_no, period, SUM(amount) ...
blob_magic= 28b52ffd   # Zstd 帧魔数
```

轨迹文件结构：

```text
top_keys = case_snapshot, case_version, created_at, execution_id, finished_at,
           meta, pass_flag, project_id, schema, schema_version, source,
           status, task_id, total_score, turns, updated_at
turn_keys = api_params, evidence, final_answer, generated_sql,
            hidden_context_released, raw_db_data, rendered_prompt,
            request_payload, response_raw, simulator_thought, tool_calls
```

同时 `test_engine_e2e` 新增断言：新执行 `case_snapshot IS NULL`、`turn_trace.request_payload IS NULL`、`trace_blob_ref/payload_size_bytes` 非空，hydrate 后完整字段可还原。

---

## 5. 新增 / 修改文件

### 新增

- `backend/billing_qa/services/storage/__init__.py`
- `backend/billing_qa/services/storage/trace_store.py`
- `backend/billing_qa/services/storage/hydrate.py`
- `backend/migrations/versions/c4a7e2f9b1d3_phase2_trace_cold_storage.py`
- `backend/tests/test_trace_storage.py`

### 主要修改

- `backend/Dockerfile`、`docker-compose.yml`、`deploy/.env.docker.example`、`backend/.env.example`
- `backend/pyproject.toml`（新增 `zstandard`）
- `backend/billing_qa/core/config.py`
- `backend/billing_qa/models/execution.py`
- `backend/billing_qa/services/engine/executor.py`
- `backend/billing_qa/services/io/execution_jsonl.py`
- `backend/billing_qa/services/maintenance/{cleanup,retention}.py`
- `backend/billing_qa/api/v1/{serializers,executions,tasks}.py`
- `backend/billing_qa/mcp/tools/{executions,__init__}.py`
- `backend/billing_qa/schemas/task.py`
- 测试适配：`tests/{conftest,test_agent_flow,test_api,test_engine_e2e,test_maintenance_cleanup_integration,test_mcp_http,test_mcp_tools_logic,test_request_variables_session,test_task_result_export}.py`

---

## 6. 注意事项

1. 本机验证使用 PostgreSQL 17.6（`billing_qa_mt`），SQL 与 16 兼容。
2. 本地 `.env` 未提交；生产通过 `trace_data:/data/traces` 命名卷持久化，容器根文件系统仍 `read_only: true`。
3. `TRACE_INLINE_FALLBACK=true` 为容错开关；若希望生产磁盘异常直接失败，可置为 `false`。
4. 旧执行数据保持旧读路径可用；新执行不再在 PG 重复存整份 `case_snapshot`，需要时从 `.json.zst` 或 `test_case_revision` 回查。
5. Checkpoint 2 已全部通过，暂停等待人工检查与 Git Commit。
