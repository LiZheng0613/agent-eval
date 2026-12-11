# 用例回收站功能审查报告

- 审查日期：2026-12-11
- 审查对象：工作区未提交变更（用例软删除、回收站、单条/批量恢复）
- 审查范围：后端接口与数据一致性、前端交互、权限与租户隔离、审计、测试覆盖
- 审查方式：静态代码审查 + 运行态验证 + 全量测试
- 审查结论：**主链路可用，但正式使用前建议先修复 3 个高优先级问题**（全选关键词错位、恢复后状态丢失、批量全选缺少服务端保护），并补齐引用校验与测试覆盖。

---

## 1. 结论摘要

回收站功能已经具备完整的“删除 → 列表 → 单条恢复 → 批量恢复 → 跨分页全选”闭环，分页已复用工作台 `PaginationBar`，导入冲突也能跳转到回收站。

当前主要风险集中在三类：

1. **全选恢复可能恢复超出用户确认范围的数据**：前端全选使用“已加载列表的关键词”，但批量恢复请求使用“输入框当前文本”；两者不一致时会恢复错误集合。
2. **恢复后状态不可逆地变成 `ACTIVE`**：删除时没有保存原状态，`DRAFT` / `DISABLED` 用例恢复后会被错误启用。
3. **`select_all` 缺少服务端保护**：没有项目上下文强制校验、没有 dry-run/规模阈值，审计也没有记录筛选条件。

此外，恢复没有重新校验环境、模板、模型等引用；回收站没有永久删除/保留期；前端回收站缺少自动化测试。

### 1.1 已验证正常的部分

- 软删除后，普通列表、详情、facets、导出均不再返回该用例。
- 回收站只列出 `deleted_at IS NOT NULL` 的用例，按删除时间倒序，关键词过滤与分页正常。
- 单条恢复会清除 `deleted_at`、返回 `CaseOut`、写入 `case:restore` 审计。
- 批量恢复支持 ID 列表与“全部筛选结果”两种模式；ID 模式下未删除/不存在/跨项目 ID 进入 `missing`。
- 批量恢复在同一事务内分块更新，任一步失败会整体回滚，不会出现半批恢复。
- 恢复后会刷新 Prompt 模板引用计数；删除期间模板引用计数会正确排除已删除用例。
- 前端回收站分页已复用工作台 `PaginationBar`，支持每页 20/50/100、总数与跳页。
- 前端「全选」可以跨分页选中当前筛选全部结果，不再局限于当前页。
- 删除确认文案、导入冲突文案已提示可到回收站恢复。

### 1.2 审查限制

- R-01 为静态推演，未执行“清空关键词后全选恢复”的破坏性复现，避免误恢复大量数据。
- 后端全量 pytest 在已有开发服务与 1,482 条回收站数据的共享库上执行，环境并非完全隔离；失败项需结合 2.1 区分“功能回归”与“环境/数据污染”。
- 前端 E2E 未执行（依赖 Edge、Mock LLM/目标系统，且会写业务数据）。
- 本次未做数据库级故障注入、RLS bypass 注入或并发压测。
- 审查期间工作区存在与本功能无关的未提交改动（如 `auth.py` / `tokens.py` / `onboarding.ts` / `MyMcpTokensModal.vue` 的令牌权限目录相关变更），本报告未审查、未修改这些文件。

---

## 2. 测试执行结果

> 测试环境：Windows；后端 Python 3.14 + PostgreSQL 17.6 + Redis；前端 Node/Vite；运行中的本地服务包括 API `8000`、Mock LLM `8001`、Mock 目标系统 `8002`、Mock 取数 `8003`、前端 `5173`。数据库为共享开发库，审查时回收站已有约 1,482 条历史软删除数据，未做清库。
>
> 说明：以下为本次审查实际执行结果；后端全量 pytest 结果见本节末尾（如仍在执行会单独标注）。

