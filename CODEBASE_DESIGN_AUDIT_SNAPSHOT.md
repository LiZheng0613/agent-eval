> **文档状态**：`98add3b` 工作树只读审计快照，部分结论已被后续提交修复。当前实现以 [`docs/CURRENT_PROJECT_STATUS.md`](docs/CURRENT_PROJECT_STATUS.md) 为准。
# CODEBASE_DESIGN_AUDIT_SNAPSHOT

> 审计对象：`C:/Users/l30013931/.local/share/opencode/worktree/498247/brave-cabin`
> 审计方式：只读读取工作树源码 + 只读检索 + `alembic heads/history`，未修改任何业务源码、迁移或前端文件。
> 重要边界：本次审计针对 **当前工作树**。生成本文件前，`git diff --stat` 显示 29 个已修改文件、1343 insertions / 233 deletions；因此结论可能与 HEAD `98add3b` 的提交态不同。下文所有行号均指工作树当前内容。生成本文件后 `git status` 会额外出现 `?? CODEBASE_DESIGN_AUDIT_SNAPSHOT.md`。

---

## 第 1 章：仓库基线与实际状态

### 1.1 Git 基线

```text
$ git branch --show-current
feat/l2-domain-scope

$ git rev-parse --short HEAD
98add3b
```

`git log -n 10 --oneline`：

```text
98add3b feat(ui): 侧栏 Agent 图标增加阶段角标
4ef921f fix(seed): 内置 Prompt 与演示数据按 PLATFORM 作用域幂等查询
e1ce4f3 feat(ui): 统一 Agent 评测品牌与侧栏项目切换
e7ae475 feat(governance): Phase 5 数据治理、双向流转与 Trace 团队分治
6be29c8 feat(assets): 增加 L2 业务域级三级共享资产
a15c7b8 fix(deploy): 一键升级改用 scp 脚本执行并抑制 tar 时钟告警
8d0b320 fix(deploy): 一键升级保留运行中 upstream 并支持自定义健康检查
28e8b5c chore(deploy): 增加远程仓库发布指南与一键升级脚本
bb038b2 docs(e2e): 生成全链路端到端验收报告
014079d fix(deploy): demo Mock 发版改为 --no-recreate
```

`git status --short`（29 行，节选全部修改文件）：

```text
 M backend/billing_qa/api/v1/audit.py
 M backend/billing_qa/api/v1/candidates.py
 M backend/billing_qa/api/v1/capabilities.py
 M backend/billing_qa/api/v1/case_flow.py
 M backend/billing_qa/api/v1/executions.py
 M backend/billing_qa/api/v1/models.py
 M backend/billing_qa/api/v1/prompts.py
 M backend/billing_qa/mcp/tools/executions.py
 M backend/billing_qa/models/case_promotion.py
 M backend/billing_qa/schemas/case_flow.py
 M backend/billing_qa/schemas/ops.py
 M backend/billing_qa/schemas/prompt.py
 M backend/billing_qa/services/auth/service.py
 M backend/billing_qa/services/capability/factory.py
 M backend/billing_qa/services/capability/placeholders.py
 M backend/billing_qa/services/capability/service.py
 M backend/billing_qa/services/case_flow/service.py
 M backend/billing_qa/services/engine/context.py
 M backend/billing_qa/services/engine/executor.py
 M backend/tests/test_case_flow_promotion.py
 M backend/tests/test_domain_asset_scope.py
 M frontend/src/api/index.ts
 M frontend/src/types.ts
 M frontend/src/views/CaseDetailView.vue
 M frontend/src/views/CasesView.vue
 M frontend/src/views/OpsView.vue
 M frontend/src/views/PromotionsView.vue
 M frontend/src/views/PromptsView.vue
 M frontend/src/views/components/PromptAssetCenter.vue
```

> 注：上表为生成本文件前的 29 个已修改文件（与 `git diff --stat` 的 29 files changed 一致）；当时未发现 untracked 文件。生成本文件后新增 `?? CODEBASE_DESIGN_AUDIT_SNAPSHOT.md`，不属于业务源码变更。

Alembic 当前 head：

```text
$ cd backend && alembic heads
b5e2f8c1d7a3 (head)
```

最近 6 个迁移链（`alembic history -r -6:head`）：

```text
f4c9d2a7b6e1 -> b5e2f8c1d7a3 (head), Phase 5 governance
e1a7c3d9b5f2 -> f4c9d2a7b6e1, L2 domain-level shared assets
d5b8f3a1c7e2 -> e1a7c3d9b5f2, Phase 4 case lineage promotion
c4a7e2f9b1d3 -> d5b8f3a1c7e2, Phase 3 case queue lease
b7d1f4a2c9e8 -> c4a7e2f9b1d3, Phase 2 trace cold storage
c8f4a2d9e1b3 -> b7d1f4a2c9e8, multi-tenant workspace RLS
```

最新迁移文件：

- `backend/migrations/versions/b5e2f8c1d7a3_phase5_governance.py:20` revision `b5e2f8c1d7a3`
- `backend/migrations/versions/f4c9d2a7b6e1_l2_domain_scope.py:24` revision `f4c9d2a7b6e1`
- `backend/migrations/versions/e1a7c3d9b5f2_phase4_case_lineage_promotion.py`（Phase 4）
- `backend/migrations/versions/d5b8f3a1c7e2_phase3_case_queue_lease.py`（Phase 3）

### 1.2 全库表名与归属分类

以 `python -c "import billing_qa.models; from billing_qa.db.base import Base; ..."` 实跑输出 31 张表。分类依据为 `db/base.py:37-81` 的三个 Mixin，以及迁移 `b7d1f4a2c9e8_multitenant_workspace_rls.py:26-49`、`f4c9d2a7b6e1_l2_domain_scope.py:29-36`。

| 分类 | 表 |
| :--- | :--- |
| L1 全局/目录表（不启用 RLS） | `agent_domain`、`project`、`project_member`、`sys_api_token`、`sys_audit_log`、`sys_user`、`sys_role`、`sys_permission`、`sys_role_permission`、`sys_user_role`、`grader_eval` |
| L2 混合共享表（含 `project_id` + `domain_id`） | `model_config`、`prompt_template`、`prompt_template_version`、`data_source`、`capability`、`caliber` |
| L3 强隔离表（`project_id NOT NULL`） | `environment`、`environment_variable`、`test_case`、`test_case_revision`、`gold_query`、`fact_result`、`case_candidate`、`batch_task`、`case_retry_request`、`execution_record`、`turn_trace`、`judge_result`、`maintenance_run` |
| 域级跨项目表 | `case_promotion` |

分类证据：

- L3 列表与迁移 `b7d1f4a2c9e8_multitenant_workspace_rls.py:35-49` 完全一致；Mixin 定义见 `backend/billing_qa/db/base.py:37-46`。
- L2 列表与迁移 `f4c9d2a7b6e1_l2_domain_scope.py:29-36` 完全一致；Mixin 见 `backend/billing_qa/db/base.py:49-81`。
- `case_promotion` 是唯一显式按源/目标项目双读的表：`models/case_promotion.py:13-18`，RLS 策略见 `db/rls.py:118-142`。
- `project_member`、`sys_api_token` 虽带 `project_id`，但不继承 `StrictProjectScopedMixin`，迁移也未把它们列入 L3 RLS 表；因此归入 L1/目录表（`models/workspace.py:80-123`、`b7d1f4a2c9e8...:35-49`）。
- `sys_audit_log` 同时带 `project_id` 与 `domain_id`，但它是审计表，不属于 L2 资产表、也不在 RLS 列表中：`models/user.py:136-172`。

### 1.3 关键模型真实字段与约束

#### L2 六张表

迁移 `f4c9d2a7b6e1_l2_domain_scope.py`：

- 六表统一新增可空 `domain_id`、FK `agent_domain.id ON DELETE CASCADE`、索引 `ix_<table>_domain_id`：`f4c9d2a7b6e1...:97-107`。
- 六表统一新增 `ck_<table>_scope_exclusive`：`project_id IS NULL OR domain_id IS NULL`：`f4c9d2a7b6e1...:108-112`。
- 五张有业务编码的表新增三段部分唯一索引：`f4c9d2a7b6e1...:38-44` 定义 `UNIQUE_COLUMNS`；`:116-136` 创建 `platform/domain/project` 三个局部唯一索引。
- `prompt_template_version` **没有** `code/key` 列，因此不在三段唯一索引循环内；它只有 `(template_id, version)` 唯一约束和 `(domain_id, template_id)` 索引：`models/prompt_template.py:80-95`、`f4c9d2a7b6e1...:138-143`。

真实模型字段：

