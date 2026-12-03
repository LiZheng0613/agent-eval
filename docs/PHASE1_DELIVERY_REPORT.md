> **文档状态**：历史阶段报告，仅用于追溯当时交付。当前实现、版本与部署状态以 [`CURRENT_PROJECT_STATUS.md`](CURRENT_PROJECT_STATUS.md) 为准。
# Phase 1 交付报告：两级空间建模、PG RLS 与 Vue 3 租户化

> 日期：2026-12-02
> 规范：`docs/MULTI_TENANT_AGENT_PROMPT.md` v2.0（R1–R16 拍板表）
> 状态：Phase 1 已完成，机器验收全部通过，**未执行 Git Commit**，等待人工检查。

---

## 1. 完成任务核对

| Task | 状态 | 说明 |
|---|---|---|
| 1.1 PG 双角色配置、初始化与启动安全守卫 | ✅ | `MIGRATION_DATABASE_URL` / `DB_APP_USER` / `DB_APP_PASSWORD` / `ENFORCE_RLS_RUNTIME_CHECK`；`db-init` 幂等建角色并授权；启动期 `verify_rls_runtime_role` 拒绝 SUPERUSER/BYPASSRLS；**生产环境若 `DEFAULT_PROJECT_CODE` 非空或 `MCP_ALLOW_DEV_BYPASS=true` 直接抛 RuntimeError 拒绝启动** |
| 1.2 两级空间、成员与 PAT 模型 | ✅ | 新增 `agent_domain` / `project` / `project_member` / `sys_api_token` |
| 1.3 26 张存量表三层作用域改造 | ✅ | L1 7 张、L2 6 张、L3 13 张；单次 Expand-and-Contract 迁移；默认 3 域 6 项目；4 个 PROJECT 角色 |
| 1.4 RLS 工具、异步上下文、迁移规范 | ✅ | `db/rls.py`、`script.py.mako` 强制注释、ContextVars、`after_begin` 多事务重注入、ORM 双保险 |
| 1.5 项目鉴权、18 个路由、Workspaces API | ✅ | 平台 5 个 / 项目 9 个 / 混合 4 个；`workspaces.py` 完整 Domain/Project/Member/Token |
| 1.6 EventBus、WS、Redis、MCP 租户化 | ✅ | 事件带 `project_id`、`subscribe_project`、WS 4403、PAT 锁定项目、MCP 管理工具拒绝 |
| 1.7 Vue 3 前端租户化 | ✅ | Pinia workspace store、`/p/:projectCode` 路由、Project Switcher、请求头注入、WS 重连、环境筛选、项目设置页、业务域管理页；**切换项目位于详情页时自动回退父列表页/仪表盘** |
| 1.8 测试基座与硬验收 | ✅ | `postgres_rls` marker、默认项目上下文、`test_tenant_isolation.py` 7 项 |

---

## 2. 变更文件清单

### 2.1 新增

- `backend/billing_qa/models/workspace.py`
- `backend/billing_qa/db/rls.py`
- `backend/billing_qa/core/project_scope.py`
- `backend/billing_qa/api/v1/workspaces.py`
- `backend/migrations/versions/b7d1f4a2c9e8_multitenant_workspace_rls.py`
- `backend/tests/test_tenant_isolation.py`
- `frontend/src/stores/workspace.ts`
- `frontend/src/views/ProjectSettingsView.vue`
- `frontend/src/views/admin/DomainsView.vue`

### 2.2 修改（后端）

- 核心：`core/config.py`、`context.py`、`authz.py`、`permissions.py`、`security.py`、`event_bus.py`、`exceptions.py`
- 数据库：`db/base.py`、`session.py`、`init_db.py`、`migrations.py`、`seed.py`、`migrations/env.py`、`migrations/script.py.mako`
- 模型（全部 13 个模型文件 + `models/__init__.py`）
- 路由：`api/v1/{router,cases,tasks,executions,environments,candidates,stats,models,prompts,capabilities,calibers,maintenance,notifications,ws,serializers}.py`
- 服务：`services/auth/{seed,service}.py`、`services/engine/{scheduler,executor,schedule}.py`、`services/notifications.py`
- MCP：`mcp/{server,client}.py`
- 应用入口：`main.py`
- 配置样例：`pyproject.toml`、`backend/.env.example`、`deploy/.env.docker.example`、`docker-compose.yml`

### 2.3 修改（前端）

- `frontend/src/router.ts`
- `frontend/src/stores/workspace.ts`（新增）
- `frontend/src/api/client.ts`、`api/index.ts`
- `frontend/src/components/AppShell.vue`
- `frontend/src/composables/useTaskEventStream.ts`
- `frontend/src/views/SettingsView.vue`
- `frontend/src/types.ts`

### 2.4 测试适配

- `backend/tests/conftest.py`：注册默认项目上下文、`postgres_rls` 无上下文开关、测试内允许 MCP dev bypass
- `backend/tests/test_migrations.py`：断言迁移 URL 来源改为 `sync_migration_database_url`
- `backend/tests/test_model_registry.py`：隔离公共 L2 模型状态时改用 bypass 会话（断言未削弱）