| 测试项 | 命令 | 结果 |
|---|---|---|
| 后端功能测试（回收站） | `python -m pytest tests/test_case_batch_delete.py -q` | **6 passed** |
| 后端全量测试 | `python -m pytest -q` | **见 2.1** |
| 后端 Ruff（项目标准） | `python -m ruff check agent_eval scripts` | **All checks passed** |
| 后端 Ruff（本功能相关文件） | `python -m ruff check agent_eval/api/v1/cases.py agent_eval/schemas/case.py tests/test_case_batch_delete.py` | **All checks passed** |
| 后端 Ruff（含全部 tests） | `python -m ruff check agent_eval scripts tests` | 1 个既有 `RUF010`（`tests/test_r2_wp02_deploy_hardening.py:387`，与本功能无关） |
| 前端单元测试（Node） | `npm run test:unit`（Node 部分） | **69 passed** |
| 前端单元测试（Vitest） | `npm run test:unit`（Vitest 部分） | **76 passed / 14 files** |
| 前端类型检查 | `npm run typecheck` | **通过** |
| 前端生产构建 | `npm run build` | **通过**（vite build 成功） |
| REST API 冒烟 | `python scripts/api_smoke.py` | **失败于环境列表**：`KeyError: 'total'`；脚本未发送 `X-Project-Id`，本地 `.env` 也未设置 `DEFAULT_PROJECT_CODE`，与回收站功能无关 |
| MCP 全量自测 | `python scripts/mcp_selftest.py` | 未执行（写业务数据，依赖 Mock LLM/目标系统与 OpenCode serve 环境） |
| 前端 E2E | `npm run test:e2e` | 未执行（依赖 Edge + Mock LLM/目标系统，且会写业务数据；本次以单元/集成/构建为主） |

### 2.1 后端全量 pytest

命令：`python -m pytest -q`

结果：**14 failed, 1655 passed, 3 skipped, 98 warnings in 530.08s (0:08:50)**

失败分布：

| 测试文件 | 数量 | 典型原因 | 与回收站关系 |
|---|---:|---|---|
| `tests/test_api.py` | 11 | `DEMO-SINGLE-001` 不在 `/cases?page_size=200` 返回结果中，`next(...)` 抛 `StopIteration`；`test_execution_pass_rate_window` 断言 `0 >= 1` | **无关但受数据量影响**：共享库活跃用例已有 219 条，超过测试请求的 200 条；种子用例被挤出第一页 |
| `tests/test_case_excel_api_io.py` | 1 | 导出表头比 `EXCEL_COLUMNS` 多 3 列 | 无关：经数据库核对，共享库存在 3 个活跃自定义字段（`domain` / `test` / `rep`） |
| `tests/test_r2_wp03_queue_hardening.py` | 1 | 任务行锁并发时序 | 无关：并发/环境时序 |
| `tests/test_worker_claim_and_drain.py` | 1 | QPS 限速时序 | 无关：并发/环境时序 |

关键结论：

- **本次新增的回收站测试 `tests/test_case_batch_delete.py` 6 条全部通过**，未出现在失败列表。
- 11 条 `test_api.py` 失败的直接原因是测试请求 `/cases?page_size=200` 后在第一页找不到 `DEMO-SINGLE-001`。经数据库核对，该用例仍为 `ACTIVE`、`deleted_at IS NULL`；问题在于共享开发库已有 219 条活跃用例，种子用例被挤出第一页。这是共享库数据量导致的测试非幂等，不是回收站接口本身的逻辑错误。
- Excel 导出失败源于共享库中的自定义字段定义，与本次功能无关。
- 队列/QPS 失败属于并发时序测试，在同时运行开发 API/Worker 的环境下容易抖动。
- 因此，**本次全量 pytest 不能判定为“全绿”**；需要停止开发 Worker、使用独立空库/独立 Redis 后复跑，才能得到可用于发布门禁的结论。

> 说明：以上全量 pytest 是**高优先级修复前**的基线结果。修复后已重新执行回收站专项、用例流转与工作台关联回归（见第 9 节），未再重复执行共享库全量（库内数据仍非隔离）。

---

## 3. 功能逻辑梳理

### 3.1 状态机

| 当前状态 | 操作 | 结果 |
|---|---|---|
| 未删除（`deleted_at IS NULL`） | 单条删除 | `deleted_at=now`、`status=DISABLED`、写 `case:delete` 审计 |
| 未删除 | 批量删除 | 同上，写一条 `case:batch_delete` 汇总审计 |
| 已删除 | 单条恢复 | `deleted_at=NULL`、`status=ACTIVE`、写 `case:restore` 审计 |
| 已删除 | 批量恢复（ID） | 清除 `deleted_at`、`status=ACTIVE`，逐条写 `case:restore` |
| 已删除 | 批量恢复（`select_all`） | 按 `keyword` 匹配全部已删除用例，分块恢复 |
| 未删除 | 再次恢复 | 单条返回 `409`；批量进入 `missing` |
| 已删除 | 再次删除 | 单条 `404`；批量进入 `missing` |

