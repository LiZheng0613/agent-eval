# Billing QA Bench — OpenCode 工程实施总规范 v2.0（Phase 0 对齐 · 分步推进版）

> **致 OpenCode 执行指令**：
> 1. 本文档已完整吸收 `PHASE0_CODEBASE_AUDIT.md` 的实测结果与 R1–R16 架构拍板，是 **Phase 1 → Phase 4 的唯一权威规范**。
> 2. **Phase 0 已完成并验收通过**，无需重复勘察；所有表名、主键类型、枚举值、前端技术栈与容器 UID 均已锁定。
> 3. **严格分步推进**：每次会话**仅执行用户指定的单个 Phase**。完成本阶段所有任务、跑通全部机器验收命令并输出交付报告后，**立即暂停等待用户确认与 Git Commit**，严禁自行跨阶段修改代码。

---

## 0. 全局锁定基线、R1–R16 拍板表与工程红线

### 0.1 已锁定代码仓真实基线（源自 Phase 0）

* **后端**：Python 3.11+ / FastAPI / SQLAlchemy 2.0（`AsyncSession` + `asyncpg`） / Alembic（21 既有迁移） / PostgreSQL 16 / Redis 7 / FastMCP 1.x。
* **前端**：**Vue 3.5.12** + TypeScript 5.6 + Vite 5.4 + **vue-router 4.4** + **Pinia 2.2** + **原生 `fetch` 封装**（`frontend/src/api/client.ts`）+ Tailwind CSS + ECharts。类型检查与构建命令：`cd frontend && npm run build`（即 `vue-tsc --noEmit && vite build`）。
* **数据库与主键**：全库 26 张存量表，除 2 张关联表外全部使用 `Integer` 自增主键（`PK_TYPE = Integer`）；PG RLS 类型转换统一为 **`::integer`**。
* **时间类型统一（R14）**：存量表全部使用 naive `DateTime` + `billing_qa.db.base.now()`（容器 `TZ=Asia/Shanghai`）。**所有新增表与新增时间列统一沿用 naive `DateTime` + `now()`**，严禁混用 `DateTime(timezone=True)`，杜绝 `asyncpg` 的 aware/naive 运算报错。
* **容器运行用户**：`backend/Dockerfile` 非 root 用户为 `billingqa`，**UID = `10001`，GID = `10001`**；生产编排开启 `read_only: true`。
* **测试数据库**：无 SQLite，全部集成测试直连真实 PostgreSQL 16。

### 0.2 R1–R16 架构拍板总表（严禁擅自更改）

| 编号 | 事项 | 拍板结论 |
| :--- | :--- | :--- |
| **R1** | 前端框架 | 严格按 **Vue 3 + vue-router 4 + Pinia + `src/api/client.ts` + `AppShell.vue` + `useTaskEventStream.ts`** 实现 |
| **R2** | 实库测试基座 | 放弃无意义的 SQLite 兼容假设（保留 `dialect.name == "postgresql"` 保护即可）；在 `backend/pyproject.toml` 注册 `postgres_rls` marker；改造 `conftest.py` 为非 `postgres_rls` 存量测试绑定默认测试项目上下文，保证存量测试在真实 RLS 下全绿；`test_tenant_isolation.py` 走低权限 `billingqa_app` 无默认上下文验证 |
| **R3** | 执行通过终态 | 统一使用既有 `ExecutionStatus.PASS`（`"PASS"`），**严禁写 `"PASSED"`** |
| **R4** | 执行排队态 | 在 `ExecutionStatus` 新增 **`QUEUED = "QUEUED"`**（不复用 `PENDING`）；终态集合为 `{"PASS", "FAIL", "ERROR", "MAX_TURNS_EXCEEDED", "REPETITION_ABORT", "ABORTED"}` |
| **R5** | 任务终止态 | 统一沿用既有 `TaskStatus.ABORTED`（`"ABORTED"`），**不新造 `"CANCELLED"`** |
| **R6** | `GraderEval` 作用域 | 保持 **L1 全局平台层**，不加 `project_id`、不启 RLS |
| **R7** | 通知方案 | **不新建通知表**；`SysAuditLog` 加可空 `project_id`，晋级事件写入带 `project_id` 的审计记录；改造 `services/notifications.py` 与 `api/v1/notifications.py` 对当前项目成员开放本项目通知读权（不再硬要求全局 `audit:read`） |
| **R8** | MCP 鉴权 | 新增 `sys_api_token`（Project-Scoped PAT）；`mcp/server.py` 解析 `Authorization: Bearer bqb_pat_...` 锁定唯一 `project_id` 透传给 `InternalBackendClient`；审计全部 33 个 MCP 工具防跨项目越权；仅通过 `MCP_ALLOW_DEV_BYPASS=false`（默认关闭）控制本地开发兼容 |
| **R9/R10** | PG 双角色与迁移 | 新增 `MIGRATION_DATABASE_URL`、`DB_APP_USER`（默认 `billingqa_app`）、`DB_APP_PASSWORD`、`ENFORCE_RLS_RUNTIME_CHECK=true`。`migrations/env.py` 与 `db/init_db.py` 使用迁移连接；`db/init_db.py` 幂等创建 `billingqa_app`（`NOSUPERUSER NOBYPASSRLS`）并授权；应用启动强检禁止以 superuser 或 `BYPASSRLS` 角色运行 |
| **R11/R12** | 编排与零停机发布 | 拆出 `db-init`、`api`、`worker-qa`、`worker-dev`、`cron`、`frontend`；挂载 `trace_data:/data/traces` 与 `ulimits.nofile=65535`；重写 `deploy/scripts/release.sh` 支持 Nginx 蓝绿 reload + Worker 并存软排空 |
| **R13** | 租约与用例抢占协同 | 保留 `batch_task.run_token` / `run_lease_until` 负责批次与多轮链路协调；在 `execution_record` 新增用例级抢占列（`claimed_by_worker_id`、`lease_until`、`reclaim_count`、`project_stage`），两层解耦不冲突 |
| **R14** | 时间列类型 | 全部新增时间列统一使用 naive `DateTime` + `billing_qa.db.base.now()` |
| **R15** | 迁移模板规范 | 更新 `backend/migrations/script.py.mako` 头部强制规范注释 |
| **R16** | 路由清单 | 逐一审计全部 **18 个既有业务路由模块**，并新增 `workspaces.py`、`ops.py`、`case_flow.py` |
| **补1** | `trace_uid` 唯一性 | `execution_record.trace_uid` 保持**全局唯一索引**（UUIDv4 无碰撞且保障跨项目证据可寻址） |
| **补2** | `prompt_template_version` | 归属 L2，补可空 `project_id` 并与父 `prompt_template.project_id` 同步维护，RLS 零子查询开销 |

### 0.3 全程工程红线（违反即视为失败）

