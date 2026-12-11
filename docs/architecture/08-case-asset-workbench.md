---
doc_id: ARCH-010
title: 用例资产极简高自由度自定义工作台（Custom View / Facets / Exec Stat / Custom Fields）
status: Draft
version: 2.0.0
updated: 2026-12-09
scope: TestCase / CaseExecutionStat / CaseFieldDefinition / CaseSavedView / Extensible Facets & Search / Vue Workbench
---

# 08 · 用例资产自定义工作台（ARCH-010 v2.0）

本文档定义 **用例资产动态自定义工作台（`ARCH-010 v2.0`）** 的产品交互原则、极简高自由度数据模型、PostgreSQL `FORCE RLS` 安全隔离、可扩展列与搜索条件注册机制、按环境口径隔离的执行态读模型、REST/MCP 契约及 Vue 3 前端重构方案。

> 本版本替代 v1.0 中“硬编码四行控制台 + 重型多级 `case_category` 文件夹树 + 常驻右空白栏”的设计，彻底转向 **「日常运行态极简 + 视图设置全收敛 + 预览草稿闭环 + 扩展注册驱动」**。

---

## 1. 核心产品原则与交互闭环

### 1.1 用例资产页面定位
- **极简高信噪比摘要展示**：工作台主视图仅呈现快捷、干净的核心字段与执行画像（单行不叠罗汉，卡片不堆冗长段落），不做全字段重型展示。
- **点击行数据直达详情**：在「表格」或「卡片墙」布局下，**点击整行 / 卡片直接跳转至用例详情页** `/p/:projectCode/cases/:id`（`CaseDetailView`）；行首复选框与行末操作菜单各自拦截冒泡，不与点击跳详情冲突。
- **不破坏既有平台能力**：完整保留 `TestCaseDrawer` 创建/编辑、`CaseDetailView` 版本/Diff/回滚、`DEV ↔ QA` 跨团队流转（`approval_request`）、`QA_GOLDEN` 盲测隔离、上游基线 Diff、沙盒单条调试、批量执行与 Excel 导入导出。

### 1.2 三条铁律（运行态 vs 配置态严格分离）
1. **未配置时 → 使用系统默认配置**：用户尚未保存或选择任何自定义视图时，页面直接以干净的系统默认配置渲染（`TABLE` 表格 + `编号 / 名称 / 负责人 / 优先级 / 执行态 / 通过率 / 更新时间` 等核心列 + 舒适密度不分组 + 顶部搜索条 `关键词搜索 + 负责人` + 默认过滤规则为空 + 默认不展开左侧分类与标签导航），**日常界面上不露出任何布局/列/行高调参控件，且出厂不预制任何自定义字段、保存视图、业务域或团队**（干净出厂环境仅保留内置 Prompt、权限与角色；`--demo` 才注入演示数据集）。
2. **有配置时 → 直接按用户配置生效且配置工具全隐身**：用户一旦保存了个人/团队视图（或设了个人默认视图），进入页面立即按该视图保存的**布局、展示列字段与顺序、左侧分类/标签导航显隐与聚合维度、顶部搜索栏条件、默认过滤规则**渲染；视图切换器与所有调参控件**全部收起不可见**，页面只保留统一页头、`PageHeader` 业务按钮与极简搜索条。
3. **任何时候 → 点击右上 `⚙` 小按钮配置视图，且支持无损预览**：
   - 无论当前处于系统默认态还是已保存视图，点击页头右上角**唯一轻量的 `⚙`（视图设置）按钮**，右侧滑出 **「视图设置」抽屉**。
   - **抽屉内统一承载全部配置能力**（不向主界面泄漏按钮）：
     1. 切换 / 新建 / 删除 / 设为默认的保存视图选择器；
     2. 页面布局切换：`表格 (TABLE)` / `卡片墙 (CARD)` / `列表+详情分栏 (SPLIT)`；
     3. 顶部搜索栏定制：多选勾选主界面顶部露出哪些搜索/筛选控件（**未勾选的日常不显示**）；
     4. 视图默认过滤规则：动态增减条件规则（切到此视图自动过滤的数据切片）；
     5. 左侧「分类与标签」导航栏配置：开关左栏显隐、选择上半区按哪个自由维度动态聚合（如自定义业务字段 / 用例层级 / 执行态 / 优先级 / 负责人）、开关下半区 `#tags` 标签云；
     6. 行密度（紧凑 / 舒适 / 宽松）、分组依据、默认排序与展示列勾选/固定/排序（含自定义字段及字段定义管理入口）。
   - **预览与草稿保留闭环**：在抽屉中修改任意配置时，左侧主工作区**即时渲染预览效果**；点击抽屉顶部**「收起看效果」**或点击空白遮罩关闭抽屉时，**绝不丢弃未保存草稿**，抽屉收起供用户无遮挡查看全屏效果（页头标题旁轻量显示 `预览中（未保存）` 状态徽标且 `⚙` 图标出现提示圆点）；再次点开 `⚙`（或点击 `预览中` 徽标）完整保留草稿继续调整；点击**「保存并生效」**或**「另存为新视图」**后落库并清除草稿标记；只有显式点击**「放弃修改」**才回退至上次已保存状态（草稿同时按 `projectId:userId` 缓存于本地存储防误刷新丢失）。