### 3.2 接口与权限

| 接口 | 方法 | 权限 | 说明 |
|---|---|---|---|
| `/api/v1/cases/trash` | GET | `case:delete` | 分页列出软删除用例，支持 `keyword` |
| `/api/v1/cases/{id}/restore` | POST | `case:delete` | 单条恢复，返回 `CaseOut` |
| `/api/v1/cases/batch-restore` | POST | `case:delete` | 按 `ids`（≤1000）或 `select_all + keyword` 批量恢复 |

关键数据约束：

- `uq_test_case_project_code(project_id, code)` 不排除软删除行，因此删除期间编号仍被占用。
- 恢复不会与新建用例冲突，前提是唯一索引保持“包含已删除行”的语义。
- `execution_record.case_id` 为 `ON DELETE CASCADE`，所以只能软删除，不能物理删除。
- 删除/恢复都会调用 `refresh_template_refs`，模板引用计数会同步增减。

### 3.3 前端交互

- 顶部「回收站」入口仅对 `case:delete` 可见。
- 回收站弹窗支持关键词搜索、分页、每页条数持久化（`cases.trashPageSize`）。
- 「全选」= 选中当前筛选下的全部结果（跨分页），逐行取消会退回本页显式选择。
- 批量恢复前二次确认，成功后刷新主列表、facets 与回收站。
- 导入预览命中“编号被已删除用例占用”时出现「去回收站恢复编号」。

### 3.4 逻辑正确性判断

| 逻辑规则 | 判断 | 说明 |
|---|---|---|
| 删除后普通列表/详情/导出不可见 | ✅ | 统一过滤 `deleted_at IS NULL` |
| 删除期间编号不被复用 | ✅ | 数据库唯一索引包含已删除行 |
| 回收站只显示已删除行 | ✅ | `deleted_at IS NOT NULL` |
| 回收站分页与工作台同口径 | ✅ | 复用 `PaginationBar` 与 `cases.trashPageSize` |
| 单条恢复清除删除态 | ✅ | `deleted_at=None` |
| 恢复幂等性 | ⚠️ | 单条 409、批量 missing，语义不一致但可接受 |
| 恢复原始状态 | ❌ | 固定 ACTIVE，丢失 DRAFT/DISABLED |
| 恢复后引用有效性 | ❌ | 未重新校验环境/模板/模型 |
| 全选数量与实际恢复数量一致 | ❌ | 关键词输入与应用时点可能错位（R-01） |
| 全选后逐行取消语义 | ❌ | 退化为本页选择（R-05） |
| 批量恢复原子性 | ✅ | 同一事务分块 UPDATE |
| 批量恢复审计完整性 | ⚠️ | 有逐条审计，无批次摘要/筛选条件 |
| 租户隔离 | ⚠️ | 正常 RLS 下有效；缺少显式项目条件双保险 |
| 权限控制 | ⚠️ | 复用 `case:delete`；导入 CTA 未门控 |
| 测试覆盖 | ❌ | 前端无回收站测试，后端缺关键边界测试 |

---

## 4. 发现清单