1. **零新增中间件**：仅使用既有 `FastAPI + PostgreSQL 16 + Redis 7 + Nginx`，严禁引入 MinIO、ClickHouse、DuckDB、RabbitMQ、Celery 等外部组件。
2. **事务级 RLS，严禁会话级 `SET`**：必须使用 `SELECT set_config('app.current_project_id', :pid, true)`，严禁 `SET app.current_project_id = ...`。
3. **默认拒绝（Fail-Closed）**：未设置 `current_project_id` 且未显式开启 `bypass_rls` 时，PG RLS 必须返回 0 行并拒绝任何写入。
4. **Expand-and-Contract 数据库迁移铁律**：禁止在不停服迁移中直接 `DROP COLUMN` 或破坏性改列类型；旧列先保留并设为可空，确保新老 Worker 并存期互不报错。
5. **长耗时用例必达终态**：`worker` 进程收到排空指令后严禁 `cancel()` 正在执行的用例协程，必须等待所有在途用例自然进入终态、写库并落盘 Trace 后以退出码 `0` 退出。
6. **禁止削弱或删除存量测试**：不得为让测试通过而删除、跳过存量测试或放宽生产安全校验。

---

## Phase 1：两级空间建模、PG RLS 强隔离、双角色与 Vue 前端租户化

> **本阶段目标**：建立 `AgentDomain → Project → ProjectMember` 两级模型，落地 PostgreSQL 双角色与全部业务表 `FORCE ROW LEVEL SECURITY`，完成 18 个路由 + WS + Redis + MCP PAT 租户化及 Vue 3 前端路由/Project Switcher 改造，保证 `test_tenant_isolation.py` 与全部存量测试全绿。

### Task 1.1：PG 双角色配置、初始化与启动安全守卫
1. **`backend/billing_qa/core/config.py`**：
   * 新增配置项：
     * `migration_database_url: str = ""`（提供 `sync_migration_database_url` 属性：优先取 `migration_database_url`，为空回退 `sync_database_url`）；
     * `db_app_user: str = "billingqa_app"`；
     * `db_app_password: str = ""`；
     * `enforce_rls_runtime_check: bool = True`（当 `app_env` 为 prod/production 时强制开启）；
     * `mcp_allow_dev_bypass: bool = False`。
2. **`backend/migrations/env.py`**：改为使用 `settings.sync_migration_database_url`。
3. **`backend/billing_qa/db/init_db.py`**：
   * 使用 `sync_migration_database_url` 完成建库与 `alembic upgrade head`。
   * 迁移完成后幂等执行角色初始化 SQL（仅当 `db_app_user` 与迁移账号不同且 `db_app_password` 非空时）：
     ```sql
     DO $$
     BEGIN
       IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :app_user) THEN
         EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS', :app_user, :app_pass);
       ELSE
         EXECUTE format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS', :app_user, :app_pass);
       END IF;
     END $$;
     GRANT CONNECT ON DATABASE <db_name> TO <app_user>;
     GRANT USAGE ON SCHEMA public TO <app_user>;
     GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO <app_user>;
     GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO <app_user>;
     ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO <app_user>;
     ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO <app_user>;
     ```
4. **启动期权限守卫（`backend/billing_qa/db/rls.py`）**：
   * 实现 `async def verify_rls_runtime_role(engine: AsyncEngine) -> None`：查询 `SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user`。当 `settings.enforce_rls_runtime_check` 为 `True` 且 `rolsuper or rolbypassrls` 为真时，抛出 `RuntimeError` 阻止应用启动。
   * 同时更新 `docker-compose.yml` 与 `deploy/.env.docker.example`：增加 `DB_APP_USER`、`DB_APP_PASSWORD`，`db-init` 用 `POSTGRES_USER`（migrator），`backend` 运行时用 `DB_APP_USER` 连接。

### Task 1.2：新增两级空间、成员与 PAT 数据模型
新建 **`backend/billing_qa/models/workspace.py`**（并在 `models/__init__.py` 导出）：
1. **`AgentDomain`**（`__tablename__ = "agent_domain"`）：
   * `id: Integer PK`、`code: String(64) unique`（如 `ask-bill` / `ask-plan` / `ask-cause`）、`name: String(128)`、`description: Text | None`、`is_active: Boolean default True`、`TimestampMixin`。
2. **`Project`**（`__tablename__ = "project"`）：
   * `id: Integer PK`、`domain_id: Integer FK(agent_domain.id, ondelete="RESTRICT")`、`code: String(64) unique`（如 `ask-bill-dev` / `ask-bill-qa`）、`name: String(128)`、`stage: String(16)`（`DEV` | `QA`，建索引）、`description: Text | None`、`max_concurrency: Integer default 5`、`trace_retention_days: Integer default 14`、`execution_retention_days: Integer default 30`、`task_retention_days: Integer default 30`、`is_active: Boolean default True`、`TimestampMixin`。
   * 联合索引：`Index("ix_project_domain_stage", "domain_id", "stage")`。
3. **`ProjectMember`**（`__tablename__ = "project_member"`）：
   * `id: Integer PK`、`project_id: Integer FK(project.id, ondelete="CASCADE")`、`user_id: Integer FK(sys_user.id, ondelete="CASCADE")`、`role_id: Integer FK(sys_role.id, ondelete="RESTRICT")`、`created_at: DateTime default now`。
   * 约束：`UniqueConstraint("project_id", "user_id", name="uq_project_member_project_user")`、`Index("ix_project_member_user", "user_id")`。
4. **`SysApiToken`**（`__tablename__ = "sys_api_token"`）：
   * `id: Integer PK`、`user_id: Integer FK(sys_user.id, ondelete="CASCADE")`、`project_id: Integer FK(project.id, ondelete="CASCADE")`、`name: String(128)`、`token_prefix: String(16)`（如 `bqb_pat_abcd1234`）、`token_hash: String(64) unique`（SHA-256 hex）、`scopes: JSON`（字符串列表，如 `["mcp:read", "task:run", "task:export"]`）、`expires_at: DateTime | None`、`last_used_at: DateTime | None`、`revoked_at: DateTime | None`、`created_at: DateTime default now`。

### Task 1.3：全库 26 张存量表三层作用域改造与单次安全迁移
按 Phase 0 核对结果精准改造 ORM 与 Alembic 迁移脚本：

1. **L1 全局平台层（不启 RLS）**：
   * `sys_role`：新增 `scope: String(16) default "PLATFORM" NOT NULL`（`PLATFORM` | `PROJECT`）。
   * `sys_audit_log`：新增 `project_id: Integer | None`（FK `project.id, ondelete="SET NULL"`），索引 `ix_sys_audit_project_created(project_id, created_at)`。
   * `sys_user`、`sys_permission`、`sys_user_role`、`sys_role_permission`、`grader_eval`：保持不动。
