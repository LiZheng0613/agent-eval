> **文档状态**：历史阶段报告，仅用于追溯当时交付。当前实现、版本与部署状态以 [`CURRENT_PROJECT_STATUS.md`](CURRENT_PROJECT_STATUS.md) 为准。
# Phase 0 代码仓核对表

> 项目：`billing-qa-bench`（问账智能客服批量测试平台）
> 阶段：Phase 0 — 代码仓现状强制勘察
> 日期：2026-12-02
> 依据：`MULTI_TENANT_AGENT_PROMPT.md`（多租户 PG RLS / Trace 冷热剥离 / 软排空热发布 / 用例晋级 总规范）
> 交付说明：本文件为 Phase 0 唯一交付物。**除新增本文件外，未修改、删除、覆盖任何代码、迁移、配置或脚本。**
> Checkpoint：输出本表后暂停，等待确认后再进入 Phase 1。

---

## 0. 核对范围与结论摘要

### 0.1 核对方式

- 部署与入口、数据库与核心、全部 ORM 模型、路由/服务入口、MCP、测试基座、前端结构逐文件读取。
- `scheduler.py`（2743 行）、`executor.py`（1059 行）、`tasks.py`（2354 行）等超长文件采用「读取关键段落 + 全量符号检索」核对，未做逐行通读。
- 已核对文件清单见附录 A。

### 0.2 一句话结论

1. 仓库当前是 **单库、单后端服务、进程内调度器** 的单租户系统；全库 **26 张表全部使用 `Integer` 自增主键**，不存在 `UUID` / `String` 主键。
2. 与规范假设存在 3 个必须提前对齐的硬差异：
   - 前端是 **Vue 3**（规范写的是 React）；
   - 测试直接跑 **真实 PostgreSQL**（没有 SQLite 兼容层）；
   - 执行终态是 **`PASS/FAIL/ERROR`**（规范写的 `PASSED`），且**没有 `QUEUED`** 状态。
3. `agent_domain` / `project` / `project_member` / `sys_api_token` / `case_promotion` / `backend/billing_qa/db/rls.py` / `worker_main.py` / `cron_main.py` **均不存在**，需全新建。

### 0.3 关键数量

| 指标 | 数量 |
|---|---|
| ORM 表 | 26（含 2 张关联表） |
| Alembic 迁移脚本 | 21 |
| `api/v1` 路由模块 | 18 个业务 router（另有 `router.py`、`serializers.py`） |
| 内置权限码 | 46 |
| 内置角色 | 5（全部为平台级） |
| 前端页面组件 | 13 个 View + 1 个 Layout（`AppShell.vue`） |

---

## 1. 全表清单表（26 张，按归属层级）

> 说明：
> - 除两张关联表外，所有表主键均为 `id: Integer, primary_key=True, autoincrement=True`。
> - 约束类型：**UI** = unique index；**UQ** = UniqueConstraint；**PUX** = PostgreSQL 部分唯一索引（`postgresql_where`）。

### 1.1 L1 全局平台层（7 张）

| ORM 类 | `__tablename__` | 主键 | 现有全局唯一约束/索引 | 其他关键索引 |
|---|---|---|---|---|
| `SysUser` | `sys_user` | `id: Integer` | `ix_sys_user_username_lower` (UI, `username_lower`) | `ix_sys_user_status` |
| `SysRole` | `sys_role` | `id: Integer` | `ix_sys_role_code` (UI, `code`) | `ix_sys_role_status` |
| `SysPermission` | `sys_permission` | `id: Integer` | `ix_sys_permission_code` (UI, `code`) | — |
| `sys_user_role`（Table） | `sys_user_role` | **复合 PK** `(user_id, role_id)`，均 `Integer` | 复合主键即唯一 | 两个 FK 均 `ondelete=CASCADE` |
| `sys_role_permission`（Table） | `sys_role_permission` | **复合 PK** `(role_id, permission_id)`，均 `Integer` | 复合主键即唯一 | 两个 FK 均 `ondelete=CASCADE` |
| `SysAuditLog` | `sys_audit_log` | `id: Integer` | 无 | `ix_sys_audit_created_at`、`ix_sys_audit_actor(actor_id, created_at)`、`ix_sys_audit_action(action, created_at)`、`ix_sys_audit_resource(resource, resource_id)` |
| `GraderEval` | `grader_eval` | `id: Integer` | 无 | `ix_grader_eval_version(grader_version, run_at)` |