| ID | 级别 | 问题 | 位置 |
|---|---|---|---|
| R-01 | **高** | 全选恢复使用“未应用”的关键词，可能恢复错误集合 | `frontend/src/views/cases/CaseWorkbenchView.vue` 1279-1283、2109-2115 |
| R-02 | **高** | 恢复后状态固定为 `ACTIVE`，删除前状态丢失 | `backend/agent_eval/api/v1/cases.py` 2225-2226、2274-2276 |
| R-03 | **高/中** | `select_all` 缺少项目上下文强制、规模阈值与 dry-run | `backend/agent_eval/api/v1/cases.py` 1884-1899 |
| R-04 | **中** | 恢复未重新校验环境/模板/模型引用与工作流闸门 | `backend/agent_eval/api/v1/cases.py` 2273-2293、1878-1952 |
| R-05 | **中** | 全选后取消单行会静默退化为“本页选择” | `frontend/src/views/cases/CaseWorkbenchView.vue` 1230-1238 |
| R-06 | **中** | 没有永久删除/保留期，回收站与编号永久占用无出口 | 产品设计缺口 |
| R-07 | **中** | 导入冲突 CTA 未按恢复权限门控，且不预填冲突编号 | `frontend/src/views/cases/CaseWorkbenchView.vue` 885-892、2000 附近 |
| R-08 | **中** | 批量恢复只有逐条审计，缺少批次摘要与筛选条件 | `backend/agent_eval/api/v1/cases.py` 1935-1950 |
| R-09 | **中** | 回收站缺少前端自动化测试；后端测试未覆盖审计/权限/隔离/状态 | `backend/tests/test_case_batch_delete.py` |
| R-10 | 低 | 单条恢复无行锁，并发恢复可能重复成功并重复审计 | `backend/agent_eval/api/v1/cases.py` 2269-2293 |
| R-11 | 低 | 恢复不产生版本/修订记录 | `backend/agent_eval/api/v1/cases.py` 2273-2293 |
| R-12 | 低 | 导入冲突 CTA 打开回收站但不预填编号 | `frontend/src/views/cases/CaseWorkbenchView.vue` |
| R-13 | 低 | MCP `manage_case` 未暴露回收站/恢复动作 | `backend/agent_eval/mcp/tools/cases.py` |
| R-14 | 低 | 部分选中没有 indeterminate 状态 | `frontend/src/views/cases/CaseWorkbenchView.vue` 2122-2136 |
| R-15 | 低 | `ids` 与 `select_all` 同时提供时静默忽略 `ids` | `backend/agent_eval/schemas/case.py` 715-734 |
| R-16 | 低 | 回收站列表只校验 `case:delete`，自定义角色可能越权读或无法读 | 权限设计 |
| R-17 | 低 | 回收站列表加载完整 `CaseOut` 与执行统计，数据量大时偏重 | `backend/agent_eval/api/v1/cases.py` 882-899 |
| R-18 | 低 | `case:restore` 审计动作缺少 UI 标签/筛选映射 | 审计展示 |

---

## 5. 重点问题详情

### R-01 全选恢复使用“未应用”的关键词（高）

**位置**

- 列表加载：`loadTrash()` 使用 `trashKeyword.value`（`CaseWorkbenchView.vue` 1166-1177）
- 搜索触发：只在回车或点击「搜索」时重新加载（2109-2115）
- 全选恢复：`batchRestoreCases()` 直接使用 `trashKeyword.value` 发送 `select_all + keyword`（1279-1283）

**问题**

`trashKeyword` 是输入框的双向绑定值，而列表的 `trashTotal` 是“上一次已应用筛选”的结果。两者可能不一致。

**复现路径（静态推演，未执行破坏性操作）**

1. 在回收站搜索 `DEMO` 并回车，列表显示 5 条。
2. 清空输入框，但**不按回车、不点搜索**。
3. 勾选「全选」：界面显示“已选 5 条”。
4. 点击「恢复选中（5）」：前端发送 `{ select_all: true, keyword: undefined }`。
5. 后端按“无关键词”匹配，恢复项目内全部已删除用例（演示环境为 1,482 条）。

**影响**

用户确认恢复 5 条，实际恢复可能远大于 5 条，属于不可预期的批量数据变更。

**建议**

- 引入 `appliedKeyword`（最后一次成功加载列表时使用的关键词），全选与恢复都使用它；或
- 输入框与已应用筛选不一致时禁用「全选/批量恢复」，强制先搜索；或
- 改为按“已加载结果的 ID 快照”恢复，而不是按关键词二次查询。

---

### R-02 恢复后状态固定为 ACTIVE（高）

**位置**

- 删除：`delete_case` 设置 `status="DISABLED"`（2225-2226）
- 批量删除：`batch_delete_cases` 同样设置 `status="DISABLED"`（1977-1981）
- 恢复：单条与批量都设置 `status="ACTIVE"`（2274-2276、1882）

**问题**

删除时没有保存原状态。一个删除前是 `DRAFT` 或 `DISABLED` 的用例，恢复后会被直接启用为 `ACTIVE`。

**影响**

- `DRAFT` 用例可能绕过草稿/评审流程直接进入可执行状态。
- 原本 `DISABLED` 的用例被误启用，可能进入批量任务或统计口径。
- 前端提示“状态置为 ACTIVE”虽然透明，但不符合“恢复原状”的直觉。

**建议**