- `model_config`：`models/model_config.py:24-48` 声明 `uq_model_config_code_platform/domain/project` 三索引；`HybridProjectScopedMixin` 提供 `project_id/domain_id`（`db/base.py:59-72`）。
- `prompt_template`：`models/prompt_template.py:28-51` 声明三索引；`:53-70` 字段。
- `data_source`：`models/capability.py:28-51`。
- `capability`：`models/capability.py:77-100`。
- `caliber`：`models/candidate.py:72-95`。
- `prompt_template_version`：`models/prompt_template.py:80-101`。

> `[DIFF]`：任务清单中“L2 六张表的三段部分唯一索引”不能字面套到 `prompt_template_version`。实际是“六表都有 `ck_*_scope_exclusive`，五张业务键表有三段部分唯一索引，版本表只有 `(template_id, version)` 唯一约束”。

`[DIFF]`：`ck_*_scope_exclusive` 只在迁移中创建（`f4c9d2a7b6e1...:108-112`），模型层没有对应 `CheckConstraint`；`grep -R "CheckConstraint" backend/billing_qa/models` 无命中。数据库最终约束存在，但 ORM 元数据不自描述该约束。

#### `case_promotion`

模型字段（`models/case_promotion.py:33-88`）：

| 列 | 可空 | 说明/真实值 |
| :--- | :--- | :--- |
| `id` | 否 | PK |
| `domain_id` | 否 | FK `agent_domain.id ON DELETE RESTRICT`（`:34-36`） |
| `source_project_id` | 否 | FK `project.id ON DELETE CASCADE` |
| `target_project_id` | 否 | FK `project.id ON DELETE CASCADE` |
| `source_case_id` | **是** | FK `test_case.id ON DELETE CASCADE`（`:43-45`）；迁移 `b5e2f8c1d7a3...:54-59` 由 NOT NULL 改为可空 |
| `source_candidate_id` | 是 | FK `case_candidate.id ON DELETE SET NULL`（`:46-48`） |
| `direction` | 否 | `String(16)`，默认 `DEV_TO_QA`；注释允许 `DEV_TO_QA / QA_TO_DEV`（`:49-55`） |
| `attached_trace_uid` | 是 | `String(64)`（`:56-58`） |
| `source_revision_version` | 否 | 提单时锁死的源版本（`:59-61`） |
| `source_snapshot` | 否 | JSON 快照（`:62-64`） |
| `target_case_id` | 是 | FK `test_case.id ON DELETE SET NULL` |
| `action_type` | 否 | `CREATE / UPDATE`（`:68-70`） |
| `status` | 否 | `String(24)`，默认 `PENDING_REVIEW`；模型注释：`GATE_FAILED / PENDING_REVIEW / APPROVED / CHANGES_REQUESTED / REJECTED`（`:71-76`） |
| `gate_report` | 是 | JSON |
| `evidence_snapshot` | 是 | JSON |
| `submit_note` | 是 | Text |
| `submitted_by` | 否 | `String(64)` |
| `reviewer_id` | 是 | FK `sys_user.id ON DELETE SET NULL` |
| `reviewed_by` | 是 | `String(64)` |
| `review_comment` | 是 | Text |
| `reviewed_at` | 是 | DateTime |

索引：模型层 `ix_case_promotion_source_status`、`ix_case_promotion_target_status`、`ix_case_promotion_source_case`、`ix_case_promotion_domain_dir_status`（`models/case_promotion.py:21-31`）；迁移另建 `domain_id/source_project_id/target_project_id` 单列索引（`e1a7c3d9b5f2...:187-219`）。

`[DIFF]`：模型注释没有列出 `WITHDRAWN`，但业务代码会写入该状态（`services/case_flow/service.py:2082`）；数据库没有 `status` CHECK 约束（`grep -R "ck_case_promotion" backend` 无命中，`e1a7c3d9b5f2...:134-139` 仅声明 String + server_default）。

#### `sys_audit_log`

- 字段：`project_id` 可空 FK `project.id ON DELETE SET NULL`，`domain_id` 可空 FK `agent_domain.id ON DELETE SET NULL`：`models/user.py:148-156`。
- 索引：模型 `ix_sys_audit_created_at`、`ix_sys_audit_actor`、`ix_sys_audit_action`、`ix_sys_audit_resource`、`ix_sys_audit_project_created`（`models/user.py:140-146`）；迁移新增 `ix_sys_audit_domain_created(domain_id, created_at)`（`b5e2f8c1d7a3...:67-78`）。

#### `prompt_template`

- `template_type` 真实枚举在 `models/enums.py:20-24`：`USER_SIMULATOR`、`LLM_JUDGE`、`CASE_AUTHOR`、`SELF_CHECK`。
- 模型列注释只写了 `USER_SIMULATOR / LLM_JUDGE`（`models/prompt_template.py:56-58`），与实际四类不一致，属注释漂移。
- `forked_from_id` 自引用 FK，`ON DELETE SET NULL`：`models/prompt_template.py:64-68`；迁移 `b5e2f8c1d7a3...:80-91`。

#### `execution_record.case_snapshot` 与 `turn_trace`

- `ExecutionRecord.case_snapshot = JSON(none_as_null=True), nullable=True`：`models/execution.py:64-68`。
- `TurnTrace` 的重型列：`request_payload`、`response_raw`、`raw_db_data`、`tool_calls`、`evidence`、`rendered_prompt`、`simulator_thought`、`hidden_context_released`、`generated_sql`、`api_params`：`models/execution.py:176-192`；冷数据引用 `trace_blob_ref`、`payload_size_bytes`：`:200-206`。
- `HEAVY_TRACE_FIELDS` 与模型列一致的 10 个字段：`services/storage/trace_store.py:36-48`。

---

## 第 2 章：PG RLS 策略与会话上下文实况

### 2.1 当前生效的 RLS 策略 SQL

#### L3 严格策略

`backend/billing_qa/db/rls.py:23-45`：

```sql
CREATE POLICY p_tenant_isolation ON {table}
FOR ALL
USING (
    current_setting('app.bypass_rls', true) = 'on'
    OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
)
WITH CHECK (... 同上 ...)
```

#### L2 混合读策略

`backend/billing_qa/db/rls.py:62-77`：

```sql
CREATE POLICY p_hybrid_select ON {table}
FOR SELECT
USING (
    current_setting('app.bypass_rls', true) = 'on'
    OR (project_id IS NULL AND domain_id IS NULL)
    OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
    OR (
        project_id IS NULL
        AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
    )
)
```

#### L2 混合写策略

`backend/billing_qa/db/rls.py:78-101`：

```sql
CREATE POLICY p_hybrid_write ON {table}
FOR ALL
USING (
    current_setting('app.bypass_rls', true) = 'on'
    OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
    OR (
        project_id IS NULL
        AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
    )
)
WITH CHECK (... 同上 ...)
```

#### `case_promotion` 策略

`backend/billing_qa/db/rls.py:118-142`：

```sql
CREATE POLICY p_case_flow_participant ON case_promotion
FOR ALL
USING (
    current_setting('app.bypass_rls', true) = 'on'
    OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
    OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
)
WITH CHECK (... 同上 ...)
```

> `[DIFF]`：迁移 `f4c9d2a7b6e1_l2_domain_scope.py:50-91` 内还内联了一份 L2 策略 SQL，与 `db/rls.py:48-101` 重复维护；两条链路当前文本一致，但未来容易出现漂移。

### 2.2 `session.py` 的注入与多事务重放

- `_apply_rls(connection)` 设置三个事务级变量：`app.bypass_rls`、`app.current_project_id`、`app.current_domain_id`，全部 `set_config(..., true)`：`db/session.py:64-80`。
- `@event.listens_for(Session, "after_begin")` 在每次新事务开始时重放：`db/session.py:83-86`。因此在同一 `AsyncSession` 内 `commit()` 之后，新事务会重新注入 ContextVar 中的当前值，不会因事务结束而丢失。
- `apply_rls_context()` 可在已存在会话中显式刷新三个变量并同步 ContextVar：`db/session.py:183-206`。
- `open_scoped_session(project_id, stage, domain_id)` 用 `project_context(..., bypass_rls=False, domain_id=domain_id)` 包裹短会话：`db/session.py:209-223`。
- `open_bypass_session()` 用 `project_context(None, None, bypass_rls=True)`：`db/session.py:225-234`。注意它不传 `domain_id`，因此 bypass 事务内 `current_domain_id()` 为 `None`；依赖“显式传入 target_domain_id”的 L2 解析才能正确命中 DOMAIN 资产。
- `before_flush` 三级守卫：`db/session.py:137-180`。
  - `StrictProjectScopedMixin`：新对象且 `project_id` 为空时自动补当前项目；非 bypass 下 `project_id` 不一致或为空则抛 `TenantIsolationError`（`:146-153`）。
  - `HybridProjectScopedMixin`：新对象且 `project_id/domain_id` 皆空时默认落到当前 STAGE（`:160-164`）；同时非空抛错（`:165-168`）；`project_id` 必须匹配当前项目（`:169-172`）；`domain_id` 必须匹配当前域（`:173-176`）；两者皆空且非新对象 → 平台资产仅管理员可写（`:177-180`）。
