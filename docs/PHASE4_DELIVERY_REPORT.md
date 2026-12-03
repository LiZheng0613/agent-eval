> **文档状态**：历史阶段报告，仅用于追溯当时交付。当前实现、版本与部署状态以 [`CURRENT_PROJECT_STATUS.md`](CURRENT_PROJECT_STATUS.md) 为准。
# Phase 4 交付报告：用例血缘打通与四道门禁晋级工作台

> 阶段：Phase 4（对应 `docs/MULTI_TENANT_AGENT_PROMPT.md` v2.0 Task 4.1–4.4）
> 日期：2026-12-02
> 状态：代码完成，Checkpoint 4 全部命令已实跑，等待检查与提交
> 约束：R3 Gate 3 仅认 `status == "PASS"`；R7 晋级通知复用 `SysAuditLog(project_id=...)`；R14 新增时间列全部 naive `DateTime` + `now()`

---

## 1. 本阶段交付范围

### Task 4.1 血缘字段与 `CasePromotion` 晋级单模型

| 交付项 | 实现位置 |
| :--- | :--- |
| `test_case` 新增 `lineage_key` / `upstream_case_id` / `upstream_revision_version` / `case_tier` / `origin_type` | `backend/billing_qa/models/test_case.py` |
| `ix_test_case_project_lineage(project_id, lineage_key)` | 同上 + 迁移 |
| 存量行回填 UUIDv4 血缘与 `DEV_WORKING` / `QA_BASELINE` 层级 | `backend/migrations/versions/e1a7c3d9b5f2_phase4_case_lineage_promotion.py` |
| `case_promotion` 表（域级跨项目） | `backend/billing_qa/models/case_promotion.py` |
| `case_promotion` RLS：source 或 target 项目均可读写 | `backend/billing_qa/db/rls.py::enable_case_promotion_rls` |

### Task 4.2 受控跨空间服务与四道自动化门禁

| 交付项 | 实现位置 |
| :--- | :--- |
| 同域边界守卫 + 项目权限校验 | `backend/billing_qa/services/case_flow/service.py` |
| `list_upstream_qa_cases`（标签 / 口径 / 模块 / 关键词） | 同上 |
| `pull_subset_from_qa`（skip / overwrite / new_lineage） | 同上 |
| `check_upstream_updates` / `get_upstream_diff` / `sync_from_upstream` / `ignore_upstream_version` | 同上 |
| Gate 1 契约完整性 | `_gate_contract` |
| Gate 2 模板与规则静态自检（Jinja 语法 + 规则结构） | `_gate_template_rules` |
| Gate 3 开发执行实证（14 天内 `PASS`） | `_gate_execution_evidence` |
| Gate 4 血缘定位、dedupe_hash 精确拦阻与相似检索预警 | `_gate_lineage_dedupe` |
| 审批合入、基线冲突检测、双侧审计与血缘回写 | `approve_promotion` |
| 退回修改 / 拒绝 | `request_changes_promotion` / `reject_promotion` |
| 黄金集打标 | `PATCH /api/v1/cases/{case_id}/tier` |

### Task 4.3 晋级与拉取 API、候选池衔接

| 交付项 | 实现位置 |
| :--- | :--- |
| 全部 `/api/v1/case-flow/*` 路由 | `backend/billing_qa/api/v1/case_flow.py` |
| 路由挂载 | `backend/billing_qa/api/v1/router.py` |
| 候选转正标记 `MINED_FROM_TRACE` / `DEV_WORKING` | `backend/billing_qa/api/v1/candidates.py` |

### Task 4.4 Vue 3 用例流转与评审工作台

| 交付项 | 实现位置 |
| :--- | :--- |
| DEV 拉取弹窗、上游更新角标、Diff 同步抽屉、单条/批量申请晋级 | `frontend/src/views/CasesView.vue` |
| 详情页上游 Diff、申请晋级、QA 黄金集打标 | `frontend/src/views/CaseDetailView.vue` |
| `/p/:projectCode/promotions` 评审工作台 | `frontend/src/views/PromotionsView.vue` |
| 路由与侧边导航 | `frontend/src/router.ts`、`frontend/src/components/AppShell.vue` |
| 类型与 API 封装 | `frontend/src/types.ts`、`frontend/src/api/index.ts` |

---

## 2. 关键设计说明