- 新增 `deleted_from_status` 字段，在删除时保存，恢复时还原；或
- 删除时不再覆盖 `status`，仅用 `deleted_at` 表示删除态，恢复时只清除 `deleted_at`；或
- 恢复时按 `review_status` 推导（例如未评审恢复为 `DRAFT`），并明确产品口径。

---

### R-03 `select_all` 缺少服务端保护（高/中）

**位置**

- `batch_restore_cases`（1884-1899）
- `current_project_id()` 为空时不会追加项目条件（1884-1887）

**问题**

1. `select_all=true` 没有 `dry_run`、没有最大规模阈值、没有服务端二次确认。
2. 项目过滤仅在 `project_id is not None` 时追加，完全依赖 PG RLS；一旦 RLS 被 bypass、上下文异常或测试默认项目缺失，可能跨项目恢复。
3. 审计 detail 没有记录 `keyword`、匹配数量等筛选信息。

**影响**

- 平台管理员/PAT/异常上下文下存在跨项目批量恢复风险。
- 一个请求可恢复整个项目回收站（演示环境 1,482 条），事务内要写 1,482 条审计，规模大时耗时与锁压力明显。
- 事后审计无法直接还原“这次 select_all 用了什么筛选”。

**建议**

- `select_all` 必须要求 `current_project_id()` 非空；无项目上下文时鉴权层返回 `400`，端点内再以 `422` 双保险。
- 增加 `dry_run` 或 `matched_count` 预览；超过阈值要求显式 `confirm_all=true`。
- 前端可传 `expected_count`，后端在 `matched != expected_count` 时拒绝或返回预览，避免“确认 5 条、实际 1,482 条”的 TOCTOU。
- 审计增加一条批次摘要（`case:batch_restore`，含 `keyword`、`restored`、`matched`、`operator`）。

---

### R-04 恢复未重新校验引用与工作流闸门（中）

**位置**

- `restore_case`（2273-2293）
- `batch_restore_cases`（1878-1952）

**问题**

创建/编辑/导入会执行 `_validate_references`、`_validate_strategy`、`ensure_review_gate`，但恢复没有。

**影响**

用例在回收站期间，其引用的环境、Prompt 模板、模型或数据能力可能被删除、停用或改为不可访问。恢复后用例直接变为 `ACTIVE`，可能出现：

- 执行时引用失效（环境/模板为空或不可用）；
- `judge_model_ids` 指向已删除模型（JSON 字段无外键约束）；
- `APPROVED + ANSWER_CONTRACT` 用例绕过 Must 事实闸门（如果期间数据被人工改动）。

**建议**

- 恢复前复用 `_validate_references` / `_validate_strategy` / `ensure_review_gate`；不通过则拒绝恢复或恢复为 `DISABLED` 并返回警告。
- 对批量恢复，先做一次只读预检，返回问题清单，再执行。

---

### R-05 全选后取消单行退化为“本页选择”（中）

**位置**

`toggleTrashItem`（1230-1238）

**问题**

全选 1,482 条后取消任意一行，`trashSelectAll` 被置为 `false`，`trashSelectedIds` 变成“当前页 20 条减去该行”= 19 条。用户可能以为变成“全部减去 1 条”（1,481 条）。

**影响**

批量恢复数量从 1,482 骤降到 19，用户可能恢复远少于预期，或误以为已排除某条。

**建议**

- 全选模式下禁止逐行取消；或
- 引入排除集 `exclude_ids`，恢复语义为“全部匹配 - 排除项”；或
- 取消单行时弹出提示“已退出全选，仅保留本页选择”。

---

### R-06 没有永久删除/保留期（中）

**问题**

回收站只增不减，没有 TTL、清理任务或“彻底删除”入口。演示环境已经积累 1,482 条软删除用例。

**影响**

- 用例编号永久占用，用户如果不想恢复旧用例，无法释放编号。
- 数据库与索引持续膨胀，回收站列表和 `select_all` 越来越重。
- 与原始问题“编号被已删除用例占用”只解决了“恢复”路径，没有解决“放弃旧用例”路径。

**补充语义**

当前唯一的“释放编号”路径是恢复旧用例；恢复后再次导入同编号（默认 `on_conflict=upsert`）会**更新恢复的旧用例**，而不是新建一条用例。由于编号创建后不可改，这符合现有契约，但导入提示最好明确“恢复后复用会覆盖旧用例内容”，避免用户误以为会生成新用例。

**建议**