- `main.py:129-150` 每个 HTTP 请求设置并复位 `current_project_id/stage/domain_id/domain_code/project/permissions/bypass` 七个 ContextVar，防止连接复用串租户。

**`app.current_project_stage` 是否存在？**
不存在。全仓 `grep "app.current_project_stage"` 无命中；只有 Python `current_project_stage_var`（`core/context.py:40`），用于 Trace 路径与前端阶段判断，不注入 PG GUC。`[DIFF]`：如果设计文档把 stage 当作 RLS 变量，则与实现不一致；当前 RLS 只依赖 project/domain/bypass 三个 GUC。

### 2.3 修改 `AgentDomain` / `Project` 时能否改 `domain.code` / `project.stage`？

- `ProjectUpdate` 只允许 `name / description / max_concurrency / trace_retention_days / execution_retention_days / task_retention_days / is_active`，**没有 `code`、`stage`、`domain_id`**：`api/v1/workspaces.py:47-54`。
- `PATCH /workspaces/projects/{project_id}` 只对 `payload.model_dump(exclude_none=True)` 做 `setattr`：`api/v1/workspaces.py:250-264`。
- `AgentDomain` 没有更新路由；文件内只有 `POST /workspaces/domains` 创建：`api/v1/workspaces.py:164-206`。因此 `domain.code` 无法通过 API 修改。
- `ProjectCreate` 允许创建时设置 `stage`（`api/v1/workspaces.py:35-44`），但创建后不可改。

**结论**：不能修改 `domain.code`，也不能 PATCH `project.stage`；仅能在创建项目时指定 stage。

---

## 第 3 章：权限矩阵与 `DOMAIN` 资产 / 审计闭环实况

### 3.1 `asset_scope.py` 权限分支

`can_manage_domain_assets()`：`core/asset_scope.py:57-76`。

- `user.is_admin` → `True`（`:61-62`）。
- 非管理员：查询同一 `domain_id`、`stage == "QA"`、`is_active` 的项目成员角色，并仅接受 `PROJECT_OWNER` / `PROJECT_MAINTAINER`（`:63-76`）。
- 注意：DEV 阶段的 OWNER/MAINTAINER 即使拥有 `project:manage`，也不会通过此函数；这是“非对称 DOMAIN 写权限”的核心。

`resolve_scope_target()`：`core/asset_scope.py:79-112`。

- `STAGE`：返回当前项目 `project_id`、`domain_id=None`（`:94-95`），模块写权限由路由依赖保证。
- `DOMAIN`：先 `can_manage_domain_assets(db,user,info.domain_id)`，失败抛 403；返回 `project_id=None, domain_id=当前域`（`:97-102`）。
- `PLATFORM`：仅 `user.is_admin`；然后 `apply_rls_context(..., bypass_rls=True, domain_id=info.domain_id)` 切 bypass 写平台行（`:104-112`）。

`[DIFF]`：`asset_scope.py:9-13` 顶部文档写 `DOMAIN：平台管理员或当前项目的 PROJECT_OWNER`，但实现允许同域 QA 的 `PROJECT_MAINTAINER`。这与 `docs/L2_DOMAIN_SCOPE_DELIVERY.md:16,148` 的“仅项目 Owner”也不一致；代码与 `PHASE5_GOVERNANCE_DELIVERY_REPORT.md:104` 的“QA OWNER/MAINTAINER”一致。

### 3.2 Prompt `Fork → Publish` 闭环

#### Fork

- 路由：`POST /api/v1/prompts/{template_id}/fork`，依赖 `prompt:write`：`api/v1/prompts.py:460-466`。
- 源模板必须是当前可见的非 STAGE（`source.project_id is not None` 则 400）：`:476-482`。
- 新模板固定 `project_id=当前项目`、`domain_id=None`、`forked_from_id=source.id`：`:505-519`。
- 版本 1 复制源版本内容，并写 `SysAuditLog(action="prompt:fork", project_id=当前项目)`（不是 domain 审计）：`:522-553`。
- 同阶段同 code 冲突返回 409：`:489-500`。

#### Publish

- 路由：`POST /api/v1/prompts/{template_id}/publish-to-domain`，依赖 `prompt:write`：`api/v1/prompts.py:558-563`。
- `_load_publish_source()`：先按当前 RLS 可见性查模板；查不到且调用者是“同域 QA OWNER/MAINTAINER”时，临时 `apply_rls_context(..., bypass_rls=True)` 跨阶段读取 DEV 私有模板，读完立刻复位：`:158-209`。
- 源必须是 STAGE 私有：`:573-579`。
- `resolve_scope_target(db, "DOMAIN", user)` 再次校验 DOMAIN 写权限：`:580-581`。
- 目标 DOMAIN 模板按 `forked_from_id` 或同 code 查找；`overwrite_existing` 控制是否新增版本：`:584-638`。
- 写入 `write_audit(action="prompt:publish_domain", domain_id=project.domain_id)`：`:656-675`。

#### 场景问答：DEV `VIEWER` + QA `MAINTAINER`，切到 `ask-bill-dev` 能否调用 publish？

**不能。** 原因：

1. 路由级依赖 `require_permission("prompt:write")`（`api/v1/prompts.py:562`）在“当前项目”上下文中求值；`core/authz.py:42-48` 使用 `current_permissions_var`，而 `project_scope.py:118-141` 会按当前项目成员角色重新计算权限。DEV 的 `VIEWER` 默认权限集只有 `prompt:read` 等只读项（`core/permissions.py:368-388`），因此请求在进入函数前就 403。
2. 即使绕过路由依赖，`_load_publish_source()` 和 `resolve_scope_target("DOMAIN")` 的 `can_manage_domain_assets` 虽然按“同域 QA 角色”判断为 True，但 `publish_template_to_domain` 本身仍要求当前项目 `prompt:write`。

**DEV 成员是否有“申请发布”机制？** 没有。全仓 `api/v1/prompts.py` 只有：
- `GET /prompts/domain-candidates`（同域其他阶段私有模板，仅 `can_manage_domain_assets` 可读）：`:251-310`；
- `POST /prompts/{id}/publish-to-domain`（同上写权限）：`:558-677`。

未检索到 `publish-request` / “申请发布” 路由或模型。DEV 只能 Fork 成 STAGE 私有副本并调优；要沉淀到 DOMAIN，必须由同域 QA 的 OWNER/MAINTAINER 在 QA 上下文执行“采纳/发布”。`[GAP]`：DEV 侧没有发起申请、也没有待发布队列。

### 3.3 L2 路由与审计日志逐接口核验

| 路由文件 | 实际写接口 | 是否走 `resolve_scope_target` | DOMAIN 变更是否写 `SysAuditLog.domain_id` |
| :--- | :--- | :--- | :--- |
| `api/v1/calibers.py` | `POST /calibers`（:84-113）、`PUT /calibers/{id}`（:121-138）、`DELETE /calibers/{id}`（:141-153） | 是（`:90,129,148`） | 是；`_audit_caliber` 仅在 `target.scope == "DOMAIN"` 写（`:35-50`） |
| `api/v1/capabilities.py` | `POST/PUT/DELETE /data-sources`（:155-254）、`POST/PUT/DELETE /capabilities`（:335-467） | 是（`:166,218,248,346,402,455`） | 是；`_audit_domain_asset` 仅 DOMAIN 写（`:62-84`） |
| `api/v1/prompts.py` | `POST /prompts`（:353-418）、`PUT/DELETE /prompts/{id}`（:685-764）、`POST /{id}/versions`（:767-807）、`POST /{id}/publish-to-domain`（:558-677） | 是（`:365,699,743,788,581/573`） | create/update/delete/publish 写；**`create_version` 不写任何审计**（`:767-807` 无 `write_audit`/`SysAuditLog`） `[GAP]` |
| `api/v1/models.py` | `POST/PUT/DELETE /models`（:223-482） | 是（`:234,372,451`） | 是；`_audit_domain_model` 仅 DOMAIN 写（`:87-107`） |
| `api/v1/capabilities.py` 内 `data-sources` | 同文件，非独立文件 | 是 | 是 |
| `api/v1/audit.py` | `GET /audit-logs` | N/A | 查询过滤见下 |

审计查询与通知过滤：

- `api/v1/audit.py:37-49` 把 `current_project_id_var` 与 `current_domain_id_var` 传入 `list_audit_logs`。
- `services/auth/service.py:1104-1117` 的可见性条件为：`project_id == 当前项目 OR domain_id == 当前域 OR (project_id IS NULL AND domain_id IS NULL)`。
  - 因此某项目上下文下**可以**查出 `domain_id == 当前域` 的审计日志；平台级事件要求 project/domain 同时为空，口径正确。