> `GraderEval`（判分器自检结果）不挂任何项目业务外键，暂列 L1；若 Phase 1 希望按项目统计判分器质量，需再决策是否下沉 L2/L3（见 §6-R6）。

### 1.2 L2 混合共享层（6 张）

| ORM 类 | `__tablename__` | 主键 | 现有全局唯一约束/索引 | 其他关键索引 |
|---|---|---|---|---|
| `ModelConfig` | `model_config` | `id: Integer` | `ix_model_config_code` (UI, `code`) | `ix_model_config_role` |
| `PromptTemplate` | `prompt_template` | `id: Integer` | `ix_prompt_template_code` (UI, `code`) | `ix_prompt_template_type` |
| `PromptTemplateVersion` | `prompt_template_version` | `id: Integer` | `uq_prompt_template_version` (UQ, `template_id, version`) | `ix_prompt_template_version_template_id` |
| `DataSource` | `data_source` | `id: Integer` | `ix_data_source_code` (UI, `code`) | `ix_data_source_kind(kind, is_active)` |
| `Capability` | `capability` | `id: Integer` | `ix_capability_key` (UI, `key`) | `ix_capability_status(status, is_active)` |
| `Caliber` | `caliber` | `id: Integer` | `ix_caliber_key` (UI, `key`) | — |

> 与规范 Task 1.3 的对应关系：`model_config` / `prompt_template` / `capability` / `data_source` / `caliber` 均需拆「公共行 + 项目私有行」双部分唯一索引。
> `prompt_template_version` 属于从属表，需跟随主表作用域（规范未点名，Phase 1 需补齐）。

### 1.3 L3 强隔离业务层（13 张）

| ORM 类 | `__tablename__` | 主键 | 现有全局唯一约束/索引 | 其他关键索引 |
|---|---|---|---|---|
| `Environment` | `environment` | `id: Integer` | `ix_environment_code` (UI, `code`) | 无 |
| `EnvironmentVariable` | `environment_variable` | `id: Integer` | `uq_env_variable_key` (UQ, `environment_id, key`) | `ix_environment_variable_environment_id` |
| `TestCase` | `test_case` | `id: Integer` | `ix_test_case_code` (UI, `code`) | `ix_test_case_type_status`、`ix_test_case_env`、`ix_test_case_grading`、`ix_test_case_active_updated(deleted_at, updated_at, id)`、`ix_test_case_sim_tpl`、`ix_test_case_judge_tpl` |
| `TestCaseRevision` | `test_case_revision` | `id: Integer` | `uq_test_case_revision_version` (UQ, `case_id, version`) | `ix_revision_case_created` |
| `GoldQuery` | `gold_query` | `id: Integer` | 无 | `ix_gold_query_case(case_id, is_active)`、`ix_gold_query_capability` |
| `FactResult` | `fact_result` | `id: Integer` | 无 | `ix_fact_result_execution`、`ix_fact_result_fact(fact_id, passed)`、`ix_fact_result_created` |
| `CaseCandidate` | `case_candidate` | `id: Integer` | 无（`dedupe_hash` 仅普通索引） | `ix_case_candidate_status(status, created_at)`、`ix_case_candidate_dedupe` |
| `BatchTask` | `batch_task` | `id: Integer` | `ux_batch_task_round_prev` (**PUX**, `round_prev_id` WHERE NOT NULL) | `ix_batch_task_status`、`ix_batch_task_role_status(task_role, status)`、`ix_batch_task_created`、`ix_batch_task_updated`、`ix_batch_task_next_run(schedule_type, next_run_at)`、`ix_batch_task_schedule_source`、`ix_batch_task_env` |
| `CaseRetryRequest` | `case_retry_request` | `id: Integer` | `ux_case_retry_active` (**PUX**, `task_id, case_id` WHERE `status IN ('QUEUED','RUNNING')`) | `ix_case_retry_task_status(task_id, status, id)` |
| `ExecutionRecord` | `execution_record` | `id: Integer` | `ix_execution_trace_uid` (UI, `trace_uid`) | `ix_execution_case_started`、`ix_execution_case_id`、`ix_execution_task_status`、`ix_execution_task_case(task_id, case_id, id)`、`ix_execution_started`、`ix_execution_finished` |
| `TurnTrace` | `turn_trace` | `id: Integer` | 无 | `ix_turn_trace_exec_turn(execution_id, turn_index)` |
| `JudgeResult` | `judge_result` | `id: Integer` | 无 | `ix_judge_result_execution` |
| `MaintenanceRun` | `maintenance_run` | `id: Integer` | 无 | `ix_maintenance_run_started`、`ix_maintenance_run_status(status, started_at)` |