- 提供管理员“彻底删除”能力（需二次确认、写审计），或
- 增加保留期与定期清理任务（例如 30/90 天），并明确编号释放策略。

---

### R-07 导入冲突 CTA 未按权限门控（中）

**位置**

- `importHasDeletedCodeConflict`（885-892）
- 导入弹窗底部按钮（约 2000 行）
- 回收站入口 `canRestoreCase` 基于 `case:delete`

**问题**

只要预览中出现“已删除的历史用例占用”，按钮就会出现；但打开回收站需要 `case:delete`。自定义角色只有 `case:import` 而没有 `case:delete` 时，点击按钮会收到 403。

另外，打开回收站时关键词被重置为空，用户还要手动输入冲突编号。

**建议**

- CTA 增加 `canRestoreCase` 判断。
- 打开回收站时把冲突编号带入 `trashKeyword` 并自动搜索。

---

### R-08 批量恢复审计缺少批次摘要（中）

**问题**

批量删除有一条 `case:batch_delete` 汇总审计；批量恢复只有 N 条 `case:restore`，没有一条记录本次批量操作的筛选条件、数量和操作者。

**影响**

审计人员难以快速定位“谁在什么时候用 `select_all` 恢复了多少条、用了什么关键词”。

**建议**

增加一条 `case:batch_restore` 汇总审计，`detail` 包含 `mode`、`keyword`、`restored`、`missing_count`、`ids`（截断）等。

---

### R-09 测试覆盖不足与测试数据残留（中）

**缺口**

- 前端没有回收站相关组件/单元测试（选择语义、分页、关键词错位、权限 CTA）。
- 后端没有覆盖：`case:restore` 审计、403 权限、跨项目隔离、`DRAFT/DISABLED` 恢复后的状态、引用失效场景、`select_all` 无关键词保护。
- 测试清理普遍使用软删除，导致回收站持续累积（演示环境 1,482 条），测试之间可能互相影响。

**建议**

- 增加前端组件测试，至少覆盖 R-01、R-05。
- 后端增加权限/隔离/审计/状态/引用失效测试。
- 测试清理改为物理删除或专用测试库，避免污染回收站与统计口径。

---

### 其他低风险项

| ID | 说明 | 建议 |
|---|---|---|
| R-10 | 单条恢复没有 `SELECT ... FOR UPDATE`，并发恢复可能都成功并写两条审计 | 使用 `with_for_update` 或条件 `UPDATE ... RETURNING` |
| R-11 | 恢复不增加 `current_version`，也不写修订记录 | 若产品把删除/恢复视为状态变更，增加 `RevisionChangeType.RESTORE` |
| R-12 | 导入 CTA 不预填冲突编号 | 打开回收站时带入关键词 |
| R-13 | MCP `manage_case` 只有 `ai_draft/create/update/delete` | 增加 `restore` / `trash` action，或明确 MCP 不支持 |
| R-14 | 部分选中时“全选”复选框没有 indeterminate 状态 | 增加半选视觉 |
| R-15 | `ids` 与 `select_all` 同时提供时 `select_all` 优先、`ids` 被忽略 | 校验二者互斥，或明确优先级 |
| R-16 | 回收站列表只要求 `case:delete` | 建议 `case:read` + `case:delete`，或新增 `case:restore` |
| R-17 | 列表返回完整 `CaseOut` 并加载执行统计 | 回收站使用精简 DTO，去掉 `exec_stat` |
| R-18 | 审计动作 `case:restore` 没有 UI 标签映射 | 在审计筛选中补充动作中文名 |

---

## 6. 建议修复顺序

### P0（上线前必须）

1. **R-01**：统一“已应用关键词”，或改为按 ID 快照恢复，确保确认数量 = 实际恢复数量。
2. **R-02**：保存并还原删除前状态，避免 `DRAFT/DISABLED` 被误启用。
3. **R-03**：`select_all` 强制项目上下文，增加 dry-run/规模阈值/批次审计。

### P1（建议本迭代）

4. **R-04**：恢复前重新校验引用与工作流闸门。
5. **R-05**：全选后取消单行的语义修正。
6. **R-06**：永久删除/保留期方案。
7. **R-07**：导入 CTA 权限门控与编号预填。
8. **R-08**：批量恢复汇总审计。

### P2（后续）