- `services/notifications.py:231-238` 的可见性条件为：`project_id == 当前项目 OR domain_id == 当前域 OR project_id IS NULL`。
  - `[GAP]`：最后的 `project_id IS NULL` 会把**所有业务域**的 DOMAIN 事件都放进来（因为 DOMAIN 事件的 `project_id` 也为空），不只当前域；在 `ask-bill` 上下文可能看到 `ask-plan` 的域级通知。应改为 `project_id IS NULL AND domain_id IS NULL`，与审计查询保持一致。

---

## 第 4 章：双向用例流转（`DEV ↔ QA`）、审批与候选坏例实况

### 4.1 `api/v1/case_flow.py` 全部路由

| 方法 | 路径 | 权限依赖/实际校验 | 状态 |
| :--- | :--- | :--- | :--- |
| GET | `/case-flow/upstream-cases` | `get_current_project`；服务内 `case_flow:pull`（`service.py:1008`） | 可用 |
| POST | `/case-flow/pull` | 仅 `get_current_project`；直接抛 `400 DIRECT_PULL_DISABLED`（`:64-74`） | 已禁用 |
| GET | `/case-flow/upstream-updates` | `case_flow:pull`（`service.py:1241`） | 可用 |
| GET | `/case-flow/cases/{case_id}/upstream-diff` | `case_flow:pull`（`service.py:1297`） | 可用 |
| POST | `/case-flow/cases/{case_id}/sync-upstream` | 直接抛 `400 DIRECT_SYNC_DISABLED`（`:101-114`） | 已禁用 |
| POST | `/case-flow/cases/{case_id}/ignore-upstream` | `case_flow:pull`（`service.py:1377`） | 可用 |
| POST | `/case-flow/promotions` | `case_flow:promote_submit`（`service.py:1410-1412`） | 可用 |
| POST | `/case-flow/transfers` | 同上，别名入口（`:147-163`） | 可用 |
| POST | `/case-flow/candidates/{candidate_id}/transfer-to-dev` | `case_flow:promote_submit`（`service.py:1550-1552`） | 可用 |
| GET | `/case-flow/promotions` | 列表过滤（`:185-206`） | 可用 |
| GET | `/case-flow/promotions/{id}` | 详情/Diff（`:209-218`） | 可用 |
| GET | `/case-flow/promotions/{id}/evidence-trace` | 受控跨阶段 Trace（`:221-232`） | 可用 |
| POST | `/case-flow/promotions/{id}/withdraw` | 源项目内、提交人/源 OWNER/MAINTAINER（`:2056-2107`） | 可用 |
| POST | `/case-flow/promotions/{id}/approve` | 目标项目 `case_flow:promote_approve` + OWNER/MAINTAINER（`:1826-1843`） | 可用 |
| POST | `/case-flow/promotions/{id}/request-changes` | 同审批（`:2110-2120`） | 可用 |
| POST | `/case-flow/promotions/{id}/reject` | 同审批（`:2123-2137`） | 可用 |

**没有** `pull-request` / `evidence-trace` 之外的代理端点；`withdraw`、`evidence-trace` 存在，`pull`、`sync-upstream` 已禁用。

### 4.2 状态机与门禁

#### 状态集合与跃迁

代码中实际写入的 `status` 字符串：

- `PENDING_REVIEW`：提交且门禁通过（`service.py:1457,1595`）。
- `GATE_FAILED`：提交但门禁失败（同上）。
- `APPROVED`：审批合入成功（`service.py:1784,1968`）。
- `CHANGES_REQUESTED`：退回修改（`service.py:2118`）。
- `REJECTED`：拒绝（`service.py:2135`）。
- `WITHDRAWN`：发起方撤回（`service.py:2082`）。

允许的跃迁（代码实际）：

```text
submit ──门禁通过──> PENDING_REVIEW ──approve──> APPROVED
   └────门禁失败──> GATE_FAILED
PENDING_REVIEW ──request-changes──> CHANGES_REQUESTED
PENDING_REVIEW ──reject───────────> REJECTED
PENDING_REVIEW ──withdraw─────────> WITHDRAWN
```

- 不存在从 `GATE_FAILED`/`CHANGES_REQUESTED`/`REJECTED`/`WITHDRAWN` 直接改状态的分支；只能重新提交新单。
- 没有数据库 CHECK 约束或枚举表，状态合法性完全靠服务分支。`[DIFF]`：模型注释漏 `WITHDRAWN`（`models/case_promotion.py:71-76`）。

#### 同源并发重复提交去重

`submit_promotion` 会查 `source_project_id + target_project_id + status=PENDING_REVIEW + source_case_id in (...)`，有则 409：`service.py:1413-1429`。

`[GAP]`：这是“先查后插”，没有数据库部分唯一索引兜底；两个并发请求可能同时通过查询并各插一条 `PENDING_REVIEW`。迁移中未见 `case_promotion` 的 pending 唯一索引（`e1a7c3d9b5f2...:187-219` 全为普通索引）。

#### `DEV_TO_QA` Gate 1–4

`_run_gates()`：`service.py:740-783`。

1. Gate 1 `CONTRACT`：`_gate_contract()` `:376-420`。
   - `SINGLE` 必须有 `query`；
   - `STATIC_MULTI` 至少一轮且每轮有 `query`；
   - `DYNAMIC_MULTI` 必须有 `user_goal`；
   - `ANSWER_CONTRACT` 必须有 `answer_envelope.must`、`as_of`，非 `CLEAR` 输入必须有 `response_contract`；
   - `LEGACY` 至少要有 `expected_answer/expected_rules/turns/user_goal` 之一。
2. Gate 2 `TEMPLATE_RULES`：`_gate_template_rules()` `:423-545`。
   - 模板存在、类型匹配（`USER_SIMULATOR`/`LLM_JUDGE`）、`template.project_id in (None, source_project_id)`（`:435-450`）。
   - `PINNED` 必须给版本号（`:461-462`）。
   - **DEV 独有 STAGE 模板**：若 `template.project_id == source_project_id`，必须在目标项目按 `resolve_l2_by_code` 解析到同 code；解析不到直接 `issues.append(...)` 阻断；解析到则 warning（`:470-491`）。
   - `prompt_overrides`、`expected_rules` 静态形状校验（`:493-536`）。
3. Gate 3 `EXECUTION_EVIDENCE`：`_gate_execution_evidence()` `:548-601`。
   - 精确条件：`ExecutionRecord.project_id == case.project_id`、`case_id == case.id`、`case_version == case.current_version`、`status == ExecutionStatus.PASS.value`（即 `"PASS"`）、`finished_at IS NOT NULL`、`finished_at >= now()-14d`（`:551-567`）。
   - 取最近一条；没有则失败（`:568-581`）。
4. Gate 4 `LINEAGE_DEDUPE`：`_gate_lineage_dedupe()` `:615-737`。
   - 先按 `target_project_id + lineage_key` 找配对；找到则 `action_type=UPDATE`，并输出 `diff_snapshots`（`:624-657`）。
   - 无配对时：`dedupe_hash` 精确重复 → 阻断（`:659-675`）；同 code 重复 → 阻断（`:677-692`）；再用标签关键词 + `difflib.SequenceMatcher` 相似度 ≥0.62 生成 warning（`:694-736`）。

#### `QA_TO_DEV` Gate 1–3

`_run_transfer_gates()`：`service.py:930-961`。

1. Gate 1 `CONTRACT_AND_DOMAIN_ASSETS`：`_gate_transfer_asset_integrity()` `:786-857`。
   - 契约：`SINGLE` 必须有 `query`；多轮必须有 `turns` 或 `user_goal`（`:794-800`）。
   - 模拟器/裁判模板类型匹配、属于源空间（`:802-816`）。
   - 在目标 DEV 空间按 code 解析模板；解析不到只 warning，不阻断（`:817-829`）。
   - `plan_spec.required_capabilities` 必须在“业务域共享资产”中按 `resolve_l2_by_code` 找到，否则阻断（`:831-849`）。
2. Gate 2 `TARGET_ALIGNMENT`：`_gate_transfer_target_alignment()` `:860-927`。
   - 环境按同 code 找目标 DEV 环境；找不到 warning（`:866-888`）。
   - 模板按 code 找目标 DEV 模板；找不到/被替换 warning（`:889-919`）。
   - 该 Gate 始终 `issues=[]`，只告警，不阻断（`:920-927`）。
3. Gate 3 `LINEAGE_DEDUPE`：调用 `_gate_lineage_dedupe(..., target_label="DEV")`（`:940-946`），失败会阻断。

**关键差异**：`QA_TO_DEV` 不要求 PASS 实证；这是“允许失败复现用例下发”的设计。

#### 防自批校验

- `approve_promotion()` 先校验 `project_id == promotion.target_project_id`，再要求 `PENDING_REVIEW`（`service.py:1834-1838`）。
- `_require_target_maintainer()` 校验目标项目 `case_flow:promote_approve` 权限，且非管理员必须是 `PROJECT_OWNER/PROJECT_MAINTAINER`（`service.py:135-157`）。
- `_review_decision()` 同样只校验目标项目 + 角色（`service.py:2019-2030`）。
- `withdraw_promotion()` 有 `promotion.submitted_by != operator.username` 判断（`service.py:2075-2080`）。