### 1.3 三态布局渲染边界（彻底消灭错位空白）
- **`TABLE`（表格）** & **`CARD`（卡片墙）**：**占满右侧主工作区 100% 宽度，绝不常驻右侧空白检视栏**；点击行 / 卡片默认跳转 `CaseDetailView`。
- **`SPLIT`（列表+详情分栏）**：仅当视图明确配置为 `SPLIT` 时启用；左侧精简用例列表与右侧快捷详情面板**等高并排撑满容器**，点击左侧行切换右侧执行画像/闸门速览，并在右侧顶部提供「打开完整详情 →」直达 `CaseDetailView`。

---

## 2. 极简高自由度数据模型与 PostgreSQL `FORCE RLS`

**核心架构决策（去掉重型目录树）**：
- **不再建 `case_category` 多级目录树表，也不在 `test_case` 新增 `category_id` 外键列**，避免强迫团队在创建用例前先维护僵化的父子文件夹与删除迁移弹窗。
- **用例归类与自由度底座**：直接复用 `test_case` 既有 `tags`（JSON 多标签数组）与业务基础列，并在 `test_case` 上保留轻量可扩展字典 `custom_fields`（`JSONB`，PG 下带 `GIN jsonb_path_ops` 索引），供团队零改表自由新增“业务线 / 所属模块 / 上线批次”等扩展维度；所有新建的表均继承 `StrictProjectScopedMixin`，启用 PostgreSQL `ENABLE + FORCE ROW LEVEL SECURITY`。

```mermaid
erDiagram
    PROJECT ||--o{ TEST_CASE : owns
    TEST_CASE ||--o{ CASE_EXECUTION_STAT : summarizes
    PROJECT ||--o{ CASE_FIELD_DEFINITION : defines
    PROJECT ||--o{ CASE_SAVED_VIEW : owns
    SYS_USER ||--o{ CASE_SAVED_VIEW : creates
    CASE_SAVED_VIEW ||--o{ CASE_VIEW_DEFAULT : pinned_by
```

### 2.1 `test_case` 增量扩展
| 列 | 类型 | 说明 |
| :--- | :--- | :--- |
| `tags` | `JSON NULL`（**既有列**） | 多值业务标签数组，支持任意打标与左侧标签云切片筛选 |
| `custom_fields` | `JSONB NOT NULL DEFAULT '{}'`（ORM 侧兼容 JSON） | 团队自由定义扩展字段字典（key 来自 `case_field_definition`） |

- 索引：PostgreSQL 下 `GIN (custom_fields jsonb_path_ops)`（`ix_test_case_custom_fields_gin`）。
- 删除既有用例列：无；兼容全部既有测试与接口调用方。

### 2.2 `case_execution_stat`（按环境口径的执行态读模型）
维持按 `(project_id, case_id, env_scope_key)` 唯一约束（`env_scope_key = 0` 表示全正式环境汇总，正整数等于具体 `environment_id`）：
- 存储 `last_execution_id`、`last_status`、`last_pass_flag`、`last_lucky_pass`、`last_finished_at`、`last_latency_ms`、`last_ttft_ms`、`last_operator`、`last_task_id`、`last_failure_root`、`last_gates_json`、`pass_rate_20`、`pass_rate_50`、`sample_count_20`、`fail_streak`、`flaky_score`、`avg_latency_ms`、`coverage_30d`、`trend`、`updated_at`。
- 列表查询通过单次 `LEFT JOIN` 随页返回，绝不产生 N+1。

### 2.3 `case_field_definition`（可动态扩展的自定义字段目录）
- 列：`id`, `project_id`, `key`（`^[a-z][a-z0-9_]{1,39}$`）, `label`（≤ 80，项目内归一化唯一且禁止公式前缀/保留冲突）, `field_type`（10 种白名单类型）, `options`, `required`, `default_value`, `applies_to`, `show_in_list`, `sort_order`, `is_system`, 审计列与软删除列 `deleted_at`。
- 约束：部分唯一索引 `uq_case_field_definition_key(project_id, key) WHERE deleted_at IS NULL`；单项目启用上限 `30` 个；**创建自定义字段后可立即被视图设置选用为表格列、顶部搜索控件、视图默认规则及左侧动态分组维度**。

