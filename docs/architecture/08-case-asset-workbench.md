---
doc_id: ARCH-010
title: 用例资产动态工作台（分类树 / 执行态读模型 / 自定义字段 / 保存视图）
status: Accepted
version: 1.0.0
updated: 2026-12-08
scope: TestCase / CaseCategory / CaseExecutionStat / CaseFieldDefinition / CaseSavedView / MCP / Vue Workbench
---

# 08 · 用例资产动态工作台（Case Asset Workbench）

本文档定义平台 **用例资产动态工作台（`ARCH-010`）** 的数据模型、PostgreSQL `FORCE RLS` 安全策略、按环境口径隔离的执行态增量聚合、REST API 契约、MCP 工具对齐及 Vue 3 前端模块化设计。

---

## 1. 架构目标与边界

将 `/p/:projectCode/cases` 从固定 5 列单页列表重构为多维动态用例资产工作台，核心闭环如下：

1. **业务分类树治理（`case_category`）**：支持最多 5 级树形分类、物化路径 `path` 维护、拖拽归类、子树移动防环检测、非空删除迁移策略及未分类收口；保留 `test_case.tags` 作为跨分类横向标签。
2. **按环境口径隔离的执行态读模型（`case_execution_stat`）**：通过 `env_scope_key`（`0` 代表全正式环境汇总，正整数代表具体 `environment_id`）分别维护用例执行画像，严格排除 `SANDBOX` 草稿试跑与未判定/人工终止（`pass_flag IS NULL`）记录；列表查询通过单次 `LEFT JOIN` 带出，绝不 N+1。
3. **自定义字段扩展（`case_field_definition` + `test_case.custom_fields`）**：单项目最多 30 个启用自定义字段，覆盖 10 种字段类型、API 白名单校验、JSONB `GIN (jsonb_path_ops)` 索引及 Excel 动态列导入导出。
4. **视图调整与保存闭环（`case_saved_view` + `case_view_default`）**：支持表格 / 卡片墙 / 列表+详情三态布局、紧凑/舒适/宽松密度、多维分组与多列排序、列显隐/固定/排序、左栏宽度拖拽与显隐；支持保存为个人或团队共享视图、设默认、复制、还原及 JSON 导入导出。
5. **不破坏既有平台能力**：完整保留 `TestCaseRevision` 版本/Diff/回滚、`DEV ↔ QA` 跨团队流转（`approval_request`）、`QA_GOLDEN` 黄金盲测隔离、上游基线同步 Diff、`CaseDebugWorkbench` 沙盒调试与 `RunCompare` 对比。

---

## 2. 数据库设计与 PostgreSQL `FORCE RLS`

基于迁移 `j5e6f7a8b9c0` 新增 Alembic 迁移。所有新表均继承 `StrictProjectScopedMixin`，并在 PostgreSQL 下启用 `enable_strict_rls`（`downgrade()` 调用 `disable_rls` 可逆回退）。

```mermaid
erDiagram
    PROJECT ||--o{ CASE_CATEGORY : owns
    CASE_CATEGORY ||--o{ CASE_CATEGORY : parent_of
    CASE_CATEGORY ||--o{ TEST_CASE : contains
    PROJECT ||--o{ TEST_CASE : owns
    TEST_CASE ||--o{ CASE_EXECUTION_STAT : summarizes
    PROJECT ||--o{ CASE_FIELD_DEFINITION : defines
    PROJECT ||--o{ CASE_SAVED_VIEW : owns
    SYS_USER ||--o{ CASE_SAVED_VIEW : creates
    CASE_SAVED_VIEW ||--o{ CASE_VIEW_DEFAULT : pinned_by
```

### 2.1 `case_category`

| 列 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `BIGSERIAL PK` | 主键 |
| `project_id` | `BIGINT NOT NULL` | L3 严格租户隔离键 |
| `parent_id` | `BIGINT NULL FK → case_category(id) ON DELETE RESTRICT` | 父分类，根为 `NULL` |
| `name` | `VARCHAR(80) NOT NULL` | 同父级下非软删除重名唯一 |
| `path` | `VARCHAR(512) NOT NULL` | 物化路径，形如 `/12/45/`（创建 flush 后更新，移动子树批量重写） |
| `depth` | `SMALLINT NOT NULL` | `1..5` |
| `sort_order` | `INTEGER NOT NULL DEFAULT 0` | 同层排序 |
| `color` | `VARCHAR(16) NULL` | 可选色点 |
| `created_by` / `updated_by` | `VARCHAR(64) NULL` | 审计操作者 |
| `created_at` / `updated_at` | `TIMESTAMP NOT NULL` | 时间戳 |
| `deleted_at` | `TIMESTAMP NULL` | 软删除 |