`[GAP]`：**审批路径没有显式比较 `promotion.submitted_by` 与 `reviewer.username`**。`grep -n "submitted_by" service.py` 仅命中提交赋值、审计摘要与撤回校验（`:1461,1599,1732,2077`），没有审批自批判断。当前依靠“源项目 ≠ 目标项目”在常规角色模型下隔离；但一个用户同时是 DEV 与 QA 成员，或平台管理员，就可以提交后自己批准。`PHASE5_GOVERNANCE_DELIVERY_REPORT.md:73` 声称“禁止源侧自批”，与代码不符。

#### `GoldQuery` 随行迁移

- `services/revision/snapshot.py:12-56` 的 `SNAPSHOT_FIELDS` 包含 `answer_envelope`、`plan_spec` 等，但**不包含** `gold_query` / `gold_query_id` / `gold_rows`。
- `build_snapshot()` 只额外加入 `verified_facts = build_verified_ledger(answer_envelope)`（`:105-119`）；`build_verified_ledger()` 只筛 Must 事实的 `verification_status` 与 `evidence_ref`，不读取 `gold_query` 表（`services/facts.py:87-96`）。
- `services/case_flow/service.py` 全文没有 `GoldQuery` 导入或查询：`grep -n "GoldQuery" backend/billing_qa/services/case_flow/service.py` → 无命中。

**结论**：事实核查用例关联的 `gold_query` 记录**没有**纳入流转快照、字段 Diff 或审批合入；只有 `answer_envelope` 内的事实状态/证据引用被间接带走。`[GAP]`。

#### `CaseCandidate` 转交闭环

- `transfer_candidate_to_dev()`：`service.py:1535-1622`。
  - 仅 QA 候选可转交；源项目必须是 QA（`:1547-1549`）。
  - 需要 `case_flow:promote_submit`（`:1550-1552`）。
  - 已有 `source_candidate_id + PENDING_REVIEW` 则 409（`:1556-1563`）。
  - 若候选已转正且有 `promoted_case_id`，用该用例快照；否则用 `candidate.draft` + `raw_question` 构造临时 probe 用例（`:1565-1580`）。
  - 创建 `CasePromotion(source_case_id=source_case.id if source_case else None, source_candidate_id=candidate.id, direction="QA_TO_DEV")`（`:1583-1600`）。
  - 立即把 `candidate.status = "TRIAGED"`（`:1602`）。
- 审批合入 `_approve_qa_to_dev()`：`service.py:1640-1823`。
  - `source_case` 为 None 时，`lineage_key` 从快照取或新 UUID；`origin_type="MINED_FROM_TRACE"`；`upstream_case_id=None`（`:1657-1678`）。
  - CREATE 时用快照字段建 DEV 用例，`case_tier="DEV_WORKING"`（`:1680-1735`）。
  - 但**没有**把 `candidate.status` 改为 `PROMOTED`，也没有写 `candidate.promoted_case_id`；候选仍停留在 `TRIAGED`。`[GAP]`：候选坏例的“转交→审批→转正”闭环没有闭合（`PHASE5...:215` 声称“候选坏例转交并标记 MINED_FROM_TRACE”，只验证了用例来源，没有验证候选状态）。

#### 跨阶段查看附带 Trace

- 前端：`PromotionsView.vue:172-180` 调 `api.caseFlow.promotionEvidenceTrace(detail.value.id)`；按钮仅在 `hasEvidenceTrace` 为真时显示（`PromotionsView.vue:71-72,323-329`）。
- API：`GET /case-flow/promotions/{id}/evidence-trace`（`api/v1/case_flow.py:221-232`）。
- 后端：`get_promotion_evidence_trace()` `service.py:2223-2313`。
  - 在 `open_bypass_session()` 中读取 `CasePromotion`，先校验当前项目是 source 或 target（`:2232-2240`）。
  - `trace_uid = attached_trace_uid or evidence_snapshot.trace_uid`（`:2242-2247`）。
  - 执行记录必须属于 source/target 项目之一（`:2249-2262`）。
  - 取 trace 所属项目与 domain code，临时设置 `current_project_stage_var=owner.stage`、`current_domain_code_var=domain_code`，再 `hydrate_execution_detail()`；完成后 reset（`:2266-2281`）。
- **RLS / 路径前缀**：该代理走 bypass，不依赖审批人在对方项目的成员权限；但 `trace_store._resolve()` 仍要求 ref 前缀匹配 `domain_code/stage/p_{project_id}` 或历史 `p_{project_id}`（`services/storage/trace_store.py:137-174`）。因此不会读取其他团队路径，但会读取“单据所属项目”的团队路径。前端不直接拼 `/trace?` 去看对方空间，统一走该代理。

---

## 第 5 章：4 类 Prompt 与全仓 L2 同编码解析防漂移实况

### 5.1 4 类 Prompt 真实枚举与执行入口

`models/enums.py:20-24`：

```python
class TemplateType(StrEnum):
    USER_SIMULATOR = "USER_SIMULATOR"
    LLM_JUDGE = "LLM_JUDGE"
    CASE_AUTHOR = "CASE_AUTHOR"
    SELF_CHECK = "SELF_CHECK"
```

| 业务名称 | 枚举值 | 执行入口 |
| :--- | :--- | :--- |
| 用户模拟器 | `USER_SIMULATOR` | 解析 `services/engine/context.py:197-207`；调用 `services/engine/executor.py:504-515` |
| LLM 裁判 | `LLM_JUDGE` | 解析 `services/engine/context.py:213-222`；调用 `services/engine/judge.py:270-293` |
| 失败追问自检 | `SELF_CHECK` | 解析 `services/engine/context.py:239-255`；调用 `services/engine/self_check.py:298-363` |
| 用例辅助编写 | `CASE_AUTHOR` | 解析 `services/author/service.py:501-508`；入口 `api/v1/cases.py:1040-1045` |

### 5.2 全仓检索证据与逐文件核查

检索命令：

```text
Select-String -Path backend/billing_qa -Recurse -Filter *.py \
  -Pattern 'PromptTemplate|ModelConfig|DataSource|Capability|Caliber'
```

命中文件 Top（按命中次数）：

```text
145  backend/billing_qa/db/seed_demo.py
137  backend/billing_qa/api/v1/capabilities.py
 62  backend/billing_qa/api/v1/prompts.py
 59  backend/billing_qa/api/v1/calibers.py
 56  backend/billing_qa/mcp/tools/ops.py
 55  backend/billing_qa/services/author/service.py
 39  backend/billing_qa/api/v1/models.py
 25  backend/billing_qa/core/permissions.py
 23  backend/billing_qa/api/v1/cases.py
 21  backend/billing_qa/services/case_flow/service.py
 21  backend/billing_qa/services/capability/service.py
 15  backend/billing_qa/services/llm/registry.py
 14  backend/billing_qa/services/engine/context.py
```

逐文件结论：

| 文件 | 是否接入 `resolve_l2_*` / `resolve_default_prompt_by_type` | 证据 |
| :--- | :--- | :--- |
| `services/engine/context.py` | 是。显式 id 走 `db.get`，缺省 code 走 `resolve_l2_by_code`，自检缺省走 `resolve_default_prompt_by_type` | `:69-82`、`:120-134`、`:197-207`、`:239-255` |
| `services/engine/judge.py` | 无资产查询；Prompt 由 context 传入 | 全文无 `PromptTemplate/ModelConfig/DataSource/Capability/Caliber` 命中 |
| `services/engine/self_check.py` | 无资产查询；Prompt 由 context 传入 | 全文无上述模型命中 |
| `services/author/service.py` | **未接入 helper**：`_load_calibers()` 用 `select(Caliber).order_by(id)` + 手工 STAGE/DOMAIN/PLATFORM 去重（`:122-139`）；`_load_capabilities()` 同样手工去重（`:149-180`） | `:122-139`、`:149-180` |
| `services/io/case_json.py` | 无直接资产查询；解析在 `api/v1/cases.py` | `grep` 无命中；`cases.py:790-797,821-828` |
| `services/io/excel.py` | 无直接资产查询；同上 | `grep` 无命中 |
| `services/name_binding.py` | 无直接资产查询；同上 | `grep` 无命中 |
| `services/llm/registry.py` | **未接入 helper**：用 `_scope_rank()` + `select(ModelConfig)` 自行实现 STAGE > DOMAIN > PLATFORM | `:36-42`、`:123-133`、`:166-172` |
| `api/v1/cases.py` | 已接入批量 helper：模板/模型 code 映射 | `:790-797`、`:821-828`、`:1852-1859` |
| `api/v1/prompts.py` | 默认模板用 `resolve_default_prompt_by_type`；候选列表仍直接 `select(PromptTemplate)` | `:432-443`；候选列表 `:435-443` |