2. **L2 混合共享层（`project_id: Integer | None`，FK `project.id, ondelete="CASCADE"`）**：
   * 覆盖 6 张表：`model_config`、`prompt_template`、`prompt_template_version`、`data_source`、`capability`、`caliber`。
   * **双部分唯一索引替换**（对前 5 张主表）：删除原全局唯一索引（`ix_model_config_code`、`ix_prompt_template_code`、`ix_data_source_code`、`ix_capability_key`、`ix_caliber_key`），分别建立：
     * `uq_<table>_<col>_global`：`(<col>) UNIQUE WHERE project_id IS NULL`
     * `uq_<table>_<col>_project`：`(project_id, <col>) UNIQUE WHERE project_id IS NOT NULL`
   * `prompt_template_version`：增加 `project_id: Integer | None` 与索引 `ix_prompt_template_version_project_tpl(project_id, template_id)`，创建版本时始终同步父 `prompt_template.project_id`。
3. **L3 强隔离业务层（`project_id: Integer NOT NULL`，FK `project.id, ondelete="CASCADE"`）**：
   * 覆盖 13 张表：`environment`、`environment_variable`、`test_case`、`test_case_revision`、`gold_query`、`fact_result`、`case_candidate`、`batch_task`、`case_retry_request`、`execution_record`、`turn_trace`、`judge_result`、`maintenance_run`。
   * **唯一索引与热路径索引改造**：
     * `environment`：删 `ix_environment_code`，建 `uq_environment_project_code(project_id, code)`；并新增字段 `visibility: String(16) default "SHARED" NOT NULL`（`SHARED` | `PERSONAL`）、`owner_user_id: Integer | None`（FK `sys_user.id, ondelete="SET NULL"`）、`last_used_at: DateTime | None`、`is_archived: Boolean default False NOT NULL`。
     * `test_case`：删 `ix_test_case_code`，建 `uq_test_case_project_code(project_id, code)`；新增索引 `ix_test_case_project_dedupe(project_id, dedupe_hash)` 与 `ix_test_case_project_active_updated(project_id, deleted_at, updated_at, id)`。
     * `batch_task`：新增唯一索引 `uq_batch_task_project_code(project_id, code)`（迁移中若存在历史重名 code 先做唯一化后缀）与 `ix_batch_task_project_status_created(project_id, status, created_at)`。
     * `execution_record`：保留 `ix_execution_trace_uid` 全局唯一；新增 `(project_id, task_id, status)`、`(project_id, case_id, started_at)`、`(project_id, finished_at)`。
     * 其余子表均建立以 `project_id` 为最左前缀的热路径索引。
4. **Alembic 迁移顺序与默认种子数据**：
   * 迁移步骤：① 建新表 → ② 给 L1/L2/L3 存量表加可空 `project_id` → ③ 初始化默认 Domain（`ask-bill` 问账、`ask-plan` 问计、`ask-cause` 问因）及默认 6 个 Project（各 `dev`/`qa`，其中 Dev 留存 14/30/30 天，QA 留存 180/180/180 天），将全部存量 L3 数据回填至 `ask-bill-dev`（L2 存量资产保留 `project_id = NULL` 作为平台公共池）→ ④ 将 L3 表 `project_id` 改为 `NOT NULL` → ⑤ 替换索引 → ⑥ 开启并强制启用全部 L2/L3 表 RLS 策略。
   * 在 `db/seed.py` 与 `services/auth/seed.py` 中新增 4 个 `scope="PROJECT"` 内置角色：`PROJECT_OWNER`、`PROJECT_MAINTAINER`、`PROJECT_RUNNER`、`PROJECT_VIEWER`，并将默认 `admin` 用户加入默认项目成员。