- 索引：`(project_id, parent_id, sort_order)`、`(project_id, path)`；部分唯一索引 `uq_case_category_sibling(project_id, COALESCE(parent_id, 0), name) WHERE deleted_at IS NULL`。

### 2.2 `test_case` 扩展列

| 列 | 类型 | 说明 |
| :--- | :--- | :--- |
| `category_id` | `BIGINT NULL FK → case_category(id) ON DELETE SET NULL` | 主分类归属，`NULL` 归入「未分类」 |
| `custom_fields` | `JSONB NOT NULL DEFAULT '{}'`（ORM 侧兼容 JSON） | 自定义字段值字典 |

- 索引：`(project_id, category_id, updated_at DESC)`、PostgreSQL 下 `GIN (custom_fields jsonb_path_ops)`。

### 2.3 `case_execution_stat`（按环境口径的执行态读模型）

| 列 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `BIGSERIAL PK` | 主键 |
| `project_id` | `BIGINT NOT NULL` | L3 隔离键 |
| `case_id` | `BIGINT NOT NULL FK → test_case(id) ON DELETE CASCADE` | 用例 ID |
| `environment_id` | `BIGINT NULL FK → environment(id) ON DELETE CASCADE` | 所属环境；`NULL` 表示全正式环境汇总 |
| `env_scope_key` | `BIGINT NOT NULL DEFAULT 0` | `0` 代表全正式环境汇总，正整数等于 `environment_id`（避免 PG `NULL != NULL` 破坏 `ON CONFLICT`） |
| `last_execution_id` | `BIGINT NULL` | 最近一次已终态正式执行 ID |
| `last_status` | `VARCHAR(32) NULL` | `PASS`/`FAIL`/`ERROR`/`MAX_TURNS_EXCEEDED`/`REPETITION_ABORT` |
| `last_pass_flag` | `BOOLEAN NULL` | 最近一次是否通过 |
| `last_lucky_pass` | `BOOLEAN NOT NULL DEFAULT false` | 最近一次是否为幸运通过 |
| `last_finished_at` | `TIMESTAMP NULL` | 最近一次结束时间 |
| `last_latency_ms` | `DOUBLE PRECISION NULL` | 最近一次端到端耗时 |
| `last_ttft_ms` | `DOUBLE PRECISION NULL` | 最近一次首字延迟 |
| `last_operator` | `VARCHAR(64) NULL` | 触发执行者（取执行关联任务创建人或调试人） |
| `last_task_id` | `BIGINT NULL` | 最近任务 ID |
| `last_failure_root` | `VARCHAR(256) NULL` | 最近失败归因/闸门摘要 |
| `last_gates_json` | `JSON NULL` | 契约四道闸门摘要 `{safety, behavior, facts, extras}` |
| `pass_rate_20` | `NUMERIC(5,4) NULL` | 近 20 次已判定正式执行通过率（`0..1`） |
| `pass_rate_50` | `NUMERIC(5,4) NULL` | 近 50 次已判定正式执行通过率（`0..1`） |
| `sample_count_20` | `INTEGER NOT NULL DEFAULT 0` | 近 20 次有效样本数 |
| `fail_streak` | `INTEGER NOT NULL DEFAULT 0` | 从最新向前连续 `pass_flag=false` 次数 |
| `flaky_score` | `NUMERIC(5,4) NULL` | 近 20 次通过/失败切换率 |
| `avg_latency_ms` | `DOUBLE PRECISION NULL` | 近 20 次平均耗时 |
| `coverage_30d` | `INTEGER NOT NULL DEFAULT 0` | 近 30 天正式执行次数 |
| `trend` | `JSON NULL` | 近 10 次序列 `["P","F",...]`（时间从旧到新） |
| `updated_at` | `TIMESTAMP NOT NULL` | 更新时间 |

- 唯一约束：`uq_case_exec_stat_scope(project_id, case_id, env_scope_key)`。
- 索引：`(project_id, env_scope_key, last_status, last_finished_at DESC)`、`(project_id, env_scope_key, pass_rate_20)`、`(project_id, env_scope_key, fail_streak DESC)`。