补充：

- `api/v1/models.py:127-143` 的 `_ensure_single_active` 也是裸 `select(ModelConfig)` + 手工 scope 条件，没有走 `resolve_l2_*`。语义与 helper 一致，但属于重复实现。
- `services/author/service.py` 的 `_load_calibers/_load_capabilities` 依赖 RLS 先过滤可见行，再手工排序；当前行为等价，但 `docs/L2_DOMAIN_SCOPE_DELIVERY.md:198` 声称“已收口到批量解析器”，与代码不完全一致。`[DIFF]`。
- `services/llm/registry.py:36-42` 的 `_scope_rank()` 只看 `project_id IS NOT NULL` / `domain_id IS NOT NULL`，没有显式比较“是否等于当前 project/domain”；依赖 RLS 与后续 `resolve_model` 的可见性兜底。当前可用，但与 `resolve_l2_by_code` 的强约束不完全同构。

### 5.3 前端弹窗/编辑器

检索：

```text
grep -R "resolve-default\|resolveDefault" frontend/src
→ 仅 frontend/src/api/index.ts:293-298 定义，无任何页面调用。
```

`ScopeBadge` 使用范围：

```text
OpsView.vue:6,1633,1764,1894
PromptsView.vue:8,619
SettingsView.vue:8,1427
PromptAssetCenter.vue:5,60
```

| 界面 | 是否调用 `/prompts/resolve-default` | 是否展示 `ScopeBadge` | 证据 |
| :--- | :--- | :--- | :--- |
| 用例编辑页（`TestCaseDrawer.vue`） | 否；用 `api.prompts.list` 全量列表 | 否 | `TestCaseDrawer.vue:168,317-320,5144-5173`；无 `ScopeBadge` 命中 |
| 单测调试页（`CaseDebugWorkbench.vue`） | 否；用 `api.prompts.list` | 否 | `CaseDebugWorkbench.vue:60,114-129`；无 `ScopeBadge` 命中 |
| 失败追问自检弹窗（`case-trace/SelfCheckPanel.vue` 等） | 否 | 否 | 全仓 `ScopeBadge` 未命中该目录 |
| AI 辅助编写弹窗（`TestCaseDrawer.vue` 内 AI 面板） | 否；调 `/cases/ai-draft` | 否 | `TestCaseDrawer.vue:2944-2953`；`api/index.ts:321-322` |

**结论**：`resolve-default` 前端能力已定义但未接入；四类 Prompt 相关编辑/调试/自检/AI 弹窗均未展示作用域徽标。`[GAP]` 与 `PHASE5...:14,136` 的“resolve-default / ScopeBadge”目标存在偏差。

---

## 第 6 章：Trace 团队物理分治、冷热回读、环境变量占位符与脱敏实况

### 6.1 Trace 路径与全读盘路径

`services/storage/trace_store.py`：

- 路径契约：`build_ref()` `:90-109`，新格式 `{domain}/{stage}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst`；未给 domain/stage 时退化为 `p_{project_id}/...`。
- 团队校验：`_validate_team()` `:58-67`，domain code 只允许 `[a-z0-9_-]`，stage 只允许 `dev|qa`。
- 根目录：`root` `:86-88`；项目根 `_project_root()` `:111-121`；兼容根列表 `_project_roots()` `:123-135`（团队目录 + 历史 `p_*` 目录）。
- `_resolve()` 前缀校验：`:137-174`。
  - 拒绝绝对路径、`..`、非 `.json.zst` 后缀（`:146-155`）。
  - `candidate.resolve().relative_to(root)` 防越界（`:156-161`）。
  - 允许 `p_{project_id}/...`（legacy）或 `{domain}/{stage}/p_{project_id}/...`（team）；否则抛 `Trace 路径项目/团队前缀不匹配`（`:162-173`）。
- `delete_expired()` / `count_expired()`：`:355-381`，遍历 `_project_roots()`；`_iter_trace_files()` `:383-393` 同时收录 `.json.zst` 与 `.tmp.*`；`_delete_expired_sync()` `:407-443` 按 mtime 删除，并自底向上删空目录，删到项目根为止。

### 6.2 全仓 `read_execution_trace` / `hydrate_*` / `load_case_snapshot` 调用方

检索：

```text
grep -R "read_execution_trace|hydrate_execution_detail|hydrate_turns|load_case_snapshot" backend/billing_qa
```

| 调用方 | 调用 | 是否显式传 `domain_code/stage` | 证据 |
| :--- | :--- | :--- | :--- |
| `services/storage/hydrate.py` | `read_execution_trace()` | 是，取 `current_domain_code_var` / `current_project_stage_var` | `hydrate.py:38-45` |
| `api/v1/executions.py` `/raw` | `hydrate_execution_detail()` | 否，依赖请求上下文 | `executions.py:893-910` |
| `api/v1/serializers.py` 详情 | `hydrate_execution_detail()` | 否，依赖请求上下文 | `serializers.py:239-248,277` |
| `api/v1/tasks.py` 导出 | `hydrate_execution_records()` | 否，依赖请求上下文 | `tasks.py:1936-1937` |
| `services/case_flow/service.py` 证据代理 | `hydrate_execution_detail()` | 是，显式设置 owner 的 stage/domain code | `service.py:2266-2281` |
| `services/io/execution_jsonl.py` | 无直接调用；消费已 hydrate 的行 | N/A | 全文无 `hydrate/read_execution_trace` 命中 |
| `services/io/execution_excel.py` | 无直接调用 | N/A | 全文无命中 |
| `services/io/multi_round_report.py` | 无直接调用 | N/A | 全文无命中 |
| `mcp/tools/executions.py` | 不直接读盘；调内部 API `/executions/{id}`、`/raw` | N/A（由 PAT 项目上下文决定） | `mcp/tools/executions.py:93,139` |

`[GAP]`：`load_case_snapshot()` 只有定义（`hydrate.py:123-140`），全仓无调用方；实际详情读取走 `hydrate_execution_detail()` 内联逻辑。该函数是死代码/预留接口。

`[DIFF]`：除 `hydrate.py` 与 `case_flow` 代理外，所有调用方都没有显式传 `domain_code/stage`，完全依赖 `ContextVar`。在 Worker/Cron/测试/离线导出等上下文未正确设置时，`_validate_team()` 返回 `None`，只查历史 `p_*` 目录，新团队目录文件会被当作不存在（进而 `trace_expired=True`）。当前调度器在 `scheduler.py:1108-1110` 设置了 stage/domain，但这是隐式约定，不是类型约束。

### 6.3 文件过期后的返回行为

| 入口 | 行为 | 证据 |
| :--- | :--- | :--- |
| 执行详情 `GET /executions/{id}` | `hydrate_execution_detail()`：ref 存在但文件读不到时 `record.trace_expired=True`，保留 PG 热字段并回查 `test_case_revision`；`ExecutionDetail` 返回 `trace_expired` | `hydrate.py:152-182`；`serializers.py:247-277` |
| `/raw` | 同样 hydrate；响应含 `"trace_expired": bool(...)`、`case_snapshot` 回退、turns 的 request/response（可能为空） | `executions.py:893-925` |
| Excel/JSONL 导出 | 行数据经 `hydrate_execution_records()` 回退 PG，但导出列/JSONL 模块**没有 `trace_expired` 字段** | `tasks.py:1936-1937`；`services/io/*.py` 检索 `trace_expired` 无命中 |
| MCP `get_execution_trace` | 透传 `/executions/{id}` 的 `trace_expired`（`compact_trace` 未删除该字段） | `mcp/tools/executions.py:93-126`；`mcp/formatter.py:242-287` |
| MCP `get_execution_raw_excerpt` | 读取 `/raw` 的 `trace_expired`，在 `data.trace_expired` 与 summary 中透传 | `mcp/tools/executions.py:139-193` |

`[GAP]`：导出链路没有把 `trace_expired` 暴露给使用者；导出文件看起来与正常 PG 回退数据一致，无法区分“冷文件已过期”。

### 6.4 `{{VAR}}` 渲染与密钥脱敏

`services/capability/placeholders.py`：

- `render_env_placeholders()`：递归处理 str/dict/list/tuple；未找到的变量保留原 `{{VAR}}` 文本（`:12-29`）。
- `find_placeholder_names()`：递归收集占位符名（`:32-47`）。
- `redact_secrets()`：递归替换为 `***REDACTED***`；**短密钥最小长度保护存在**：`cleaned = {str(item) for item in secrets if item and len(str(item)) >= 4}`（`:50-69`）。
  - `[DIFF]`：长度 <4 的密钥不会脱敏；这是有意的保护阈值，但意味着极短密钥仍可能出现在 Trace/日志中。

数据源探活 vs Capability 取证：