1. **R3 严格执行**：Gate 3 查询条件固定为 `ExecutionRecord.status == ExecutionStatus.PASS.value`（即 `"PASS"`），测试显式插入一条 `status="PASSED"` 的非法历史记录，确认不能作为晋级证据。
2. **R7 零新增通知表**：晋级提交 / 批准 / 退回 / 拒绝 / 黄金集变更全部写 `SysAuditLog(project_id=...)`；`services/notifications.py` 将这些 action 投影为项目通知，`/notifications` 继续由当前项目成员读取。
3. **R14 时间口径**：`reviewed_at` 为 naive `DateTime`，写入 `billing_qa.db.base.now()`；未引入 `timezone=True`。
4. **跨空间唯一入口**：所有 QA ↔ Dev 快照复制都集中在 `services/case_flow/service.py`，每次操作先校验同 `AgentDomain`，再在短 `open_bypass_session()` 事务内完成源读取与目标写入；业务 API 不直接跨项目改表。
5. **RLS 双边可见**：`case_promotion` 使用 `p_case_flow_participant` 策略，`source_project_id` 或 `target_project_id` 匹配当前 `app.current_project_id` 均可读写；非参与项目返回 0 行。
6. **快照引用重映射**：跨空间复制时按 `environment.code` / `PromptTemplate.code` 映射目标空间资产；目标空间不存在同名资产时置空并回退 `LATEST`，避免 Dev 环境 ID 悬空到 QA。
7. **基线冲突保护**：Gate 4 记录 `target_version_at_submit`；审批时若 QA 目标用例已产生新版本，直接 `ConflictError` 要求退回重提，避免覆盖评审期间的新基线。
8. **不可变提单快照**：`source_snapshot` 与 `source_revision_version` 在提交瞬间固化；后续 Dev 继续修改不会改变已提交评审内容。

---

## 3. Checkpoint 4 验收结果（真实执行）

### 3.1 数据库迁移

```text
$ python -m billing_qa.db.init_db
（首次）Running upgrade d5b8f3a1c7e2 -> e1a7c3d9b5f2, Phase 4：用例血缘字段与跨项目晋级单
（最终幂等复跑）数据表已就绪，共 31 张
运行时低权限账号已就绪: billingqa_app
```

数据库实查：

```text
test_case.case_tier          varchar NOT NULL default 'DEV_WORKING'
test_case.origin_type        varchar NOT NULL default 'MANUAL'
test_case.lineage_key        varchar NOT NULL
test_case.upstream_case_id   integer NULL
test_case.upstream_revision_version integer NULL
case_promotion relrowsecurity=true relforcerowsecurity=true
policy p_case_flow_participant:
  bypass_rls='on'
  OR source_project_id = current_setting('app.current_project_id')::integer
  OR target_project_id = current_setting('app.current_project_id')::integer
```

### 3.2 专项测试

```text
$ python -m pytest -q tests/test_case_flow_promotion.py
9 passed in 4.21s
```

覆盖：

1. QA → Dev 拉取、血缘配对、skip 冲突、上游版本检查、字段 Diff、同步覆盖；
2. Gate 3 对 `FAIL` / `PASSED` 拒绝、对 `PASS` 通过并固化 `trace_uid` 证据；
3. 批准晋级 CREATE 合入 QA、`QA_BASELINE` / `PROMOTED_FROM_DEV`、Dev 双侧血缘回写、双侧审计；
4. 退回修改 / 拒绝写 source 项目审计；
5. `case_promotion` RLS 对 Dev/QA 可见、对无关项目返回 0 行；
6. API 全链路：Dev 提交 → QA 列表/详情 → 批准。

### 3.3 RLS 回归

```text
$ python -m pytest -q -m postgres_rls tests/test_tenant_isolation.py
8 passed, 1 warning in 2.86s
```

### 3.4 全量测试与静态检查

```text
$ python -m pytest -q
682 passed, 9 warnings in 149.00s (0:02:28)

$ python -m ruff check .
All checks passed!

$ cd frontend && npm run build
vue-tsc --noEmit && vite build → built successfully
```

> 首次全量执行时因同时并行运行其他数据库验证命令，出现一次
> `test_engine_e2e.py::test_executor_marks_env_error` 的 `ERROR`/`ABORTED`
> 时序抖动；单独执行、整模块执行与随后独占全量重跑均通过，最终结果见上方记录。

### 3.5 生产边界复核