### 2.4 `case_saved_view` & `case_view_default`（视图配置协议 `v2`）
- `case_saved_view`：`id`, `project_id`, `owner_user_id`（`PERSONAL` 必填、`TEAM` 为 `NULL` + CHECK 约束 `ck_case_saved_view_scope_owner`）, `scope`, `name`, `description`, `config`（`JSON` 字典，≤ 64KB）, 审计与软删除列。
- `case_view_default`：`id`, `project_id`, `user_id`, `view_id`（FK `ON DELETE CASCADE`）, `updated_at`，唯一约束 `uq_case_view_default_user(project_id, user_id)`。
- **`config` JSON 契约（可扩展 schema，缺省字段安全回退系统默认）**：
  ```json
  {
    "schema_version": 2,
    "layout": "TABLE",
    "density": "COMFORTABLE",
    "groupBy": "",
    "sortBy": "code",
    "sortDir": "asc",
    "explorer": {
      "visible": false,
      "facetField": "case_tier",
      "showTags": true
    },
    "searchFields": ["keyword"],
    "presetRules": [],
    "columns": [
      { "key": "code", "visible": true, "pinned": true },
      { "key": "name", "visible": true, "pinned": false }
    ]
  }
  ```

### 2.5 权限边界
- `case:read`：查看用例资产、执行态、字段目录、聚合分组、个人与团队视图，以及管理**本人**的 `PERSONAL` 视图与个人默认视图。
- `case:update`：批量改字段/打标签、管理项目自定义字段定义（`case_field_definition`）、创建/修改/删除 `TEAM` 团队视图。
- 所有写操作统一记录 `SysAuditLog`。

---

## 3. 核心服务规则与可扩展机制

1. **声明式可扩展注册表（支持后续无痛扩展筛选条件与列）**：
   - 前端维护声明式注册目录（`CaseFieldCatalog` / `CaseFilterCatalog`），系统基础字段、执行态字段与后端下发的 `case_field_definition` 动态合并为同一套描述符（包含 `key`, `label`, `valueType`, `filterControl`, `supportsGrouping`, `supportsSorting`, `supportsFacet`, `supportsColumn`）。
   - 后续新增内置列、自定义字段类型或筛选条件时，只需在注册目录与后端 `_apply_case_workbench_filters` / `_FACET_EXTRACTORS` 中追加声明，**自动同时生效于表格列、卡片、顶部搜索栏定制、视图默认过滤规则与左侧聚合导航，无需改动布局与抽屉骨架**。
2. **执行态增量同步（`services/case_workbench/exec_stats.py`）**：
   - 触发路径：`CaseExecutor` 终态写库、调度超时收口、`api/v1/tasks.py:_purge_task_executions`、保留期清理 `cleanup.py`、调试超时收口。
   - **严格排除 `ExecutionSource.SANDBOX`、`ExecutionStatus.ABORTED` 与 `pass_flag IS NULL`**。
   - PostgreSQL 下按 `(project_id, case_id, env_scope_key)` 使用 `pg_advisory_xact_lock` + `INSERT ... ON CONFLICT DO UPDATE` 幂等落库；异常只捕获 `Exception`（绝不吞 `asyncio.CancelledError`），任务删除主事务提交后以独立短事务 100/批刷新统计。
3. **自定义字段白名单与安全校验**：
   - 启用定义优先于同 key 已软删定义；`default_custom_fields()` 跳过已软删字段；写入强制校验类型、选项、`http/https` URL 与必填规则；字段 label 归一化唯一且拒绝与内置列/key 重名及公式前缀（`= + - @ \t \r`），Excel 表头统一走字符串转义写出。
   - 30 上限检查在 PG 下使用项目级 `pg_advisory_xact_lock` 串行化并捕获 `IntegrityError -> 409`。

---

## 4. API 契约与 MCP 对齐

### 4.1 静态路由优先原则
`api/v1/router.py` 中 `case_workbench.router` 必须在 `cases.router` 之前注册，确保 `/cases/facets`、`/cases/fields*`、`/cases/views*`、`/cases/batch-fields` 先于 `/cases/{case_id}` 匹配。