- 数据源探活 `POST /data-sources/{id}/probe` 接收 `environment_id`，读取该环境的 `EnvContext.variables` 并传给 `probe_data_source()`：`api/v1/capabilities.py:257-285`；`service.py:24-55`。
- 前端 `OpsView.vue` 有“探活环境”下拉，传 `environment_id`：`:683-688,1735-1746`。
- Capability 取证 `POST /capabilities/{id}/evidence` 的 `CapabilityExecuteRequest` **没有 `environment_id` 字段**：`schemas/ops.py:247-254`；后端只从 `case.environment_id` 取环境变量：`api/v1/capabilities.py:494-514`。前端取证表单也没有环境选择，只填 `case_id`：`OpsView.vue:1948-1973`。
  - `[GAP]`：Capability 单独调试/试运行无法直接选择 `environment_id` 渲染 `{{VAR}}`；只能依赖用例已绑定环境，否则 `env_vars={}`，`build_executor()` 对未解析占位符抛 `MISSING_ENV_VAR`（`services/capability/factory.py:29-36`）。
- MCP `probe_source` 调 `/data-sources/{id}/probe` 时未转交 `environment_id`（`mcp/tools/ops.py:253-257`），因此 MCP 侧无法注入环境变量。

脱敏覆盖面：

- `turn_trace.final_answer` 在 PG 落库前：先 `redact_secrets`，再截断 1000 字：`services/engine/executor.py:1038-1053`。
- `execution_record.error_message` 主执行路径：`redact_secrets(outcome.error_message, secrets)` 后写库：`executor.py:1135-1157`；异常路径 `executor.py:1263-1285` 也先脱敏。
- `[DIFF]`：并非所有 `execution_record.error_message` 写入都经过脱敏。`services/engine/queue.py:713-728` 的 `_mark_execution_error()` 直接把 `message[:2000]` 写入；`scheduler.py:1492-1501` 也直接写 `f"{type(exc).__name__}: {exc}"[:2000]`。如果异常文本回显了密钥，仍可能落 PG。

---

## 第 7 章：前端契约对齐、MCP 工具与容器编排同步核查

### 7.1 前端废弃接口扫描

`frontend/src/api/index.ts` 仍保留：

- `pull: ... http.post('/case-flow/pull')`：`:407`
- `syncUpstream: ... http.post('/case-flow/cases/${caseId}/sync-upstream')`：`:412-413`

实际调用方：

- `CasesView.vue:178-180` 的 `openPull()` 只 `toast.error('直接拉取已停用...')`，没有调用 `api.caseFlow.pull`；按钮文案为“等待测试下发”（`:697-703`）。
- `CaseDetailView.vue` 没有 `syncUpstream` 调用；只有 `upstreamDiff`（`:354-366`）、`submitTransferToDev`（`:368-387`）、`submitPromotion`（`:389-417`）。
- 全仓 `grep -R "caseFlow.pull|caseFlow.syncUpstream" frontend/src`：无命中；仅 `api/index.ts` 定义。

`[DIFF]`：前端 API 层仍保留两个已禁用直写端点的方法，属于死代码/误用风险；UI 已改为提示或审批流。

### 7.2 `AppShell.vue` 菜单与徽标

- “晋级评审”菜单项：`name: 'promotions'`，`anyPermissions: ['case_flow:pull','case_flow:promote_submit','case_flow:promote_approve']`：`AppShell.vue:163-173`。
- 可见性只按权限过滤，没有按 `stage` 过滤：`:218-226`。因此 DEV 与 QA 只要拥有任一相关权限都会看到“晋级评审”菜单。
- 徽标 `badgeCount = min(notifications.length, 9)`：`:36-37`；展示在通知铃铛 `:475-478`。没有“待我审批流转单”统计；`notifications` 来自 `api.notifications.list(5)`（`:97-104`），不是 `case_promotion` 待办计数。

`[DIFF]`：菜单没有按阶段显示/隐藏，DEV 也会看到评审入口；实际能否操作由后端 `case_flow:promote_approve` 与目标项目角色决定（`services/case_flow/service.py:135-157`）。

### 7.3 核心页面按钮与权限展示

| 页面 | 关键按钮/逻辑 | 权限/条件 | 证据 |
| :--- | :--- | :--- | :--- |
| `PromotionsView.vue` | “待我审批/我发起的”、方向徽标、批准/退回/拒绝、撤回、查看附带 Trace | `canApprove` = `case_flow:promote_approve`；撤回仅 `box==='outgoing' && status==='PENDING_REVIEW'` | `:29-30,48-52,135-195,237-238,275-276,327-329,435-441` |
| `CasesView.vue` | DEV“等待测试下发”、QA“下发用例给开发”、DEV“申请晋级”、QA“晋级评审工作台” | `canPull`=`case_flow:pull`；`canSubmitPromotion`=`case_flow:promote_submit`；`canApprovePromotion`=`case_flow:promote_approve` | `:51-59,697-725,945-965` |
| `CaseDetailView.vue` | 单条“申请晋级”、QA“下发用例给开发”、上游 Diff | 同上；`canPullUpstream`=`case_flow:pull` | `:69-78,873-896,1613-1652` |
| `OpsView.vue` | 数据源/能力/口径作用域选择与徽标；数据源探活环境；候选“转交开发调试” | `capability:write/read/execute`、`caliber:*`；`transferCandidateToDev` 调 `api.caseFlow.transferCandidate` | `:1591,1633,1701,1764,1851,1894,683-688,1735-1746,420-424,1482-1484` |
| `PromptsView.vue` | “派生私有副本”、`ScopeBadge`、`ScopeSelect`、发布/采纳 | `canManageDomain` = admin 或 QA stage + (`project:manage` 或 `case_flow:promote_approve`)；`auth.can('prompt:write')` | `:82-92,576-579,618-619,642-643,684` |
| `PromptAssetCenter.vue` | “沙盒试用”“发布新版本”“派生私有副本”“发布至业务域共享” | `prompt:write`；发布额外要求 `canPublishDomain`（QA stage + owner/maintainer 等价权限） | `:24-32,64-83` |
| `TraceView.vue` | `trace_expired` 温和提示 | 无额外按钮权限；路由/接口已有 `execution:read` | `:623-628` |

### 7.4 MCP 工具同步核查

`backend/billing_qa/mcp/tools/` 共 7 个模块：`admin、cases、dashboard、executions、infra、ops、tasks`（`mcp/tools/__init__.py:51-69`）。

与用例流转/L2 资产/执行 Trace 相关的工具：

| 工具 | 覆盖 | 是否受非对称 DOMAIN 权限约束 | 证据 |
| :--- | :--- | :--- | :--- |
| `manage_case` | 用例 CRUD + `ai_draft` | 走 HTTP `/cases`，由路由 `case:*` 权限约束；不直接写 L2 | `mcp/tools/cases.py:136-188,448-461` |
| `manage_case_governance` | 事实取证、评审、冻结、回滚 | 走 HTTP `/cases/{id}/...`，由对应权限约束 | `mcp/tools/cases.py:191-229,462-484` |
| `manage_prompt` | Prompt list/get/create/update/delete/create_version/get_version/usage/sandbox | 走 HTTP `/prompts`，写操作由 `prompt:write` + `resolve_scope_target` 约束 | `mcp/tools/infra.py:258-367,461-483` |
| `manage_model` | 模型 list/get/create/update/delete/test/opencode_catalog | 走 HTTP `/models`，写操作由 `model:write` + `resolve_scope_target` 约束 | `mcp/tools/infra.py:170-255,430-459` |
| `manage_caliber` | 口径 CRUD | 走 HTTP `/calibers`，写操作由 `caliber:write` + `resolve_scope_target` 约束 | `mcp/tools/ops.py:29-89,405-427` |
| `manage_capability_and_datasource` | 数据源 CRUD/探活、能力 CRUD/取证 | 走 HTTP `/data-sources`、`/capabilities`；由 `capability:write/execute` + `resolve_scope_target` 约束 | `mcp/tools/ops.py:184-351,454-501` |
| `manage_candidate` | 候选 list/get/create/triage/reject/promote | 走 HTTP `/candidates`；没有 `transfer-to-dev` action | `mcp/tools/ops.py:92-181,429-452` |
| `get_execution_trace` / `get_execution_raw_excerpt` | 执行详情/原始报文 | 走 HTTP `/executions`，由 `execution:read` 约束；raw 透传 `trace_expired` | `mcp/tools/executions.py:86-203,492-536` |

`[GAP]`：

- **没有 case-flow 工具**：MCP 无法发起/审批/撤回/查看流转单，也无法转交候选坏例；`manage_candidate` 只有 promote/reject/triage（`mcp/tools/ops.py:92-181`）。
- **`manage_prompt` 没有 fork / publish-to-domain / domain-candidates / resolve-default**：`mcp/tools/infra.py:258-367` 无这些 action。
- **`probe_source` 不转交 `environment_id`**：`mcp/tools/ops.py:253-257`，无法渲染 `{{VAR}}`。
- L2 写操作虽经 HTTP 后端约束，但 MCP 工具本身不额外校验 `scope`，完全信任调用方 payload 与后端；这符合“单一权限入口”原则，但错误提示会依赖后端。