### 1.4 关键补充事实（影响后续迁移设计）

1. **`batch_task.code` 不是唯一约束**，只有普通索引；规范 Task 1.3「原 `code` 全局唯一改复合唯一」对 `batch_task` 无对象可改，需新增 `(project_id, code)`。
2. **`test_case.dedupe_hash` 没有索引**；`case_candidate.dedupe_hash` 只有普通索引。Phase 4 Gate 4 的精确查重需补索引。
3. **`environment.code` 是全局唯一**，改为 `(project_id, code)` 时必须先删旧唯一索引，属于 Expand-and-Contract 的例外场景，需「先建新索引、再删旧索引」。
4. **`execution_record.trace_uid` 是全局唯一 UUID**；若统一改成 `(project_id, trace_uid)` 会改变跨项目 Trace 全局可寻址性，需明确决策。
5. **`turn_trace` 的 10 个重型列**（`request_payload`、`response_raw`、`raw_db_data`、`tool_calls`、`evidence`、`rendered_prompt`、`simulator_thought`、`hidden_context_released`、`generated_sql`、`api_params`）当前全部在库内，清理逻辑是 `UPDATE ... SET NULL`，与 Phase 2 的「磁盘 Zstd + 窄表」方案一致，可平滑替换。
6. **通知没有独立表**：`/notifications` 由 `services/notifications.list_notifications()` 从 `SysAuditLog` 派生，规范中「通知表若存在」实际不存在，`project_id` 无需加通知表。
7. **`execution_record.case_snapshot` 为 NOT NULL 全量 JSON**，执行时整份复制用例快照；Phase 2 瘦身需保留旧列（Expand-and-Contract），读取时再回退。
8. **`batch_task` 已有任务级运行租约**：`run_token` / `run_lease_until`（迁移 `a7d2e9c4b1f6_add_run_lease.py`），Phase 3 不应重复造任务锁。

---

## 2. 主键类型对齐结论

| 项目 | 核对结论 |
|---|---|
| 存量 PK 类型 | **全部 `mapped_column(Integer, primary_key=True, autoincrement=True)`**，对应 PostgreSQL `INTEGER` |
| 关联表 PK | `sys_user_role(user_id, role_id)`、`sys_role_permission(role_id, permission_id)` 均为 **复合 `Integer` 主键** |
| 是否存在 UUID/String 主键 | **不存在**。`trace_uid`（`String(36)`）、`dedupe_hash`（`String(64)`）都是业务唯一键，不是主键 |
| 后续 `agent_domain.id` / `project.id` / `project_id` | **统一使用 `Integer`**（`PK_TYPE = Integer`）；`project_id` 为 `Integer FK`，与存量表可直接比较、无隐式转换 |
| PG RLS 类型转换写法 | **`::integer`**。推荐表达式：`project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer` |
| Fail-Closed 语义确认 | 未设置变量时 `current_setting(..., true)` 返回 `NULL` → `NULLIF(NULL, '')` 为 `NULL` → `NULL::integer` 为 `NULL` → 与 `project_id` 比较得 `NULL`（非 true）→ **查询 0 行，符合默认拒绝** |
| `set_config` 传参 | 必须传字符串：`{"pid": str(project_id)}`；**禁止会话级 `SET`，必须 `set_config(..., true)`（事务级）** |
| 新字段时间类型注意 | 存量 `now()` 返回 **naive local datetime**，存量时间列均为 `DateTime`（无时区）。规范要求的 `DateTime(timezone=True)` 新列若与存量 naive 值比较/写入，asyncpg 会报 aware/naive 混用错误；Phase 1 需统一策略（建议新列用 `DateTime(timezone=True)` 且显式 `datetime.now(UTC)`，并避免与存量 naive 列直接运算） |

### 2.1 双部分唯一索引命名约定（Phase 1 落地用）

以 `model_config.code` 为例：

```python
Index("uq_model_config_code_global", "code", unique=True,
      postgresql_where=text("project_id IS NULL"))
Index("uq_model_config_code_project", "project_id", "code", unique=True,
      postgresql_where=text("project_id IS NOT NULL"))
```