### 4.2 工作台支撑接口
- `GET /api/v1/cases/facets`（`facet_field` 可选参数）：一次性聚合返回全项目未删除用例在指定左侧维度（如 `case_tier`、`status`、`priority`、`exec_status`、`owner`、`custom:<key>`）的分组计数，以及全项目 `tags` 标签聚合统计 `[{ tag, count }]`，供左侧「分类与标签」导航栏使用。
- `GET/POST/PUT/DELETE /api/v1/cases/fields*`：自定义字段定义管理（30 上限、`updateField`、`409/422` 语义）。
- `GET/POST/PUT/DELETE /api/v1/cases/views*` & `views/{id}/copy` & `views/{id}/export` & `views/import` & `views/default`：个人/团队视图与个人默认视图管理（支持 `config v2` 校验；`PUT /views/{id}` 修改 scope 需 `allow_scope_change: true` 否则 `409`；唯一冲突统一 `409`）。
- `POST /api/v1/cases/batch-fields`（`case:update`）：对勾选用例批量追加/替换 `tags` 或批量设置指定 `custom_fields` 键值（替代原先批量归类操作）。

### 4.3 列表、导出与批量删除（统一口径）
- `GET /api/v1/cases` & `GET /api/v1/cases/export` & `POST /api/v1/cases/batch-delete` 共用 `_apply_case_workbench_filters()`：
  - 支持 `keyword`, `case_type`, `status`, `tag`, `owner`, `environment_id`, `grading_mode`, `review_status`, `case_tier`, `risk_level`, `exec_env_id`, `exec_status`, `lucky_pass_only`, `custom_filters`（含 JSONB `@>` 多选过滤）及空值筛选（如特定字段未填写）。
  - `batch-delete` 强制检验至少有一条有效 SQL 过滤条件（阻止 `exec_env_id=0` / `custom_filters="{}"` / 纯空白参数退化为全库删除）并使用单条 `UPDATE ... WHERE id IN (SELECT ...)` 原子执行。
- `GET /api/v1/cases/trash`（`case:delete`）分页列出软删除用例；`POST /api/v1/cases/{id}/restore`（`case:delete`）与 `POST /api/v1/cases/batch-restore`（`case:delete`，按 ID 最多 1000 条，或 `select_all=true` + `keyword` 恢复全部筛选结果）清除 `deleted_at` 并还原删除前状态；历史数据没有 `deleted_from_status` 时按 `ACTIVE` 兜底。
  - 用例编号在软删期间仍被 `uq_test_case_project_code` 占用，恢复不会与现有用例冲突；导入遇到“编号被已删除用例占用”时引导到回收站恢复。
  - 批量恢复逐条写入 `case:restore` 审计，并写一条 `case:batch_restore` 汇总审计；不存在、未删除或跨项目的 ID 进入 `missing`，不会被静默恢复。
  - `select_all` 必须带项目上下文；前端传 `expected_count`，后端匹配数量不一致返回 `409`；超过 500 条需 `confirm_all=true`。
  - 回收站前端提供「全选」：勾选即选中当前筛选下的全部软删除用例（跨分页），也支持逐条勾选；输入框未应用筛选时禁止全选/批量恢复；分页复用工作台同一 `PaginationBar`（含每页条数、跳页与统计口径）。

### 4.4 MCP 工具对齐（`mcp/tools/cases.py`）
- `search_cases` 透传筛选参数并返回精简 `custom_fields` 摘要与轻量化 `exec_stat`。
- `manage_case`（`create`/`update`）支持可选 `tags` 与 `custom_fields`，保持原有 `confirm_token` 治理流程不变。

---

## 5. 前端模块化架构规范（`frontend/src/views/cases/`）