### 2.4 `case_field_definition`

| 列 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `BIGSERIAL PK` | 主键 |
| `project_id` | `BIGINT NOT NULL` | L3 隔离键 |
| `key` | `VARCHAR(40) NOT NULL` | 匹配 `^[a-z][a-z0-9_]{1,39}$` |
| `label` | `VARCHAR(80) NOT NULL` | 展示名称（Excel 导入导出表头映射键） |
| `field_type` | `VARCHAR(24) NOT NULL` | `TEXT`/`TEXTAREA`/`NUMBER`/`SELECT`/`MULTI_SELECT`/`DATE`/`DATETIME`/`USER`/`URL`/`BOOLEAN` |
| `options` | `JSON NULL` | 单选/多选选项数组 `[{value,label,color}]` |
| `required` | `BOOLEAN NOT NULL DEFAULT false` | 新建/编辑必填校验 |
| `default_value` | `JSON NULL` | 默认值 |
| `applies_to` | `VARCHAR(24) NOT NULL DEFAULT 'ALL'` | `ALL`/`SINGLE`/`STATIC_MULTI`/`DYNAMIC_MULTI` |
| `show_in_list` | `BOOLEAN NOT NULL DEFAULT false` | 是否默认加入列目录 |
| `sort_order` | `INTEGER NOT NULL DEFAULT 0` | 字段目录排序 |
| `is_system` | `BOOLEAN NOT NULL DEFAULT false` | 系统保留不可删除标记 |
| `created_by` / `updated_by` / `created_at` / `updated_at` / `deleted_at` | 审计与软删列 | 同上 |

- 部分唯一索引：`(project_id, key) WHERE deleted_at IS NULL`。单项目启用上限 `30` 个。

### 2.5 `case_saved_view` 与 `case_view_default`

- `case_saved_view`：`id`, `project_id`, `owner_user_id`（`PERSONAL` 必填，`TEAM` 为 `NULL`）, `scope`（`PERSONAL`/`TEAM`）, `name`, `description`, `config` JSONB, `created_by`, `updated_by`, `created_at`, `updated_at`, `deleted_at`。
  - 唯一索引：`uq_case_saved_view_name(project_id, COALESCE(owner_user_id, 0), scope, name) WHERE deleted_at IS NULL`。
- `case_view_default`：`id`, `project_id`, `user_id`, `view_id` FK (`ON DELETE CASCADE`), `updated_at`。
  - 唯一索引：`uq_case_view_default_user(project_id, user_id)`。

### 2.6 权限边界

- 沿用现有 `PermissionCode` 体系，确保存量角色无迁移断点：
  - `case:read`：查看分类、字段定义、执行态、个人与团队视图，以及管理**本人**的 `PERSONAL` 视图与个人默认视图。
  - `case:update`：创建/重命名/移动/删除分类、批量归类、管理自定义字段定义、创建/修改/删除 `TEAM` 团队视图。
  - 所有管理写操作统一记录 `SysAuditLog`。

---

## 3. 核心服务规则与并发安全

1. **执行态增量同步（`services/case_workbench/exec_stats.py`）**：
   - 在 `CaseExecutor`（`executor.py`）及调度超时收口（`scheduler.py`）将 `ExecutionRecord` 写入终态且提交前/同生命周期内触发同步。
   - **必须排除 `ExecutionSource.SANDBOX` 与 `pass_flag IS NULL`（如 `ABORTED`）**。
   - 在 PostgreSQL 下对 `(project_id, case_id, env_scope_key)` 申请 `pg_advisory_xact_lock`（锁键由两个 32 位整数组成），读取最新 50 条已判定正式执行重算指标，再以 `INSERT ... ON CONFLICT (project_id, case_id, env_scope_key) DO UPDATE` 幂等落库。
   - 所有调用点必须用 `try ... except Exception` 包裹（绝不捕获 `asyncio.CancelledError`），确保统计写入异常不阻塞主执行终态保存。
2. **分类移动与删除**：
   - 移动子树前校验目标不能为自身或当前节点后代，且移动后最大深度 `<= 5`；使用事务批量更新当前节点与后代的 `path`、`depth`。
   - 删除分类时若存在子分类或关联用例，强制要求显式迁移策略：`uncategorize`（归为未分类）、`move_parent`（迁至父分类）、`move_target`（迁至指定目标分类）。