| 边界 | 结论 | 代码/测试 |
| :--- | :--- | :--- |
| 防开发自批 | 已补齐：评审必须 `current_project.id == promotion.target_project_id`，且非管理员角色必须是目标项目 `PROJECT_OWNER` / `PROJECT_MAINTAINER` | `services/case_flow/service.py:124`、`:1182`、`:1362`；`tests/test_case_flow_promotion.py:549` |
| 新增晋级 code 撞名 | 已补齐：Gate 4 拦截同编号候选；审批 `flush` 兜底捕获 `IntegrityError` 转 409 | `services/case_flow/service.py:1243`；`tests/test_case_flow_promotion.py:639` |
| Trace 过期删盘降级 | 确认无缺口：`read_execution_trace` 对 `FileNotFoundError` 返回 `None`，`hydrate` 捕获 `TraceStorageError` 后回退版本快照 | `services/storage/trace_store.py:243-252`、`services/storage/hydrate.py:37-47`；`tests/test_case_flow_promotion.py:693` |
| MCP 短链租户隔离 | 已补齐：票据 payload 写入 `project_id`，下载时以票据项目激活 RLS；Header 不一致返回 403 | `core/security.py:99-122`、`:289-324`、`api/v1/auth.py:126-134`；`tests/test_case_flow_promotion.py:753` |

专项测试覆盖：

1. 仅在 DEV 为 Owner、在 QA 为 Viewer 的账号调用 approve / request-changes / reject 全部 403；切回 DEV 头也 403。
2. 提交后 QA 期间出现同 code 不同血缘用例，审批返回 409，响应不含 `IntegrityError`。
3. `trace_blob_ref` 指向已删除 `.json.zst` 时，`hydrate_execution_detail` 正常回退 `TestCaseRevision` 快照，`hydrate_turns` 返回 0。
4. 下载票据签名含 `project_id`；不带 `X-Project-Id` 可下载本项目任务导出，下载他项目 404，Header 指定他项目 403。
5. `InternalBackendClient` 登录模式在 `mcp_project_id_var` 存在时同样透传 `X-Project-Id`，保证 `get_task_export_info` 签发的票据落在 PAT/请求锁定项目（`tests/test_mcp_client.py::test_download_ticket_forwards_bound_project_header`）。

---

## 4. 新增/修改文件

### 后端

- `backend/billing_qa/models/test_case.py`（血缘与层级列）
- `backend/billing_qa/models/case_promotion.py`（新增）
- `backend/billing_qa/models/__init__.py`
- `backend/billing_qa/db/rls.py`（`enable_case_promotion_rls`）
- `backend/billing_qa/schemas/case.py`（`CaseTierUpdate`、CaseOut 新字段）
- `backend/billing_qa/schemas/case_flow.py`（新增）
- `backend/billing_qa/services/case_flow/service.py`（新增）
- `backend/billing_qa/services/notifications.py`（晋级通知投影）
- `backend/billing_qa/core/security.py`（下载票据项目锁定 + 票据项目上下文）
- `backend/billing_qa/api/v1/auth.py`（签发带 project_id 的下载票据）
- `backend/billing_qa/mcp/client.py`（登录模式同样透传 X-Project-Id）
- `backend/billing_qa/api/v1/case_flow.py`（新增）
- `backend/billing_qa/api/v1/cases.py`（黄金集接口、QA 新用例默认层级）
- `backend/billing_qa/api/v1/candidates.py`（候选转正血缘标记）
- `backend/billing_qa/api/v1/router.py`
- `backend/migrations/versions/e1a7c3d9b5f2_phase4_case_lineage_promotion.py`（新增）
- `backend/tests/test_case_flow_promotion.py`（新增）

### 前端

- `frontend/src/views/PromotionsView.vue`（新增）
- `frontend/src/views/CasesView.vue`
- `frontend/src/views/CaseDetailView.vue`
- `frontend/src/router.ts`
- `frontend/src/components/AppShell.vue`
- `frontend/src/types.ts`
- `frontend/src/api/index.ts`

---

## 5. 已知边界

1. 拉取 / 晋级时会按 code 重映射环境与 Prompt；若目标空间不存在同名资产，则对应字段置空，需在目标空间补充配置后再执行。
2. Gate 4 相似检索在 QA 项目内按最近 300 条用例做轻量相似度评估，仅作为评审预警；`dedupe_hash` 精确命中会直接拦阻。
3. `case_promotion` 为域级跨项目表，不参与 L3 `project_id` 单列 RLS，而采用 source/target 双列参与策略；已由 `tests/test_case_flow_promotion.py` 覆盖。