存量索引名分别是 `ix_model_config_code` 等，迁移中需 `DROP INDEX` 后再建新索引，并保证 `downgrade()` 可逆。

---

## 3. 测试数据库现状

| 核对项 | 现状 |
|---|---|
| 数据库方言 | **PostgreSQL（真实库）**，通过 `billing_qa.db.session.engine` → `settings.async_database_url` → `postgresql+asyncpg` |
| 是否存在 SQLite | **不存在**。全仓检索 `sqlite` / `aiosqlite` 无任何命中；`pyproject.toml` 无 SQLite 依赖 |
| `conftest.py` 内容 | 仅做 3 件事：① `os.environ.setdefault("SCHEDULE_POLL_INTERVAL_SECONDS","3600")`、`SCHEDULE_DISPATCHER_ENABLED=false`；② `sys.path.insert` 到 `backend/`；③ 两个 autouse fixture（模型缓存清理、scheduler 全局状态清理）。**没有任何建库/建表/清库/事务回滚 fixture** |
| 测试库来源 | 直接复用应用配置：`Settings` 读取 `backend/.env`（当前**不存在**）→ 回落到默认 `postgres/postgres@127.0.0.1:5432/batch_test` |
| 建库方式 | 需先手工 `python -m billing_qa.db.init_db`（内部 `alembic upgrade head`，唯一建表链路），测试本身不建表 |
| 启动方式 | 在 `backend/` 下 `python -m pytest -q`；`asyncio_mode=auto`，fixture/test loop 均为 session 级 |
| 依赖可用性策略 | API 集成测试 fixture 先 `SELECT 1` 探测 PG、再探测 `http://127.0.0.1:8002/health`，不可用则 `pytest.skip`；单元测试可离线跑 |
| 隔离性 | **无测试库隔离、无事务回滚、无 truncate**；测试直接写共享库（README 明确提示会产生 `PYTEST-*` / `BATCH20*` 残留数据） |
| `postgres_rls` marker | **未注册、无任何用例**；`pytest -q -m postgres_rls` 目前只会选到 0 条并告警 |

### 3.1 对规范红线 #10 的修正

仓库**没有 SQLite 单测默认路径**，因此「PG 专属 SQL 加 `dialect.name == "postgresql"` 保护」不再是为了 SQLite 兼容，而应保留为「防御 mock/其他方言引擎」的双保险。

真正的风险是：**RLS 接入后，现有 500+ 测试会因默认既无 `project_id` 又无 bypass 而全部查空/写失败**。Phase 1 必须同步给出测试基座改造方案，建议：

1. 独立测试库或独立 schema；
2. 全局 bypass fixture（或测试专用的 `open_bypass_session`）；
3. 仅 `@pytest.mark.postgres_rls` 用例走真实低权限账号；
4. 在 `pyproject.toml` 注册 marker，避免告警。

---

## 4. 容器用户 UID/GID 核对

| 项目 | 结论（来自 `backend/Dockerfile`） |
|---|---|
| 运行用户 | `billingqa`，**UID = 10001** |
| 运行用户组 | `billingqa`，**GID = 10001** |
| 创建方式 | `groupadd --gid 10001 billingqa` + `useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --create-home billingqa` |
| 生效点 | `chown -R billingqa:billingqa /app /opt/venv` 后 `USER billingqa` |
| 工作目录 | `/app`；虚拟环境 `/opt/venv` |
| `/data` 现状 | **不存在**，Dockerfile 未创建 `/data/traces` |
| 生产只读 | `docker-compose.prod.yml` 对 `backend` / `frontend` 均设 `read_only: true`，`backend` 仅挂 `tmpfs /tmp:size=512m` |
| Phase 2 落地要求 | Dockerfile 需 `mkdir -p /data/traces && chown 10001:10001 /data/traces`；compose 需为 `api` / `worker` / `cron` 挂载命名卷 `trace_data:/data/traces`，否则只读根文件系统下无法写盘 |

---

## 5. 前端结构核对