9. R-09 测试补齐与测试数据隔离：CI 使用独立 PostgreSQL/Redis + 空库迁移/种子，停止开发 Worker 后再跑全量；回收站测试必须在干净库上验证。
10. R-10 ~ R-18 的低风险项。

---

## 7. 验收标准建议

- [ ] 输入框关键词与已加载筛选不一致时，批量恢复按钮禁用或自动应用筛选；确认数量与实际恢复数量一致。
- [ ] 删除前为 `DRAFT` 的用例恢复后仍为 `DRAFT`；删除前为 `DISABLED` 的恢复后仍为 `DISABLED`。
- [ ] `select_all` 在无项目上下文时返回 422；超过阈值时要求显式确认。
- [ ] 恢复前引用失效时返回可读错误，或恢复为 `DISABLED` 并提示。
- [ ] 全选 1,482 条后取消 1 条，界面明确显示实际恢复数量（1,481 或明确提示已退出全选）。
- [ ] 批量恢复产生一条可检索的批次审计，包含筛选条件与数量。
- [ ] 前端回收站组件测试覆盖全选、取消、分页、关键词错位与权限 CTA。

---

## 8. 附：审查覆盖的关键文件

- `backend/agent_eval/api/v1/cases.py`
- `backend/agent_eval/schemas/case.py`
- `backend/tests/test_case_batch_delete.py`
- `frontend/src/views/cases/CaseWorkbenchView.vue`
- `frontend/src/views/CaseDetailView.vue`
- `frontend/src/api/index.ts`
- `frontend/src/types.ts`
- `docs/architecture/08-case-asset-workbench.md`

---

## 9. 高优先级修复记录（2026-12-11 追加）

本次已按“只修复高优先级、不做永久删除”的要求完成以下变更：

### R-01 全选恢复关键词错位 —— 已修复

- 前端新增 `trashAppliedKeyword`：列表只使用“最后一次成功应用”的关键词加载分页/刷新。
- 输入框与已应用筛选不一致时：
  - 显示“筛选条件尚未应用”提示；
  - 禁用「全选」；
  - 输入变化即清空选择与全选状态。
- 批量恢复请求使用 `trashAppliedKeyword`，不再使用输入框当前文本。
- 请求额外携带 `expected_count`，后端匹配数量不一致时返回 `409`。

### R-02 恢复后状态丢失 —— 已修复

- `test_case` 新增 `deleted_from_status` 列（迁移 `n9h0i1j2k3l4`）。
- 单条删除与批量删除都会保存删除前状态。
- 单条/批量恢复都会还原删除前状态；历史数据无原状态时按 `ACTIVE` 兜底。
- 回收站列表展示「原状态」，恢复确认文案同步更新。
- 新增测试覆盖 `DRAFT` / `DISABLED` 单条与批量恢复。

### R-03 批量全选缺少服务端保护 —— 已修复

- `select_all` 必须存在项目上下文：无项目时鉴权层返回 `400`，端点内再以 `422` 双保险。
- 支持 `expected_count`：与后端实际匹配数量不一致时返回 `409`，避免 TOCTOU。
- 匹配数量超过 500 条时要求 `confirm_all=true`，前端按确认数量自动携带。
- 新增 `case:batch_restore` 汇总审计，记录模式、关键词、恢复数、匹配数、确认标记。
- 前端确认弹窗同步展示筛选关键词与数量校验说明。

### 未实施项

- **R-06 永久删除/保留期：按本次要求不实施。**
- R-04、R-05、R-07、R-08 等中优先级项仍保持审查报告中的建议状态，本次未改动。

### 修复后验证

- `pytest tests/test_case_batch_delete.py -q`：**8 passed**
- 关联回归：`tests/test_case_flow_promotion.py` **33 passed**；`tests/test_arch010_workbench_v2.py` **34 passed**
- 实机验证：
  - `DRAFT` 用例删除后回收站显示原状态 `DRAFT`，恢复后仍为 `DRAFT`
  - `expected_count` 不一致返回 `409`，一致时恢复成功
  - 输入框未应用筛选时「全选」禁用并显示提示
  - 全选 1,585 条且未传 `confirm_all` 时返回 `422`，回收站总数保持不变（1,585）
- `ruff check agent_eval scripts`：**通过**
- `npm run typecheck` / `npm run build`：**通过**
- `npm run test:unit`：**Node 69 passed + Vitest 78 passed**
- `alembic heads/current`：`n9h0i1j2k3l4`（已应用）