3. **自定义字段白名单校验**：
   - 写入 `TestCase.custom_fields` 时仅允许已存在且未软删除的 `key`；按 `field_type` 强校验数值、布尔、选项值域、URL（仅限 `http/https`）、日期字符串格式；未识别 key 返回 `422 ValidationError`。

---

## 4. API 契约与 MCP 对齐

### 4.1 静态路由优先原则
`api/v1/router.py` 与 `api/v1/cases.py` 必须确保 `/cases/categories`、`/cases/fields`、`/cases/views`、`/cases/batch-categorize` 先于 `/cases/{case_id}` 注册，防止 FastAPI 将静态路径误解析为整数 `case_id`。

### 4.2 列表接口增量扩展（`GET /api/v1/cases`）
- 新增筛选参数：`category_id`、`include_descendants`（默认 `true`）、`uncategorized`、`case_tier`、`risk_level`、`exec_env_id`（`None` 或 `0` 查全正式环境汇总行，`>0` 查指定环境行）、`exec_status`（`PASS`/`FAIL`/`FLAKY`/`NEVER`）、`lucky_pass_only`、`custom_filters`（JSON 字符串白名单解析）。
- 新增排序参数：`sort_by`（`updated_at`/`code`/`priority`/`exec_status`/`pass_rate`/`fail_streak`/`last_finished_at`）、`sort_dir`（`asc`/`desc`）。
- 响应模型 `CaseOut` 增量扩展可选字段：`category_id`、`category_path`、`custom_fields`、`exec_stat`（嵌套 `CaseExecStatOut`），默认值为空/中性结构，**完全向后兼容既有客户端与测试**。

### 4.3 MCP 工具扩展（`mcp/tools/cases.py`）
- `search_cases` 透传可选筛选 `category_id`、`exec_status`、`case_tier`、`exec_env_id`；`_CASE_SUMMARY_FIELDS` 补充 `category_id`、`category_path` 与轻量化 `exec_stat` 摘要（仅当非空时返回）。
- `create_case` / `update_case` 支持可选 `category_id` 与 `custom_fields`，保持 `confirm_token` 两阶段校验不变。

---

## 5. 前端模块化重构规范

将 `frontend/src/views/CasesView.vue` 重构为 `frontend/src/views/cases/` 模块化架构，保持 `/cases` 路由、`CaseDetailView`、`CaseDebugWorkbench`、`TestCaseDrawer` 及流转审批链路零回归：

- `stores/caseWorkbench.ts` & `api/caseWorkbench.ts`：管理分类树、字段目录、保存视图、环境口径、多维筛选、列配置（显隐/固定/顺序）、分组、排序、布局（表格/卡片墙/列表+详情）、行密度、左侧目录树显隐与拖拽宽度、未保存脏状态检测与草稿恢复。
- 组件拆分：`CaseWorkbenchView.vue`、`CaseExplorerSidebar.vue`、`CaseWorkbenchToolbar.vue`、`CaseDataTable.vue`、`CaseCardWall.vue`、`CaseInspectorAside.vue`、`CaseFieldDrawer.vue`、`CaseSavedViewModal.vue`、`CaseCategoryModal.vue`。
- 视觉与响应规范：严格沿用 `frontend/src/style.css` 语义化样式；打开右侧检视面板或切换「列表+详情」时，在窄屏（`< 1380px`）自动收起左侧目录树并在工具栏展示 `☰ 目录` 快捷按钮；表格密度切换真实作用于单元格内边距。

---

## 6. Work Packages 拆解与验收门禁

- **`WP-01`**：ORM 模型、Alembic 迁移（`k6f7a8b9c0d1`）、`FORCE RLS` 策略注册
- **`WP-02`**：分类树、执行态读模型（含并发锁与回填脚本）、自定义字段与 Excel 扩展服务
- **`WP-03`**：FastAPI REST 接口与 Schema（分类 / 字段 / 视图 / `/cases` 扩展）
- **`WP-04`**：MCP 工具扩展与跨层契约测试
- **`WP-05`**：前端工作台模块化组件、Store、交互闭环与 Vitest 单元测试
- **`WP-06`**：演示数据集初始化与回填、权威架构文档对齐与低权限全量回归验证

**全量门禁要求**（使用低权限 `billingqa_app` 数据库连接串）：
- `backend`: `ruff check .`、`alembic current`、`pytest -q`、`pytest -q -m postgres_rls`
- `frontend`: `npm run typecheck`、`npm run test:unit`、`npm run build`