| 维度 | 现状 |
|---|---|
| 框架 | **Vue 3.5.12**（`vue` ^3.5.12）——**规范写的 React 与仓库不符** |
| 语言/构建 | TypeScript ^5.6.3、Vite ^5.4.10、`@vitejs/plugin-vue` ^5.1.4、`vue-tsc` ^2.1.10 |
| 路由库 | **vue-router ^4.4.5**，`createWebHistory`；路由集中定义在 `frontend/src/router.ts`，全部为扁平路径（`/tasks`、`/cases/:id`、`/ops`、`/access/*`），**无 `/p/:projectCode`、无 `/admin`** |
| 状态库 | **Pinia ^2.2.4**，stores：`auth.ts`、`breadcrumb.ts`、`debug.ts`、`toast.ts`；**无 project/workspace store** |
| 请求库 | **原生 `fetch` 封装**（`frontend/src/api/client.ts`），无 Axios、无 TanStack Query；统一 `Authorization: Bearer`、`ApiError`、`downloadFile`、`buildWebSocketUrl` |
| WebSocket Client | `src/composables/useTaskEventStream.ts`（全局单连接 + 指数退避重连）；URL 由 `buildWebSocketUrl(path, params)` 生成，**只附加 `token`，无 `project_id`** |
| Layout | `src/components/AppShell.vue`（顶栏 + 通知 + 改密 + 侧边导航） |
| UI/图表 | Tailwind CSS ^3.4.14、ECharts ^5.5.1 |
| E2E | Playwright ^1.65.1（`playwright.config.ts`） |
| 脚本命令 | `dev`=`vite`；`build`=**`vue-tsc --noEmit && vite build`**；`preview`；`typecheck`=`vue-tsc --noEmit`；`test:e2e`=`playwright test`；`test:e2e:ui` |
| 令牌存储 | `localStorage['billing_qa_token']` |
| 页面清单 | `DashboardView`、`TasksView`、`TaskDetailView`、`CasesView`、`CaseDetailView`、`CaseDebugWorkbench`、`PromptsView`、`TraceView`、`SettingsView`（环境与模型）、`OpsView`（运营后台）、`access/*`、`LoginView`、`ForbiddenView` |

### 5.1 结论

Phase 1 Task 1.7 的「路由改 `/p/:projectCode`、顶栏 Project Switcher、请求拦截器注入 `X-Project-Id`、环境 visibility 分组、项目设置页、平台管理页」在实现层面必须**按 Vue 3 + vue-router + Pinia 重写方案**，不能照抄 React 描述；`build` 命令以 `vue-tsc` 为准。

---

## 6. 与规范假设不一致 / Phase 1 前必须决策的风险项