---

## 3. Schema & RLS 变更摘要

### 3.1 新增表

| 表 | 说明 |
|---|---|
| `agent_domain` | 业务域（ask-bill / ask-plan / ask-cause） |
| `project` | 项目（每域 dev/qa，含并发与三类留存） |
| `project_member` | 项目成员 + PROJECT_* 角色 |
| `sys_api_token` | Project-Scoped PAT（仅存 SHA-256） |

### 3.2 L1 改造

- `sys_role.scope`：`PLATFORM` / `PROJECT`
- `sys_audit_log.project_id`（可空，SET NULL）+ `ix_sys_audit_project_created`
- 新增 4 个 PROJECT 角色与 11 个项目级权限码

### 3.3 L2 混合共享（6 张，全部 `ENABLE + FORCE RLS`）

`model_config`、`prompt_template`、`prompt_template_version`、`data_source`、`capability`、`caliber`

- 可空 `project_id` + 双部分唯一索引（`uq_*_global` / `uq_*_project`）
- SELECT 可见公共 + 当前项目；写仅当前项目（公共写需 bypass）

### 3.4 L3 强隔离（13 张，全部 `ENABLE + FORCE RLS`）

`environment`、`environment_variable`、`test_case`、`test_case_revision`、`gold_query`、`fact_result`、`case_candidate`、`batch_task`、`case_retry_request`、`execution_record`、`turn_trace`、`judge_result`、`maintenance_run`

- `project_id NOT NULL` + 复合唯一/热路径索引
- 存量数据回填 `ask-bill-dev`
- `environment` 新增 `visibility`、`owner_user_id`、`last_used_at`、`is_archived`

### 3.5 RLS 策略

- L3：`p_tenant_isolation`，USING + WITH CHECK 均为
  `bypass = 'on' OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer`
- L2：`p_hybrid_select`（公共行可见）+ `p_hybrid_write`（仅当前项目/ bypass）
- 未设置上下文时严格返回 0 行并拒绝写入

---

## 4. 实测结果（Checkpoint 1 原始命令）

### 4.1 初始化/迁移

```bash
cd backend && python -m billing_qa.db.init_db
```
结果：`数据表已就绪，共 30 张`、`运行时低权限账号已就绪: billingqa_app`、默认业务域/项目/成员同步成功。

### 4.2 真实 PG RLS 硬验证

```bash
cd backend && python -m pytest -q -m postgres_rls tests/test_tenant_isolation.py
```
结果：**8 passed in 2.62s**

覆盖：
1. 无上下文时 13 张 L3 表全部 0 行、越权 INSERT 抛 `ProgrammingError`；
2. 同一 `AsyncSession` 连续 `commit()` 两次后仍只命中 Project A；
3. L2 公共资产双项目可见、私有资产互不可见、普通项目 UPDATE 公共行 `rowcount=0`；
4. API：A 成员 + `X-Project-Id: B` → 403，漏传 Header → 400；
5. WS：连接 B 项目 / B 任务 → 实际握手 `4403`；
6. MCP：A 的 PAT 读取 B 用例、调用平台管理工具均 `isError`；REST 篡改 Header → 403。

补充直连证据（`billingqa_app`）：

```text
current_user=billingqa_app | rolsuper=f | rolbypassrls=f
无上下文 test_case 计数 = 0
set_config 项目 A 后 test_case 计数 = 180
```

### 4.3 全量测试

```bash
cd backend && python -m pytest -q
```
结果：**651 passed, 8 warnings in 138.66s**

### 4.4 Ruff

```bash
cd backend && python -m ruff check .
```
结果：**All checks passed!**

### 4.5 前端构建

```bash
cd frontend && npm run build
```
结果：`vue-tsc --noEmit && vite build` 成功，**built in 13.79s**。

---

## 5. 待人工确认项 / 遗留注意事项

1. **本地验证库**：使用本机 PostgreSQL 17.6（`billing_qa_mt`）完成验收，未使用远程 Docker 环境；SQL 与 16 兼容。
2. **本地 `.env`**：已生成 `backend/.env`（gitignored，含本地 `billingqa_app` 密码），未提交。
3. **项目切换刷新策略**：Project Switcher 切换时保留当前子路径并整页重载，确保所有页面查询缓存/WS 连接彻底重建。
4. **前端角色权限映射**：菜单级权限按 PROJECT_* 角色在前端做镜像映射；自定义项目角色的细粒度菜单可能不完整，但后端始终强制校验。
5. **公共 L2 资产管理**：Phase 1 仅通过 bypass/seed 维护公共池，未新增“平台公共资产编辑”前端入口（规范未要求该端点）。
6. **通知口径**：`/notifications` 对项目成员开放，返回“平台公共（project_id IS NULL）+ 当前项目”的审计投影（R7 解释）。
7. **测试专用回退**：`DEFAULT_PROJECT_CODE` 仅用于非 `postgres_rls` 存量测试；生产留空。`MCP_ALLOW_DEV_BYPASS` 默认 `false`，仅 conftest 打开。
8. **未提交**：按指令完成验收后暂停，等待人工检查与 Git Commit；尚未执行任何 commit。