将 [CasesView.vue](file:///d:/project/batch_test/frontend/src/views/CasesView.vue) 作为极简工作台入口，拆分清晰职责模块：

1. **`stores/caseWorkbench.ts` & `utils/caseWorkbench.ts`**：
   - 管理视图目录、系统默认视图与用户视图解析（规则 1/2）、**草稿与预览状态机（`draftConfig` / `draftDirty`）**、按 `projectId:userId` 隔离的持久化配置与草稿恢复、声明式可扩展列/搜索字段注册目录、异步请求代际防竞态、统一 `toCaseListQuery` 构造器（与列表/全选/导出严格同口径）。
2. **`CaseWorkbenchView.vue`**：
   - 单层 `PageHeader`（含轻量当前视图与 `预览中` 徽标 + 右上唯一 `⚙` 设置按钮 + 业务动作菜单）；
   - 按 `effectiveView.explorer.visible` 条件渲染 `CaseExplorerSidebar`；
   - 按 `effectiveView.searchFields` 与 `presetRules` 动态渲染极简 `CaseRuntimeSearchBar`；**系统默认视图只露出关键词搜索**，关键词走后端 `ILIKE` 模糊匹配编号/名称/描述/负责人/标签，支持 `;` / `；` 分隔多个关键词（命中任一即匹配），placeholder 同步提示可检索字段与分隔符；
   - 列表底部分页统一复用 `PaginationBar`（页码滑窗、每页条数、跳页），与任务/用户/审计等页面保持同一视觉规范；
   - 行内只保留「调试」主按钮，「更多」仅保留编辑、复制、删除三项；流转、黄金集、评审、冻结、导出等其余动作统一由 `CaseDetailView` 的「更多操作」承载，避免列表行菜单冗长；
   - 仅在勾选行时浮出批量操作栏（批量打标/设字段、批量执行、批量删除）；
   - 顶部提供「回收站」入口（`case:delete`），支持按编号/名称/负责人搜索、分页查看软删除用例，支持单条恢复与「全选」跨分页批量恢复；导入预览命中“编号被已删除用例占用”时提供直达回收站的按钮；
   - 按 `effectiveView.layout` 切换 `CaseDataTable`（单行极简摘要 + 行点击跳转 `CaseDetailView`）、`CaseCardWall`（卡片点击跳转 `CaseDetailView`）或 `CaseSplitView`（左右等高并排 + 内嵌快捷画像）。
3. **`CaseViewSettingsDrawer.vue`**：
   - 收纳**全部**视图切换与自定义配置能力（视图切换/新建/删除/设默认 + 布局 + 顶部搜索条件勾选 + 视图默认过滤规则 + 左侧分类与标签显隐及聚合维度 + 行密度/分组/排序 + 列显隐/固定/排序 + 管理自定义字段入口）；
   - 明确区分「收起看效果（保留草稿预览）」、「放弃修改」、「保存并生效」、「另存为新视图」。
4. **配套复用与集成**：
   - `CaseExplorerSidebar.vue`（左栏动态维度计数 + 标签云筛选，**不单独在页面放显隐开关按钮**）、`CaseFieldDrawer.vue`（自定义字段 CRUD）、`TestCaseDrawer.vue`（创建/编辑 `tags` 与 `custom_fields`）。
   - 交互预览稿参考：artifacts 目录 `case_asset_workbench_v6.html`。

---

## 6. Work Packages 拆解与验收门禁

针对当前 `feat/arch010-case-asset-workbench` 分支的既有成果，按“保留并精简后端高价值基座 + 彻底重构前端视图层”推进：

- **`WP-01`（模型与迁移精简对齐）**：从 `k6f7a8b9c0d1` 移除 `case_category` 表与 `test_case.category_id`（合入 `master` 前清理干净，保持 4 张新表 `ENABLE + FORCE RLS` 与 `test_case.custom_fields` GIN 索引），同步更新 `backfill` 与种子数据。
- **`WP-02`（后端契约对齐）**：移除 `categories` 与 `batch-categorize`，新增 `GET /cases/facets`（左栏全项目动态维度与标签计数）及 `POST /cases/batch-fields`（批量标签/自定义字段）；升级 `CaseSavedView` schema 兼容 `v2` 视图配置（`explorer`、`searchFields`、`presetRules`）；同步清理 MCP 与测试。
- **`WP-03`（Store、注册表与预览草稿状态机）**：按 `v6` + `v2.0` 文档重构 `stores/caseWorkbench.ts`、`utils/caseWorkbench.ts` 与 `api/caseWorkbench.ts`，实现声明式可扩展列/筛选项注册、未配置走默认、有配置即生效、关闭抽屉保留草稿预览、显式保存/放弃。
- **`WP-04`（前端工作台与设置抽屉彻底重写）**：重写 `CaseWorkbenchView.vue`、`CaseExplorerSidebar.vue`、`CaseDataTable.vue`、`CaseCardWall.vue`、`CaseSplitView.vue`、`CaseViewSettingsDrawer.vue`，消除旧版冗余工具栏与双页头，落实**极简行内容 + 点击跳转 `CaseDetailView` + 等高 `SPLIT` 分栏**。
- **`WP-05`（全量门禁与四方验证）**：补齐后端 facets / v2 视图 / RLS 与前端 Store + 组件交互测试（覆盖 3 条核心原则、收起保留草稿、动态搜索栏渲染、行点击跳详情、分栏等高）；在低权限账号 `agenteval_app` 下跑绿全部门禁：
  - `backend`: `ruff check .`、`alembic downgrade j5e6f7a8b9c0 && alembic upgrade head`、`pytest -q`、`pytest -q -m postgres_rls`
  - `frontend`: `npm run typecheck`、`npm run test:unit`、`npm run build`