| 编号 | 风险/差异 | 证据 | 影响 |
|---|---|---|---|
| **R1** | **前端是 Vue 3，不是 React** | `frontend/package.json` | Task 1.7 / Task 4.4 全部前端描述需改写为 Vue 组件与 Pinia store |
| **R2** | **测试直接跑真实 PG，无 SQLite** | 无 `aiosqlite`，`conftest.py` 无 DB fixture，全部用 `SessionLocal` | 红线 #10 的「SQLite 兼容」前提不成立；真正要解决的是「RLS 接入后存量测试全红」 |
| **R3** | **执行终态是 `PASS/FAIL/ERROR`，不是 `PASSED`** | `models/enums.py::ExecutionStatus`；`services/io/multi_round_report.py` 用 `"PASS"` | Phase 4 Gate 3 的 `status = 'PASSED'` 会永远查不到证据，必须改为 `PASS` |
| **R4** | **没有 `QUEUED` 状态** | `ExecutionStatus` 仅 `PENDING/RUNNING/PASS/FAIL/ERROR/MAX_TURNS_EXCEEDED/REPETITION_ABORT/ABORTED`；`ExecutionRecord.status` 默认 `"ERROR"` | Phase 3 用例级抢占必须新增 `QUEUED` 值，不能复用 `PENDING` 语义 |
| **R5** | **`batch_task.status` 无 `CANCELLED`** | `TaskStatus` 为 `PENDING/RUNNING/COMPLETED/ABORTED/FAILED/SCHEDULED` | Task 3.2 的「置为 `CANCELLED`」需映射为既有 `ABORTED` 或新增枚举，避免前端状态机断裂 |
| **R6** | **`GraderEval` 作用域未定义** | 无任何项目/用例外键 | Phase 1 需明确它是 L1 全局还是随项目隔离 |
| **R7** | **通知无独立表** | `services/notifications.py` 从 `SysAuditLog` 派生；`/notifications` 依赖 `audit:read` | Task 1.3「通知表加 `project_id`」无对象；晋级通知需先落地通知存储，或复用审计日志并在读取层做项目过滤 |
| **R8** | **MCP 现为「个人自用」模式** | `mcp/server.py` 头部 TODO：无鉴权；仅可选静态 `MCP_AUTH_TOKEN`；`InternalBackendClient` 用 `MCP_USERNAME/MCP_PASSWORD` 登录成管理员 | Task 1.7 的 PAT 锁定是**安全改造**，不是参数微调；33 个工具需逐一审计是否暴露可跨项目的 id |
| **R9** | **应用库账号是 PostgreSQL 超级用户** | `docker-compose.yml` 用 `POSTGRES_USER=billingqa` 初始化官方 PG 镜像（默认 superuser）；`DATABASE_URL` 同一账号 | 超级用户 / BYPASSRLS **无视 `FORCE RLS`**；Task 1.1 的双角色拆分是 RLS 生效的**前置阻塞项** |
| **R10** | **无 `MIGRATION_DATABASE_URL` / `DB_APP_*`** | `core/config.py` 只有 `database_url`；`migrations/env.py` 只用 `settings.sync_database_url` | Task 1.1 需同时改配置、Alembic 入口、compose 环境变量 |
| **R11** | **生产编排只有 `backend` 单服务** | `docker-compose.prod.yml` 仅覆盖 `db-init/backend/frontend`；无 `worker-qa/worker-dev/cron`、无 `ulimits`、无 trace 卷 | Phase 3 需新增 4 角色编排；Phase 2 需先加卷 |
| **R12** | **`release.sh` 非零停机** | 顺序 `up -d --wait backend` → `frontend`；无 Nginx `upstream_api.inc`、无 drain API | Task 3.4 的发布脚本需整体重写，且依赖 Phase 3 的 worker 注册表/排空 API |
| **R13** | **已有任务级租约，但无用例级抢占** | `batch_task.run_token` / `run_lease_until`（迁移 `a7d2e9c4b1f6`），`scheduler.py` 有 `_owns_run_lease` / `_heartbeat` / `DynamicSemaphore` | Phase 3 不要重复造任务锁；应在其上叠加「用例级 claim + 15s 续租 + 孤儿回收」，避免双重状态机冲突 |
| **R14** | **存量时间列全为 naive `DateTime`** | `db/base.py::now()` 返回 `datetime.now()`；所有时间列 `DateTime` 无时区 | 新增 `DateTime(timezone=True)` 列时必须统一写入 UTC aware 值，否则 asyncpg 报错；RLS/TTL 的 `now()` 比较需统一口径 |
| **R15** | **`script.py.mako` 无强制规范注释** | 模板仅标准头 | Task 1.4 需补「新表必须同一迁移加 `project_id` + 最左前缀索引 + 调 `db/rls.py`」 |
| **R16** | **路由实际为 18 个模块** | `api/v1/` 共 20 个 `.py`：18 个业务 router + `router.py` + `serializers.py`；无 `workspaces.py` / `ops.py` / `case_flow.py` | Task 1.6「逐一检查全部 20 个路由文件」应按 18 个业务模块落地，并新增 3 个新模块 |

---

## 7. Phase 1 可直接沿用的对齐结论

1. `PK_TYPE = Integer`；RLS 策略统一 `::integer`；`set_config(..., true)` 传 `str(pid)`。
2. 需要改造的 L2 表：`model_config`、`prompt_template`（含 `prompt_template_version` 作用域传递）、`data_source`、`capability`、`caliber`。
3. 需要改造的 L3 表：`test_case`、`test_case_revision`、`gold_query`、`fact_result`、`case_candidate`、`environment`、`environment_variable`、`batch_task`、`case_retry_request`、`execution_record`、`turn_trace`、`judge_result`、`maintenance_run`。
4. 需要新增 `project_id`（可空）的 L1 表：`sys_audit_log`；`sys_role.scope` 新增。
5. 复合唯一索引替换清单（原全局唯一 → `(project_id, col)` 或双部分唯一）：
   - L2：`model_config.code`、`prompt_template.code`、`data_source.code`、`capability.key`、`caliber.key`
   - L3：`environment.code`、`test_case.code`、`execution_record.trace_uid`（需决策）
   - `batch_task.code` 当前**无唯一约束**，需新增 `(project_id, code)`。
6. 测试侧必须在 Phase 1 一并解决：新测试库/测试 schema、`pytest` marker `postgres_rls` 注册、存量用例的 bypass 会话注入，否则 Checkpoint 1 的「全量 pytest 绿」不可达。