### Task 1.4：RLS 策略工具、异步上下文管理器与迁移规范
1. **新建 `backend/billing_qa/db/rls.py`**：
   * 封装 `enable_strict_rls(op, table_name)`（L3 13 张表）与 `enable_hybrid_rls(op, table_name)`（L2 6 张表），均包含 `dialect.name == "postgresql"` 保护、可逆 `disable_rls(op, table_name)` 以及 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY`：
     * **L3 策略**：
       ```sql
       USING (
         current_setting('app.bypass_rls', true) = 'on'
         OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
       )
       WITH CHECK (
         current_setting('app.bypass_rls', true) = 'on'
         OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
       )
       ```
     * **L2 策略**：读允许 `project_id IS NULL` 或匹配当前项目；写要求平台管理员（`bypass_rls='on'`）才可写 `project_id IS NULL`，普通项目上下文只允许写入当前 `project_id`：
       ```sql
       -- SELECT policy
       USING (
         current_setting('app.bypass_rls', true) = 'on'
         OR project_id IS NULL
         OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
       )
       -- INSERT/UPDATE/DELETE policy
       USING (
         current_setting('app.bypass_rls', true) = 'on'
         OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
       )
       WITH CHECK (
         current_setting('app.bypass_rls', true) = 'on'
         OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
       )
       ```
2. **更新 `backend/migrations/script.py.mako`**：在模板顶部加入注释规范——任何新增业务表必须在同一迁移中明确归属（L1/L2/L3）、添加 `project_id` 最左前缀索引并调用 `db/rls.py` 开启 RLS。
3. **升级 `backend/billing_qa/core/context.py` 与 `backend/billing_qa/db/session.py`**：
   * `context.py` 新增 `ContextVar`：`current_project_id_var: ContextVar[int | None]`、`current_project_stage_var: ContextVar[str | None]`、`rls_bypass_var: ContextVar[bool]`，并提供 `ProjectContext` dataclass。
   * **`session.py` 实现 `asyncpg` 安全的事务上下文注入**：
     * **关键细节**：`SET LOCAL`（即 `set_config(..., true)`）仅对**当前单个事务**有效。如果在同一个 `AsyncSession` 内执行多次 `await db.commit()`，第 2 次事务开启后需要重新注入！
     * 实现统一助手 `async def apply_rls_context(session: AsyncSession, project_id: int | None = None, bypass_rls: bool = False) -> None`，并在 `AsyncSession` 同步引擎层的 `after_begin` 事件监听中（通过 `@event.listens_for(SessionLocal.sync_session_class, "after_begin")` 同步下发 `connection.execute(text("SELECT set_config(...)"))`）**自动覆盖单会话内多次 `commit()` 后的每一个新事务**！
     * 同时提供显式上下文管理器 `open_scoped_session(project_id: int)` 与 `open_bypass_session()`，确保 `ContextVar` 用 `token` 进出还原，绝不泄漏到其他协程。
     * `get_db()` 在 FastAPI 请求中直接读取当前协程的 `ContextVar`，自动保证每次事务（含多次 `commit()`）均携带正确的 `app.current_project_id`。

### Task 1.5：项目级鉴权、全部 18 个路由模块改造与新增空间管理 API
1. **`backend/billing_qa/core/authz.py` & `core/permissions.py`**：
   * 新增项目级权限解析依赖 `get_current_project(request, user, db)`：
     * 读取 `X-Project-Id` Header（兼容整型 ID 或项目 `code`）；缺少时对项目级路由直接返回 `400`（`PROJECT_CONTEXT_REQUIRED`）。
     * 校验用户是否为该 `ProjectMember`（平台 `is_admin` 自动拥有全项目访问权，普通用户非成员返回 `403`）。
     * 合并用户平台权限与在该 `ProjectMember` 角色对应的项目权限，写入 `current_project_id_var` 与 `current_project_stage_var`。
   * 新增项目级权限检查器 `require_project_permission(code)`、`require_project_module_access(read, write)`。
2. **逐一审计全部 18 个业务路由模块（`backend/billing_qa/api/v1/`）**：
   * **平台级路由（不要求 `X-Project-Id`）**：`auth.py`、`users.py`、`roles.py`、`audit.py`（支持按可选 `project_id` 过滤）、`grader.py`。
   * **项目级路由（强制依赖 `get_current_project`，所有写入操作显式填充 `project_id = project.id`）**：`cases.py`、`tasks.py`、`executions.py`、`environments.py`、`candidates.py`、`stats.py`、`maintenance.py`、`notifications.py`（按项目过滤派生自 `SysAuditLog` 的通知，允许项目成员直接读）、`ws.py`。
   * **混合共享层路由（要求 `X-Project-Id`；读可见公共 + 本项目私有；写公共项需平台管理员，写项目私有项需项目写权限）**：`models.py`、`prompts.py`（同步维护 `PromptTemplateVersion.project_id`）、`capabilities.py`、`calibers.py`。
   * **开发环境治理（`environments.py`）**：
     * 列表默认支持 `visibility=ALL|SHARED|PERSONAL` 与 `include_archived=false` 筛选；`PERSONAL` 环境仅对创建者（`owner_user_id == user.id`）与 `PROJECT_OWNER` 可见；
     * DEV 项目新建环境默认 `visibility="PERSONAL"`，QA 项目新建环境默认 `visibility="SHARED"` 且要求 `PROJECT_MAINTAINER` 及以上；
     * 任务/单测实际调用某环境时异步刷新 `last_used_at = now()`。
3. **新增空间管理路由 `backend/billing_qa/api/v1/workspaces.py`**（挂载至 `router.py`）：
   * `GET /api/v1/workspaces/my`：返回当前用户可访问的 Domain + Project 树（含用户在各项目的角色与权限码）。
   * `POST /api/v1/workspaces/domains`（平台管理员）：创建 `AgentDomain`，支持参数 `provision_default_projects=true` 一键初始化 `{code}-dev` + `{code}-qa` 两个 Project 及默认留存/并发配置。
   * `GET/POST/PATCH /api/v1/workspaces/projects`：项目管理（含 `max_concurrency`、三类留存天数）。
   * `GET/POST/PATCH/DELETE /api/v1/workspaces/projects/{project_id}/members`：成员与项目角色分配。
   * `GET/POST/DELETE /api/v1/workspaces/projects/{project_id}/tokens`：Project-Scoped PAT 签发（明文仅创建时返回一次）与吊销。

### Task 1.6：EventBus、WebSocket、Redis 与 MCP 全面租户化
1. **`core/control_store.py`**：所有任务控制 Key 保留按 `task_id` 或新增 `project_id` 命名空间，互不冲突。
2. **`core/event_bus.py` & `api/v1/ws.py`**：
   * 事件总线发布的所有消息载荷强制包含 `project_id: int`；将 `subscribe_all()` 替换为 `subscribe_project(project_id: int)`（保留旧签名仅内部兼容或直接迁移调用方）。
   * `/ws/tasks` 强制要求 Query 参数 `project_id`，握手校验用户对该项目拥有读权限，否则拒绝并关闭（`code=4403`）。
   * `/ws/tasks/{task_id}` 与 `/ws/executions/{execution_id}` 握手时先在目标 `project_id` 上下文中校验资源存在且用户具备该项目读权限，否则关闭 `4403`。
3. **`mcp/server.py`、`mcp/client.py` 与 `mcp/tools/*`**：
   * 替换个人自用模式：请求携带 `Authorization: Bearer bqb_pat_...` 时，计算 SHA-256 查 `sys_api_token`（校验未过期、未吊销、用户活跃、仍为项目成员），将 `(user_id, project_id, scopes)` 写入请求上下文，更新 `last_used_at`。
   * `InternalBackendClient` 不再用 `MCP_USERNAME/MCP_PASSWORD` 登录为全局管理员，改为以当前 PAT 绑定身份 + 固定 `X-Project-Id: str(project_id)` 转发内部请求。
   * 审计全部 33 个 MCP 工具：所有业务工具自动锁定到当前 PAT 的 `project_id`，禁止通过工具参数切换项目；`mcp/tools/admin.py` 的平台级管理操作对项目级 PAT 显式拒绝（403）。

### Task 1.7：Vue 3 前端租户化改造
基于 `frontend/src/` 真实结构（Vue 3 + vue-router 4 + Pinia + 原生 `fetch`）：
1. **新建 Pinia Store `frontend/src/stores/workspace.ts`**：
   * 维护 `domains`、`projects`、`currentProject`、`currentProjectPermissions`；提供 `loadWorkspaces()`、`selectProjectByCode(code)`，将最近访问项目持久化到 `localStorage['billing_qa_last_project']`。
2. **改造 `frontend/src/router.ts`**：
   * 业务路由全部收拢至 `/p/:projectCode/...`（dashboard、tasks、tasks/:id、cases、cases/:id、debug、prompts、traces/:id、settings、ops）；
   * 平台管理路由收拢至 `/admin/...`（domains、users、roles、audit）；
   * 根路径 `/` 自动重定向至 `/p/${lastOrFirstProjectCode}/dashboard`；
   * 路由前置守卫 `beforeEach` 同步切换 `workspaceStore.selectProjectByCode(to.params.projectCode)`，无权访问目标项目时跳转 `/403`。
3. **改造 `frontend/src/api/client.ts` 与 `frontend/src/composables/useTaskEventStream.ts`**：
   * `request()` 与 `downloadFile()` 对所有非 `/auth`、`/workspaces/my`、`/admin` 平台接口自动注入 `X-Project-Id: String(workspaceStore.currentProject.id)`；
   * `useTaskEventStream.ts` 监听 `workspaceStore.currentProject?.id` 变化，重连 `/ws/tasks?token=...&project_id=...`。
4. **改造 `frontend/src/components/AppShell.vue` 与 `SettingsView.vue`**：
   * `AppShell.vue` 顶栏新增 **Project Switcher** 下拉组件（按 `AgentDomain` 分组，展示 `DEV` / `QA` 彩色徽标），切换项目时保持当前子路径并刷新数据；
   * `SettingsView.vue` 的环境列表支持 `共享环境 / 个人调测环境` 分组与“显示已归档”开关，新增「项目设置 / 成员管理 / API Token」子页签；
   * 平台管理侧新增「业务域与项目初始化」视图（一键新建 Domain + Dev/QA 双 Project）。

### Task 1.8：测试基座改造与 Phase 1 硬验收
1. **`backend/pyproject.toml`**：注册 `markers = ["postgres_rls: real PostgreSQL low-privilege RLS isolation tests"]`。
2. **`backend/tests/conftest.py`**：
   * 保持与真实 PostgreSQL 连接；
   * 为非 `@pytest.mark.postgres_rls` 的存量测试自动绑定默认项目（`ask-bill-dev`）的 `ContextVar`，并在存量 API 测试客户端辅助中自动附带默认 `X-Project-Id`，使存量 500+ 测试在真实 RLS 开启下平滑全绿。
3. **新建 `backend/tests/test_tenant_isolation.py`**（标记 `@pytest.mark.postgres_rls`）：
   * 严格使用 `billingqa_app`（`NOSUPERUSER NOBYPASSRLS`），**不注入任何默认上下文**；
   * 构造 Project A（`ask-bill-dev`）与 Project B（`ask-bill-qa`）的用例、环境、任务、执行记录，断言：
     1. 事务未设 `app.current_project_id` 时，查询 13 张 L3 表全为 0 行，写入抛 PG `InsufficientPrivilege`；
     2. 同一 `AsyncSession` 内连续 `commit()` 两次后，第 2 个事务依然精准命中 Project A（验证 `after_begin` 对多事务生效）；
     3. L2 公共资产（`project_id IS NULL`）双项目可见，项目私有资产互不可见，普通项目用户无法修改公共资产；
     4. 用 Project A 成员 JWT + `X-Project-Id: B` 访问任何接口返回 `403`；漏传 `X-Project-Id` 返回 `400`；
     5. 用 Project A 成员连 `/ws/tasks?project_id=B` 或 `/ws/tasks/{task_b_id}` 被 `4403` 断开；
     6. 用 Project A 的 MCP PAT 无法读取或操作 Project B 任何资源，也无法调用平台管理员工具。

**Checkpoint 1 验收命令（必须全部通过后暂停汇报）**：
```bash
cd backend && python -m billing_qa.db.init_db
cd backend && python -m pytest -q -m postgres_rls tests/test_tenant_isolation.py
cd backend && python -m pytest -q
cd backend && ruff check .
cd frontend && npm run build
```

---

## Phase 2：1 GB 调用链冷热剥离、按项目 TTL 清理与面向 Agent 的流式裁剪导出

> **本阶段目标**：零新增中间件，将单批次 1 GB 原始调用链经 Zstd 压缩落盘至 `/data/traces/`（压至 ~90–120 MB），让 PostgreSQL 稳态保持轻量（< 1 GB），消灭 `UPDATE SET NULL` 写放大，并升级 JSONL 流式导出供分析 Agent 高效消费。

### Task 2.1：容器卷权限与 `TraceFileStore` 落盘引擎
1. **新增依赖**：`backend/pyproject.toml` 添加 `zstandard>=0.23.0,<1.0.0`。
2. **容器与编排改造**：
   * `backend/Dockerfile`：在 `USER billingqa` 之前执行 `mkdir -p /data/traces && chown 10001:10001 /data/traces`；
   * `docker-compose.yml` & `docker-compose.prod.yml`：定义命名卷 `trace_data:`，挂载 `trace_data:/data/traces`（保持 `read_only: true`）；
   * `core/config.py`：新增 `trace_storage_dir: str = "/data/traces"`、`trace_zstd_level: int = 3`、`trace_inline_fallback: bool = True`。
3. **新建 `backend/billing_qa/services/storage/trace_store.py`**：
   * 路径契约：`{trace_storage_dir}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst`（单执行独立文件，新老 Worker 并存零锁冲突）。
   * 原子写入：`write_turn_payload` / `append_or_save_execution_trace` 先写同目录 `.tmp.{uuid}` 文件再 `os.replace`，防半写损坏。
   * 路径穿越防护：读取时校验解析后的绝对路径必须位于 `trace_storage_dir` 之下且目录前缀匹配当前 `p_{project_id}`。
   * 同步压缩/解压通过 `asyncio.to_thread` 执行，绝不阻塞 FastAPI 事件循环。

### Task 2.2：`TurnTrace` 与 `ExecutionRecord` 冷热分离（Expand-and-Contract）
1. **Alembic 迁移**（严禁删旧列）：
   * `turn_trace` 新增可空列 `trace_blob_ref: String(512)`（指向相对路径）与 `payload_size_bytes: Integer | None`；
   * `execution_record` 将 `case_snapshot` 改为 **nullable**（旧数据保留不动，新数据若 `case_version` 已存于 `test_case_revision` 则不再重复存整份快照，消除 500× 冗余），并新增可空列 `trace_blob_ref: String(512)`。
2. **读写路径改造（`services/engine/executor.py`、`api/v1/executions.py`、`api/v1/tasks.py`）**：
   * **写入路径**：`executor.py` 的 `_save_turn()` 与 `_finalize()` 将 10 个重型字段（`request_payload`、`response_raw`、`raw_db_data`、`tool_calls`、`evidence`、`rendered_prompt`、`simulator_thought`、`hidden_context_released`、`generated_sql`、`api_params`）写入 `TraceFileStore` 的 `.json.zst`，PG `turn_trace` 仅存轻量检索列（`turn_index`、`query`、`final_answer` 截断前 1000 字摘要、`intent`、`ttft_ms`、`latency_ms`、`simulator_status`、`rule_check`、`trace_blob_ref`），10 个重列置 `NULL`。
   * **读取路径（透明向后兼容）**：新增统一读辅助 `hydrate_execution_detail(exec_record, turns)`——若 `trace_blob_ref` 非空则从 `TraceFileStore` 解压还原完整字段，为空则回退读取旧 PG 列；若 `case_snapshot` 为空则按 `(case_id, case_version)` 从 `test_case_revision` 读快照。前端 Trace 页面零感知。

### Task 2.3：按项目 TTL 的清理引擎重构
改造 **`backend/billing_qa/services/maintenance/cleanup.py`** 与 **`retention.py`**：
1. 清理循环改为在 `open_bypass_session()` 中查询全部活跃 `Project`，然后逐个切换 `open_scoped_session(project.id)` 使用该项目自身的 `trace_retention_days` / `execution_retention_days` / `task_retention_days` 执行清理，每个项目独立记录一条 `MaintenanceRun(project_id=project.id)`。
2. `CATEGORY_TRACE` 清理改造：
   * 优先扫描并直接 `unlink` 超过 `trace_retention_days` 的 `.json.zst` 文件及空目录，仅对仍有旧内联重字段的历史行保留兜底清理；彻底消灭新建数据的 PG `UPDATE SET NULL` 写放大。
3. 同时增加「开发环境自动归档」维护项：DEV 项目中 `visibility = 'PERSONAL'` 且 `last_used_at`（或 `created_at`）超过 14 天未使用的环境自动标记 `is_archived = True`。

### Task 2.4：流式压缩 + 面向 Agent 裁剪的 JSONL 导出
改造 **`backend/billing_qa/services/io/execution_jsonl.py`**、**`api/v1/tasks.py`** 与 **`mcp/tools/executions.py`**：
1. `GET /api/v1/tasks/{task_id}/export` 新增查询参数：
   * `compress: Literal["none", "gzip"] = "none"`（`gzip` 时使用增量 `zlib.compressobj(wbits=16 + zlib.MAX_WBITS)` 边产出边压缩，返回 `Content-Type: application/gzip` 与 `.jsonl.gz` 文件名，内存恒定 < 50 MB）；
   * `verdict: str | None = None`（逗号分隔过滤，如 `FAIL,ERROR` 或 `lucky_pass`，先在 PG 窄表过滤目标 `execution_id` 再回捞 `.json.zst`）；
   * `include: str | None = None`（逗号分隔模块：`summary,turns,tools,judge,raw`，默认不输出极重冗余原始 SSE 帧，按需裁剪 80%+ 体积）。
2. `execution_excel.py`、`multi_round_report.py` 等重 CPU 导出操作统一包进 `asyncio.to_thread(...)`，防止阻塞事件循环。
3. 在 `mcp/tools/executions.py` 中补充轻量“批次失败聚合摘要”与“获取带裁剪参数的导出下载信息”工具，打通分析 Agent「先查 PG 摘要 → 按需下 `.jsonl.gz`」两段式工作流。

**Checkpoint 2 验收命令（必须全部通过后暂停汇报）**：
```bash
cd backend && python -m billing_qa.db.init_db
cd backend && python -m pytest -q tests/test_trace_storage.py tests/test_task_result_export.py tests/test_maintenance_cleanup_integration.py
cd backend && python -m pytest -q
cd backend && ruff check .
```

---

## Phase 3：进程解耦、高并发流控与“长耗时用例必达终态”零停机热发布

> **本阶段目标**：打破 `--workers 1` 单进程瓶颈，将同一后端镜像拆分为 `api` / `worker-qa` / `worker-dev` / `cron` 四角色；实现用例级抢占 + 15s 动态续租 + 项目/环境并发配额 + 并存软排空热发布，确保发版 < 20s 完成且在途 10~20 分钟长耗时用例 100% 自然到达终态。

### Task 3.1：用例级抢占模型与心跳续租
1. **枚举与模型迁移**（`models/enums.py`、`models/execution.py`、`models/task.py`）：
   * `ExecutionStatus` 新增 **`QUEUED = "QUEUED"`**；
   * `execution_record` 新增列：
     * `claimed_by_worker_id: String(64) | None`
     * `lease_until: DateTime | None`
     * `reclaim_count: Integer default 0 NOT NULL`
     * `project_stage: String(16) | None`（冗余写入所属项目的 `DEV`/`QA`，使 Worker 无需跨表 JOIN 即可单表抢占）
   * 建部分索引：`ix_exec_claim_queue(project_stage, id) WHERE status = 'QUEUED'` 与 `ix_exec_lease_scan(status, lease_until) WHERE status = 'RUNNING'`。
2. **保留既有 `batch_task.run_token` / `run_lease_until` 协同职责（R13）**：
   * `api/v1/tasks.py` 启动/续跑/重试接口**不再调用进程内 `scheduler.start()`**，改为在当前项目事务中：将 `batch_task.status = "RUNNING"`、`start_requested_at = now()`，并为每个待执行用例批量生成 `status = "QUEUED"` 的 `execution_record` 占位行（单用例重试仍走 `case_retry_request`），随后通过 Redis 发布唤醒信号 `bqb:wake:{stage}`。
   * Worker 认领采用 PostgreSQL 原子抢占（`open_bypass_session()` 短事务，受项目配额与环境配额前置过滤）：
     ```sql
     SELECT id, project_id, task_id, case_id
     FROM execution_record
     WHERE status = 'QUEUED'
       AND (:stage_filter = 'ALL' OR project_stage = :stage_filter)
       AND project_id = ANY(:eligible_project_ids)
     ORDER BY id
     FOR UPDATE SKIP LOCKED
     LIMIT :batch_limit
     ```
     原子更新为 `status = 'RUNNING'`、`claimed_by_worker_id = :wid`、`lease_until = now() + interval '60 seconds'` 后**立即提交释放连接**，随后切入 `open_scoped_session(exec_project_id)` 执行用例。
3. **动态续租 + 硬超时兜底 + 批次原子收口**：
   * 每条运行中的用例挂载后台续租协程：每 15 秒将 `lease_until` 延后 60 秒；
   * 强制单用例硬超时契约（`core/config.py` 新增 `case_hard_timeout_seconds: int = 1200`）：超时触发后主动落终态 `status = "ERROR"`、`error_kind = "HARD_TIMEOUT"` 并保留已完成轮次 Trace；
   * 孤儿回收扫描（由 `cron` 或空闲 Worker 周期触发）：对 `status = 'RUNNING' AND lease_until < now()` 的记录，若 `reclaim_count < 2` 重置为 `QUEUED`（`reclaim_count + 1`），否则收口为终态 `ERROR (WORKER_LOST)`；
   * **批次原子收口**：每条用例落入终态集合后，按 `task_id` 加行锁检查是否已无 `status IN ('QUEUED', 'RUNNING', 'PENDING')` 记录，最后一条完成者原子将 `batch_task.status` 推进至 `COMPLETED`（或响应终止态 `ABORTED`）、汇总指标并触发下一轮链（复用既有 `_ensure_next_round`）。

### Task 3.2：同镜像四角色进程拆分与双层并发流控
1. **新建 `backend/billing_qa/worker_main.py` 与 `backend/billing_qa/cron_main.py`**：
   * `main.py`（`api` 模式）：启动时执行 `verify_rls_runtime_role`，**不再启动**进程内 `scheduler` / `schedule_dispatcher` / `cleanup_dispatcher`，支持 `--workers ${API_WORKERS:-2}` 真正多进程并发。
   * `worker_main.py`（`worker` 模式）：读取 `WORKER_ID`（默认 `{hostname}-{short_uuid}`）、`WORKER_STAGE_FILTER`（`QA` / `DEV` / `ALL`）、`WORKER_MAX_CONCURRENCY`（默认 20）、`APP_VERSION`；启动后向 Redis 注册表写入心跳 Hash（`bqb:workers:{worker_id}`，TTL 45s，含 `status=ACTIVE|DRAINING`、`stage`、`version`、`in_flight`、`started_at`）。
   * `cron_main.py`（`cron` 模式）：专职运行 `schedule_dispatcher`、`cleanup_dispatcher` 与孤儿租约回收器（通过 Redis 分布式锁防重复执行）。
   * 更新 **`backend/docker-entrypoint.sh`**：支持 `api`（多 worker）、`worker`、`cron`、`init-db`、`migrate`、`mock-*` 模式。
2. **双层并发流控与 HTTP 连接池扩容**：
   * 在 `core/control_store.py` 使用 Redis Lua 原子计数实现 `project_id` 级（受 `project.max_concurrency` 约束）与 `environment_id` 级并发槽位借还（带 TTL 防进程崩溃泄漏）；
   * `services/adapter/target_api.py` 与 `services/llm/client.py` 复用进程级全局 `httpx.AsyncClient`，显式配置 `httpx.Limits(max_connections=500, max_keepalive_connections=100)`。

### Task 3.3：长耗时用例“并存软排空”状态机与运维监控 API
1. **Worker 软排空实现（`worker_main.py`）**：
   * 监听两类排空触发源：① 收到 `SIGUSR1` 或 `SIGTERM` 信号；② Redis `bqb:workers:{worker_id}` 状态被置为 `DRAINING`。
   * 一旦进入 `DRAINING`：
     1. 立即停止从数据库抢占任何新的 `QUEUED` 用例或重试请求；
     2. **严禁调用 `task.cancel()`**，持续为所有在途用例续租直至其 100% 跑完到达终态、写库并刷盘 Trace；
     3. 当 `in_flight == 0` 时，清理 Redis 注册表与数据库连接池，执行 `sys.exit(0)` 正常退出。
2. **新增运维接口 `backend/billing_qa/api/v1/ops.py`**（平台管理员权限）：
   * `GET /api/v1/ops/workers`：返回所有在线/排空中 Worker 实时状态（版本、池类型、状态、在途用例数、最后心跳）。
   * `POST /api/v1/ops/workers/{worker_id}/drain`：向指定 Worker 写入 `DRAINING` 信号。
   * `POST /api/v1/ops/workers/drain-old`（参数 `keep_version`）：一键排空所有版本不等于 `keep_version` 的旧 Worker。
   * 在前端 `OpsView.vue` 新增「Worker 算力池状态」卡片与手动排空按钮。

### Task 3.4：容器编排重构与零停机 `release.sh`
1. **更新 `docker-compose.yml` 与 `docker-compose.prod.yml`**：
   * 拆出 `db-init`、`api`、`worker-qa`（`WORKER_STAGE_FILTER=QA`，`restart: on-failure`）、`worker-dev`（`WORKER_STAGE_FILTER=DEV`，`restart: on-failure`）、`cron`、`frontend`；
   * 为 `api`/`worker-qa`/`worker-dev` 配置 `ulimits.nofile: 65535` 与 `trace_data:/data/traces` 卷；
   * 生产 Nginx 模板（`deploy/nginx/tls-gateway.conf.example` 与前端容器 nginx 配置）拆出 `upstream_api.inc` 支持动态切换上游容器并 `nginx -s reload`。
2. **重写 `deploy/scripts/release.sh` 零停机发布流程**：
   1. 前置检查 + 备份 PG 元数据库（因 Trace 已外置，秒级完成）；
   2. 运行 `db-init` 执行前向兼容迁移；
   3. **API 蓝绿切换**：拉起新版 `bqb-api-${TAG}` → 探活 `/health` 通过 → 更新 `upstream_api.inc` 并 `nginx -s reload` → 优雅停止旧版 API 容器；
   4. **Worker 并存软排空**：以 `--restart on-failure` 拉起新版 `bqb-worker-qa-${TAG}` 与 `bqb-worker-dev-${TAG}` → 确认新 Worker 心跳注册成功 → 调用 `POST /api/v1/ops/workers/drain-old` 排空全部旧版 Worker → 清理历史上已 `Exited (0)` 的残余容器 → **脚本立即返回成功（耗时 < 20s，不阻塞等待旧长用例退出）**；
   5. 更新 `cron` 与 `frontend`。

**Checkpoint 3 验收命令（必须全部通过后暂停汇报）**：
```bash
cd backend && python -m billing_qa.db.init_db
cd backend && python -m pytest -q tests/test_worker_claim_and_drain.py tests/test_task_resume.py tests/test_orphaned_executions.py
cd backend && python -m pytest -q
cd backend && ruff check .
cd frontend && npm run build
bash -n deploy/scripts/release.sh
```
> 其中新建的 `tests/test_worker_claim_and_drain.py` 必须模拟一个耗时 5 秒的在途用例：执行到第 1 秒时向 Worker 触发 `DRAINING`，断言：① 新入队的第 2 条用例不被该旧 Worker 抢占；② 正在跑的第 1 条用例**完整运行到终态 `PASS`**（非 `ABORTED`）后旧 Worker 才以 `0` 退出；③ 新 Worker 秒级抢占并跑完第 2 条用例，最终整批 `BatchTask` 原子收口为 `COMPLETED`。

---

## Phase 4：开发与测试用例血缘打通 & 四道门禁「用例晋级」工作台

> **本阶段目标**：复用现有 `TestCaseRevision`、`CaseCandidate`、`self_check.py`、`dedupe_hash`、`core/search.py` 与 `SysAuditLog` 通知机制，打通「QA 全集 → Dev 子集按需拉取与 Diff 同步」和「Dev → QA 四道自动化门禁 + 评审合入」全链路闭环。

### Task 4.1：血缘字段与 `CasePromotion` 晋级单模型
1. **`backend/billing_qa/models/test_case.py` 新增 5 列**（Alembic 迁移）：
   * `lineage_key: String(36)`（UUIDv4，同 `AgentDomain` 内开发与测试配对锚点；存量行迁移时回填 UUID，建索引 `ix_test_case_project_lineage(project_id, lineage_key)`）；
   * `upstream_case_id: Integer | None`（指向 QA 侧配对用例 ID）；
   * `upstream_revision_version: Integer | None`（已同步或晋级对齐的 QA `TestCaseRevision.version`）；
   * `case_tier: String(16) default "DEV_WORKING" NOT NULL`（`DEV_WORKING` | `QA_BASELINE` | `QA_GOLDEN`；回填时 DEV 项目置 `DEV_WORKING`，QA 项目置 `QA_BASELINE`）；
   * `origin_type: String(24) default "MANUAL" NOT NULL`（`MANUAL` | `PULLED_FROM_QA` | `PROMOTED_FROM_DEV` | `MINED_FROM_TRACE`）。
2. **新建 `backend/billing_qa/models/case_promotion.py`**（`__tablename__ = "case_promotion"`，归属 L1/域级跨项目表，RLS 允许 `source_project_id` 或 `target_project_id` 匹配当前项目）：
   * `id: Integer PK`、`domain_id: Integer FK(agent_domain.id)`、`source_project_id: Integer FK(project.id)`、`target_project_id: Integer FK(project.id)`、`source_case_id: Integer FK(test_case.id, ondelete="CASCADE")`、`source_revision_version: Integer NOT NULL`（提单时锁死的不可变版本号）、`source_snapshot: JSON NOT NULL`（固化提单瞬间完整快照，防开发修改导致审的不一致）、`target_case_id: Integer | None`、`action_type: String(16)`（`CREATE` | `UPDATE`）、`status: String(24)`（`GATE_FAILED` | `PENDING_REVIEW` | `APPROVED` | `CHANGES_REQUESTED` | `REJECTED`）、`gate_report: JSON`、`evidence_snapshot: JSON`（提单时固化的开发侧最近通过执行摘要）、`submit_note: Text | None`、`submitted_by: String(64)`、`reviewer_id: Integer | None`、`reviewed_by: String(64) | None`、`review_comment: Text | None`、`reviewed_at: DateTime | None`、`TimestampMixin`。

### Task 4.2：受控跨空间领域服务与四道自动化门禁
新建 **`backend/billing_qa/services/case_flow/service.py`**（全系统**唯一**允许同 `AgentDomain` 下跨项目复制快照的受控服务）：

1. **强边界守卫**：每次跨空间操作必须校验 `source_project.domain_id == target_project.domain_id` 及操作人对应权限，仅在短事务内使用 `open_bypass_session()` 读取源快照并写入目标项目。
2. **链路 A：QA 全集 → Dev 子集按需拉取与 Diff 同步**：
   * `list_upstream_qa_cases(dev_project_id, filters)`：按标签、业务口径、模块、关键词预览同域 QA 用例列表（仅暴露用例元信息与是否已在 Dev 存在配对，要求调用者在 Dev 有写权且在 QA 有读权或同域拉取权限）。
   * `pull_subset_from_qa(dev_project_id, qa_case_ids, conflict_policy)`：复制 QA 用例最新 `TestCaseRevision` 快照写入 Dev 空间，继承相同 `lineage_key`，写入 `upstream_case_id`、`upstream_revision_version`、`origin_type="PULLED_FROM_QA"`、`case_tier="DEV_WORKING"`，生成新修订记录。
   * `check_upstream_updates(dev_project_id)` & `get_upstream_diff(dev_case_id)`：比对 Dev 用例的 `upstream_revision_version` 与对应 QA 用例 `current_version`，基于既有 `services/revision/snapshot.py` 输出字段级 Diff；支持 `sync_from_upstream(dev_case_id)` 一键覆盖或 `ignore_upstream_version` 保留本地调测稿。
3. **链路 B：Dev → QA 门禁式用例晋级（四道硬门禁）**：
   * 提交晋级 `submit_promotion(dev_project_id, source_case_ids, note, operator)` 时，同步运行 4 道门禁并产出结构化 `gate_report`：
     * **Gate 1（契约完整性）**：按 `grading_mode` / `case_type` 校验必填字段（如 `expected_answer` 或 `answer_envelope` / `response_contract`、单轮 `query` 或多轮 `turns`/`user_goal` 非空）。
     * **Gate 2（模板与规则静态自检）**：校验 `prompt_overrides`、模板变量语法、关联公共模板有效性与预期规则结构合法（复用现有 `templating/engine.py` 与规则校验器）。
     * **Gate 3（开发执行实证）**：查询该 `source_case_id` 在 `case_version == current_version` 下近 14 天内至少存在 1 条 **`status == "PASS"`**（严格遵守 R3！）的有效执行记录，并将该条执行摘要（`trace_uid`、`total_score`、`turns_used`、`latency_ms`、`finished_at`）固化进 `evidence_snapshot`。
     * **Gate 4（血缘定位与查重预警）**：按 `lineage_key` 判断目标 QA 项目中是否已有配对用例（判定 `CREATE` 或 `UPDATE`）；新增场景下使用 `dedupe_hash` 精确索引与 `core/search.py` 相似检索在 QA 全集中输出疑似重复提示（精确重命中直接拦阻，高相似给预警供评审查看）。
   * 任意硬门禁失败：记录 `status = "GATE_FAILED"` 直接退回开发，不发测试通知；
   * 门禁全过：置 `status = "PENDING_REVIEW"`，写入 `SysAuditLog(project_id=target_project_id, action="case_promotion:submitted", ...)` 驱动 QA 成员通知。
4. **QA 评审与事务合入**：
   * `approve_promotion(promotion_id, reviewer, comment)`（强校验评审人在 `target_project_id` 具备 `PROJECT_MAINTAINER` 及以上权限）：
     * 在单一事务内将 `source_snapshot` 写入或更新至 QA 项目的 `test_case`（若 `UPDATE` 且 QA 期间有新版本则检测基线冲突提示），生成新 `TestCaseRevision`，设 `case_tier = "QA_BASELINE"`、`origin_type = "PROMOTED_FROM_DEV"`；
     * 同步回写 Dev 侧 `source_case` 的 `upstream_case_id` 与 `upstream_revision_version = new_qa_version`，令双侧血缘重新对齐；
     * 写双侧 `SysAuditLog` 审计与结果通知。
   * `request_changes_promotion` / `reject_promotion`：更新状态、记录评审意见并写入 `source_project_id` 的审计通知，开发修改后基于新修订版本可重新提交。
   * **黄金集打标**：`PATCH /api/v1/cases/{case_id}/tier` 允许 QA 项目 Maintainer 将稳定用例从 `QA_BASELINE` 提升为 `QA_GOLDEN`。

### Task 4.3：晋级与拉取 API 路由及候选池衔接
1. **新建 `backend/billing_qa/api/v1/case_flow.py`**（挂载至 `router.py`）：
   * `GET /api/v1/case-flow/upstream-cases`（QA 全集预览）
   * `POST /api/v1/case-flow/pull`（批量拉取子集到 Dev）
   * `GET /api/v1/case-flow/cases/{case_id}/upstream-diff` & `POST /api/v1/case-flow/cases/{case_id}/sync-upstream`
   * `POST /api/v1/case-flow/promotions`（支持单条/批量发起晋级，立即返回每条的 `gate_report`）
   * `GET /api/v1/case-flow/promotions` & `GET /api/v1/case-flow/promotions/{id}`（含左右分栏 Diff 与固化证据）
   * `POST /api/v1/case-flow/promotions/{id}/approve` | `request-changes` | `reject`
2. **打通 `candidates.py`**：调用链分析 Agent 经 MCP 写入开发项目 `case_candidate` 后，转正生成的 `TestCase` 自动标记 `origin_type = "MINED_FROM_TRACE"`、`case_tier = "DEV_WORKING"`，无缝衔接后续晋级流。

### Task 4.4：Vue 3 前端用例流转与晋级评审工作台
1. **`CasesView.vue` & `CaseDetailView.vue`**：
   * 在 DEV 项目中展示「从测试基线拉取」弹窗（支持按标签/口径筛选）、用例行 `上游有更新` 角标与字段级 Diff 同步抽屉、单条/批量「申请晋级到测试」按钮（实时展示四道门禁体检结果）；
   * 在 QA 项目中展示用例层级标签（`基准集` / `黄金集`）及「标记为黄金集」操作。
2. **新建 `frontend/src/views/PromotionsView.vue`**（挂载至 `/p/:projectCode/promotions`）：
   * 开发视角查看我提交的晋级单、门禁失败项与测试评审退回意见；
   * 测试视角查看待评审晋级队列，提供左右分栏 **Snapshot Diff + 四道门禁报告 + 开发固化执行证据** 一屏评审，支持一键「批准晋级 / 退回修改 / 拒绝」。

**Checkpoint 4 验收命令（最终全量验收）**：
```bash
cd backend && python -m billing_qa.db.init_db
cd backend && python -m pytest -q tests/test_case_flow_promotion.py
cd backend && python -m pytest -q -m postgres_rls tests/test_tenant_isolation.py
cd backend && python -m pytest -q
cd backend && ruff check .
cd frontend && npm run build
```