### 7.5 容器编排

`docker-compose.yml`：

- 共享后端模板 `x-backend-service` 挂载 `trace_data:/data/traces`：`:85-117`，具体卷 `:113-114`。
- `api` 继承：`:185-205`；`worker-qa`：`:208-226`；`worker-dev`：`:229-247`；`cron`：`:250-267`。四者都通过 `<<: *backend-service` 获得同一个 `trace_data:/data/traces`。
- `frontend` 不挂 trace 卷，仅挂 nginx upstream 配置：`:269-299`。

`docker-compose.prod.yml`：

- `x-backend-hardening` 统一 `read_only: true`、`trace_data:/data/traces`、`tmpfs /tmp`、`no-new-privileges`、`cap_drop: ALL`：`:4-17`。
- `api`、`worker-qa`、`worker-dev`、`cron` 均 `<<: *backend-hardening`：`:30-72`。
- `frontend` 单独 `read_only: true` + `/tmp`、`/var/cache/nginx`、`/etc/nginx/conf.d` tmpfs：`:74-92`。

**结论**：四个后端角色的 trace 卷一致；prod 的 `read_only` 对四个后端角色和 frontend 均生效；`db-init` 不挂 trace 卷（不需要）。

---

## 第 8 章：OpenCode 自检发现的偏差与遗留清单

### 8.1 `[GAP]` / `[DIFF]` 汇总（按严重级别）

| 级别 | 类型 | 位置 | 结论 |
| :--- | :--- | :--- | :--- |
| P0 | GAP | `services/case_flow/service.py:1826-1843,2008-2053` | 审批路径未比较 `promotion.submitted_by` 与 `reviewer`；同时属于源/目标项目的用户或管理员可自提自批。`PHASE5...:73` 的“禁止源侧自批”未落实到代码。 |
| P1 | GAP | `services/notifications.py:231-238` | 通知可见性用 `project_id IS NULL` 兜底，导致所有业务域的 DOMAIN 事件都会出现在当前项目通知中；应改为 `project_id IS NULL AND domain_id IS NULL`。 |
| P1 | GAP | `services/case_flow/service.py:1602,1640-1823` | 候选坏例转交后只置 `TRIAGED`；审批合入后未改 `PROMOTED`、未写 `promoted_case_id`，候选闭环未闭合。 |
| P1 | GAP | `services/revision/snapshot.py:12-56,105-119`；`services/facts.py:87-96` | `gold_query` 记录未进入流转快照、Diff、审批合入；仅 `answer_envelope` 的事实状态被间接带走。 |
| P1 | GAP | `api/v1/prompts.py:767-807` | `POST /prompts/{id}/versions` 对 DOMAIN 模板创建新版本时不写 `SysAuditLog`（无 `domain_id` 审计），与“DOMAIN 资产变更全审计”目标不符。 |
| P1 | GAP | `api/v1/prompts.py:251-310,558-677` | DEV 成员没有“申请发布”机制；只有 QA OWNER/MAINTAINER 能读取同域候选并发布。DEV `VIEWER` 在 DEV 上下文调用 publish 会因 `prompt:write` 403。 |
| P1 | GAP | `api/v1/capabilities.py:476-514`；`schemas/ops.py:247-254` | Capability 取证/试运行没有 `environment_id` 入参；前端 `OpsView.vue:1948-1973` 也无环境选择，无法直接渲染 `{{VAR}}`。 |
| P2 | GAP | `services/storage/trace_store.py` 导出链路 | Excel/JSONL 导出不输出 `trace_expired`；`grep -R "trace_expired" backend/billing_qa/services/io` 无命中。 |
| P2 | GAP | `services/storage/hydrate.py:123-140` | `load_case_snapshot()` 全仓无调用方，属死代码/预留接口。 |
| P2 | GAP | `services/engine/queue.py:713-728`；`scheduler.py:1492-1501` | 部分 `execution_record.error_message` 写入未经过 `redact_secrets`；主执行路径已脱敏，但旁路异常仍可能泄露密钥。 |
| P2 | GAP | `services/case_flow/service.py:1413-1429` | 同源 pending 去重是“先查后插”，无数据库部分唯一索引兜底；并发下可重复提交。 |
| P2 | GAP | `services/case_flow/service.py:1396-1489` | `attached_trace_uid` 提交时未校验属于源项目；仅在 evidence-trace 读取时按 source/target 项目过滤，错误 UID 会表现为“无 Trace”。 |
| P2 | DIFF | `models/case_promotion.py:71-76`；`migrations/.../e1a7c3d9b5f2...:134-139` | 模型注释漏 `WITHDRAWN`；数据库无 `status` CHECK 约束，状态集合仅由服务分支维护。 |
| P2 | DIFF | `models/prompt_template.py:56-58` | `template_type` 注释只写 `USER_SIMULATOR / LLM_JUDGE`，实际枚举还有 `CASE_AUTHOR / SELF_CHECK`（`models/enums.py:20-24`）。 |
| P2 | DIFF | `migrations/.../f4c9d2a7b6e1...:38-44,116-136` | “L2 六表三段部分唯一索引”表述不准确：只有五张业务键表有 `platform/domain/project` 三段唯一索引；`prompt_template_version` 只有 `(template_id, version)` 唯一约束。 |
| P2 | DIFF | `core/asset_scope.py:9-13` | 文档字符串写“DOMAIN：平台管理员或当前项目 PROJECT_OWNER”，实现为“同域 QA PROJECT_OWNER/MAINTAINER”；`docs/L2_DOMAIN_SCOPE_DELIVERY.md:16,148` 也写“仅 Owner”。 |
| P2 | DIFF | `services/author/service.py:122-139,149-180`；`services/llm/registry.py:36-42,123-133` | 未使用 `resolve_l2_by_code/resolve_l2_map_by_codes`，而是各自手写 scope 去重/排序；行为基本等价，但与 `docs/L2_DOMAIN_SCOPE_DELIVERY.md:198` 的“已收口”不一致。 |
| P2 | DIFF | `frontend/src/api/index.ts:407,412-413`；`frontend/src/views/CasesView.vue:178-180,697-703` | 前端 API 层仍保留 `/case-flow/pull`、`/sync-upstream` 方法；UI 只提示不再调用，属于死代码。 |
| P2 | DIFF | `frontend/src/components/AppShell.vue:163-173,218-226` | “晋级评审”菜单不按 DEV/QA 阶段过滤，只要拥有任一相关权限就展示；实际操作仍受后端目标项目角色限制。 |
| P2 | DIFF | `frontend/src/api/index.ts:293-298`；`TestCaseDrawer.vue`、`CaseDebugWorkbench.vue` | `resolve-default` 已定义但无页面调用；用例编辑、调试、自检、AI 编写弹窗均不展示 `ScopeBadge`。 |
| P2 | DIFF | `core/context.py:40`；全仓无 `app.current_project_stage` | stage 只存在于 Python ContextVar，不是 PG GUC；RLS 不依赖 stage。若设计文档要求 DB 级 stage 上下文，则未实现。 |

> 关于“自批”的测试覆盖：`backend/tests/test_case_flow_promotion.py:975-981` 确实有一个 `pytest.raises(ForbiddenError)`，但它是在 **QA 项目上下文** 里由 QA Owner 批准 `QA_TO_DEV` 单据，触发的是“只能在目标项目评审”的校验；并没有覆盖“同一用户在目标项目既提交又批准”的场景。因此该测试不能证明 `submitted_by != reviewer` 的防自批逻辑存在。

### 8.2 本次实跑测试结果

本次只读审计未修改业务代码，仅执行了与审计结论直接相关的非破坏性测试：

```text
$ cd backend && python -m pytest -q \
    tests/test_snapshot_diff.py tests/test_trace_storage.py tests/test_mcp_formatter.py
27 passed in 1.25s

$ cd backend && python -m pytest -q \
    tests/test_case_flow_promotion.py tests/test_domain_asset_scope.py
27 passed, 1 warning in 9.18s
```

合计 54 passed。警告为 `billing_qa/models/test_case.py:25` 的 `PytestCollectionWarning: cannot collect test class 'TestCase'`（类名以 Test 开头且带 `__init__`），不影响测试结果。

与交付报告的历史结果对照：

- `PHASE5_GOVERNANCE_DELIVERY_REPORT.md:187-194` 声称 `postgres_rls` 21 passed、全量 702 passed；本次未复跑全量（工作树有 29 个未提交修改，且缺少对应 PG 测试环境），因此不能把历史 702 passed 当作当前工作树的验收结论。
- 本次 54 passed 仅覆盖快照 Diff、Trace 存储、MCP 格式化、用例流转、域资产作用域相关单测；未覆盖上述 GAP 的端到端行为（尤其是自批、候选状态、通知跨域、导出 `trace_expired`）。