---

## 附录 A：已核对文件清单

### A.1 部署与入口

- `docker-compose.yml`
- `docker-compose.prod.yml`
- `backend/Dockerfile`
- `backend/docker-entrypoint.sh`
- `deploy/scripts/release.sh`
- `deploy/nginx/tls-gateway.conf.example`
- `deploy/.env.docker.example`
- `backend/pyproject.toml`
- `backend/.env.example`
- `backend/alembic.ini`

### A.2 数据库与核心

- `backend/billing_qa/core/config.py`
- `backend/billing_qa/core/context.py`
- `backend/billing_qa/core/authz.py`
- `backend/billing_qa/core/permissions.py`
- `backend/billing_qa/core/security.py`
- `backend/billing_qa/core/control_store.py`
- `backend/billing_qa/core/event_bus.py`
- `backend/billing_qa/db/base.py`
- `backend/billing_qa/db/session.py`
- `backend/billing_qa/db/init_db.py`
- `backend/billing_qa/db/seed.py`
- `backend/billing_qa/db/seed_demo.py`
- `backend/migrations/env.py`
- `backend/migrations/script.py.mako`

### A.3 全部模型

- `backend/billing_qa/models/__init__.py`
- `user.py` / `test_case.py` / `execution.py` / `environment.py`
- `task.py` / `task_retry.py` / `candidate.py` / `gold_query.py`
- `capability.py` / `model_config.py` / `prompt_template.py` / `maintenance.py`
- `enums.py`

### A.4 核心路由与服务

- `backend/billing_qa/main.py`
- `backend/billing_qa/api/v1/router.py`
- `backend/billing_qa/api/v1/ws.py`
- `backend/billing_qa/api/v1/tasks.py`（结构与关键段）
- `backend/billing_qa/api/v1/cases.py`（结构与权限依赖）
- `backend/billing_qa/api/v1/executions.py`（结构与权限依赖）
- `backend/billing_qa/api/v1/environments.py`（结构与权限依赖）
- `backend/billing_qa/api/v1/candidates.py`（结构与权限依赖）
- `backend/billing_qa/api/v1/serializers.py`
- `backend/billing_qa/services/engine/scheduler.py`（关键段）
- `backend/billing_qa/services/engine/executor.py`（关键段）
- `backend/billing_qa/services/io/execution_jsonl.py`
- `backend/billing_qa/services/maintenance/cleanup.py`
- `backend/billing_qa/services/maintenance/retention.py`
- `backend/billing_qa/services/notifications.py`

### A.5 MCP

- `backend/billing_qa/mcp/server.py`
- `backend/billing_qa/mcp/client.py`
- `backend/billing_qa/mcp/tools/executions.py`（结构）
- `backend/billing_qa/mcp/tools/cases.py`（结构）

### A.6 测试与前端

- `backend/tests/conftest.py`
- `backend/tests/test_api.py`（fixture 与依赖探测）
- `backend/tests/test_migrations.py`
- `frontend/package.json`
- `frontend/vite.config.ts`
- `frontend/src/router.ts`
- `frontend/src/api/client.ts`
- `frontend/src/components/AppShell.vue`
- `frontend/src/composables/useTaskEventStream.ts`

---

## 附录 B：Phase 0 验收检查

| 检查项 | 结果 |
|---|---|
| 是否完整阅读规范文档 | 是（723 行） |
| 是否列出每个 ORM 类、真实表名、PK 名与类型 | 是（§1，26 张表） |
| 是否列出全局唯一约束/索引名称 | 是（§1，含 UI/UQ/PUX 类型标注） |
| 是否给出归属层级（L1/L2/L3） | 是（§1.1–§1.3） |
| 是否明确 PK 类型对齐与 RLS 转换写法 | 是（§2，`Integer` + `::integer`） |
| 是否说明测试数据库方言与启动方式 | 是（§3，真实 PostgreSQL） |
| 是否核对容器 UID/GID | 是（§4，10001:10001） |
| 是否核对前端框架/路由/状态/请求/脚本 | 是（§5，Vue 3 + vue-router + Pinia + fetch） |
| 是否修改代码/配置/迁移 | **否**（仅新增本文件） |

---

**Checkpoint 0**：本核对表已输出。请确认 §6 的 R1–R16 决策项；确认后回复「继续 Phase 1」，再进入两级空间建模与 PG RLS 改造。
