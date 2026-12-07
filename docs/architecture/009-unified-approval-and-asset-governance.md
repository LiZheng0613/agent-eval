---
doc_id: ARCH-009
title: 统一审批中心、单表归一与全平台共享态治理架构设计
status: Proposed
version: 1.0.0
created: 2026-12-07
updated: 2026-12-07
scope: Database / Backend / Frontend / Notification / MCP / Audit / Security
supersedes:
  - docs/architecture/001-rbac-asset-governance-and-onboarding.md (旧版分散审批表与 DataSource 向上发布部分)
  - docs/architecture/002-multi-tenant-and-container-architecture.md (旧版 case_promotion / project_join_request / domain_registration_request 表与 RLS 部分)
  - docs/architecture/007-notification-subscriptions-and-agent-loop.md (旧版碎片审批通知事件与 manage_case_flow 审批部分)
---

# ARCH-009：统一审批中心、单表归一与全平台共享态治理架构设计

> **设计前提（Clean-Slate）**：本平台尚未正式发布上线，**不背负历史兼容性包袱**。不做旧表 Adapter 适配层、不做双轨审批 API、不做旧状态码双向翻译、不做历史数据搬迁脚本——直接以**唯一审批表 + 唯一状态枚举 + 唯一审批 API + 唯一审批引擎 + 唯一通知分类**一步到位落地。
>
> **前置基准**：本架构基于 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md)（三层 RBAC）、[`ARCH-002`](002-multi-tenant-and-container-architecture.md)（PostgreSQL 事务级 RLS）、[`ARCH-003`](003-mcp-integration.md)（MCP 协议与两阶段确认）、[`ARCH-006`](006-auth-pipeline-and-telemetry-extensibility.md)（外部运行底座 `TelemetryProvider`）与 [`ARCH-007`](007-notification-subscriptions-and-agent-loop.md)（通知订阅矩阵）演进构建。

---

## 1. 背景、现网痛点与设计目标

### 1.1 全仓盘点发现的 7 大现网缺陷

对照当前源码逐项核查后，既有实现在“共享态资产治理与跨角色审批”上存在 7 处结构性断点与隐患：

1. **审批载体碎片化，共享资产与环境完全悬空**：
   - 原设计分散建设了 `case_promotion`、`project_join_request`、`domain_registration_request` 三张表，以及仅依赖 `sys_user.status='PENDING'` 的自助注册账号审批；
   - L2 共享资产发布/提升与环境转共享没有任何请求表，提交申请只落一条审计日志，**无审批入口、无状态机、不可撤回、不可追踪**。
2. **覆盖发布共享模型 / 外部底座会清空现网密钥（严重事故隐患）**：
   - [`asset_collaboration.py`](../../backend/agent_eval/services/asset_collaboration.py) 中 `publish_asset_to_domain(overwrite=True)` 先将 `api_key_encrypted` / `serve_password_encrypted` / `auth_config` 置为 `None`，再全字段覆写目标资产，**覆盖更新已有域共享资产时会直接清空线上有效密钥导致全组批量任务 401**；
   - 首次新建共享模型/底座在密钥被清空后默认 `is_active=True`，把不可用的破损配置暴露进任务下拉框。
3. **`DataSource` 存在“空壳发布”伪需求**：
   - `DataSource` 强绑定物理库 `endpoint_url` 与 `auth_config`（DEV 连开发库、QA 连测试库）。对其挂载 `publish-to-domain` / `request-publish` / `promote-platform` / `sync-upstream` 并在发布时清空地址与鉴权，只会产出**既无地址又无密码、完全不可用的空壳数据源**。
4. **执行环境（`Environment`）模型错位**：
   - `Environment` 为 L3 项目强隔离表（`StrictProjectScopedMixin`，无 `domain_id`），不存在“业务域共享环境”；
   - 原 `POST /environments/{id}/request-publish` 混淆了“项目内个人环境转共享”与“域协议模板”，借壳发 `asset.domain_updated` 且无执行闭环。
5. **`DOMAIN` 作用域通知存在接收人黑洞**：
   - [`matcher.py`](../../backend/agent_eval/services/notifications/matcher.py) 中 `DOMAIN` 作用域仅查询 `DomainMember`，漏掉了同样具备 `can_manage_domain_assets` 的 **QA 项目 `PROJECT_OWNER` / `PROJECT_MAINTAINER`** 及 **`SYSTEM_ADMIN`**；且缺少 `USER` 定向作用域给申请人发回执。
6. **自助注册账号审批（`USER_REGISTRATION`）孤立**：
   - `REGISTRATION_MODE=APPROVAL` 下的 `PENDING` 账号无通知、不在待审批箱，只能去用户管理页被动翻找。
7. **前端权限按钮错乱与 Prompt 通知死路径**：
   - 模型/口径/能力页同时显示“发布至域”与“申请发布”（普通成员点击前者必报 403）；
   - `TelemetryProvidersPanel.vue` 仅对超管展示“共享给全平台”且允许在 `STAGE` 态点击（后端要求 `DOMAIN`，必报 400），且 `asset_impact` 漏查 `Environment.telemetry_provider_id`；
   - `api/v1/prompts.py` 绕过 `asset_collaboration.py` 独立实现 `request-publish`，导致通用服务里的 Prompt 通知埋点成为死路径；
   - `AppShell.vue` 顶栏徽标仅统计当前项目的用例晋级单。

### 1.2 核心目标（Goals）与非目标（Non-Goals）

**核心目标**：
- **G1 · 六个唯一**：唯一审批表（`approval_request`）、唯一 8 状态枚举、唯一审批引擎（`services/approvals/`）、唯一规范 API（`/api/v1/approvals/*`）、唯一通知审批分类（`CATEGORY_APPROVAL`）、唯一前端审批中心（`/approvals`）与 MCP 审批工具（`manage_approvals`）。
- **G2 · 业务边界合理**：补齐所有真审批断点（含 5 类 L2 资产、项目内环境转共享、自助注册账号），彻底裁撤 `DataSource` 伪发布/同步，不对免审协作制造冗余审批单。
- **G3 · 线上安全底线**：覆盖更新共享资产保留目标既有密钥；新建缺密默认停用并支持审批可选补密；环境转共享显式展示变量键名与敏感变量警示；审批时实时重算三层 RBAC、禁止自审、防 STALE 漂移、全链路零明文密钥与完整 PII。

**非目标**：
- 本期不引入多级会签 / 条件分支 BPM 工作流引擎（保持单级明确审批人模型，由 `ApprovalHandlerRegistry` 留出扩展点）；
- 不对 `TestCase.review_status`（用例质量评审）与 `CaseCandidate`（坏例池分诊）建审批工单；
- 不为尚未发布的旧版分散表/路由保留历史兼容层。

---

## 2. 全平台共享态与审批合理性裁决矩阵

按两条硬准则划清全平台资产与治理边界：
- **准则 A（物理隔离红线）**：强绑定某阶段 IP / 物理库 / 私人账号的实体，严禁跨层向上发布审批；
- **准则 B（真审批 vs 日常操作）**：仅当存在**跨角色 / 跨作用域权责边界**（申请人无权直接生效）才建审批单；持权者直接操作、目标方主动拉取、本阶段内常规分诊不建冗余审批单。

### 2.1 纳入统一审批体系的 11 种 `kind`

| 类别 (`category`) | 审批类型 (`kind`) | 目标作用域 (`target_scope`) | 资源 (`resource_type`) | 发起前提 | 审批人实时权限 | 审批通过原子动作 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `ASSET` | `ASSET_PUBLISH` | `DOMAIN` | `prompt_template`<br>`caliber`<br>`capability`<br>`model_config`<br>`telemetry_provider` | 持对应模块写权；源为本阶段 `STAGE` 私有资产 | 目标域 `domain:asset_write`（含该域 QA 维护者与超管） | 发布或升版 `DOMAIN` 共享资产；**更新保留目标既有密钥**；新建缺密模型/底座默认 `is_active=False` |
| `ASSET` | `ASSET_PROMOTE_PLATFORM` | `PLATFORM` | 同上 5 类 L2 资产 | 持源域 `domain:asset_write`；源为 `DOMAIN` 共享资产 | 平台 `SYSTEM_ADMIN` | 创建 `PLATFORM` 共享资产（剥离源密钥，支持审批人可选补密或默认停用） |
| `ASSET` | `ENV_SHARE_IN_PROJECT` | `PROJECT` | `environment` | 持 `environment:write` 且无 `env:manage_shared`；源为本人 `PERSONAL` 环境 | 目标项目 `env:manage_shared` | 核验未归档且非 STALE → 切为 `visibility='SHARED'` 并清空 `owner_user_id` |
| `CASE` | `CASE_PROMOTION` | `PROJECT` | `test_case` | DEV 侧 `case_flow:promote_submit` | 目标 QA 项目 `case_flow:promote_approve` | 四道门禁 + 乐观锁复核 → 创建/更新 QA 用例、维护 `lineage_key`、支持 `preserve_golden` |
| `CASE` | `CASE_TRANSFER` | `PROJECT` | `test_case` / `case_candidate` | QA 侧 `case_flow:promote_submit` / `candidate:promote` | 目标 DEV 项目 `case_flow:promote_approve` | 乐观锁复核 → 创建/更新 DEV 同血缘用例并保留 DEV 原 `environment_id` |
| `ACCESS` | `JOIN_PROJECT` | `PROJECT` | `project_member` | 非该项目成员的活跃用户 | 目标项目 `project:members:manage` | 写入 `ProjectMember`（审批人可调整 `approved_role_id`） |
| `ACCESS` | `UPGRADE_PROJECT_ROLE` | `PROJECT` | `project_member` | 该项目现有成员 | 目标项目 `project:members:manage` | 更新 `ProjectMember.role_id` |
| `ACCESS` | `JOIN_DOMAIN` | `DOMAIN` | `domain_member` | 非该域成员（支持多域批量拆单） | 目标域 `domain:members:manage` | 写入 `DomainMember`（审批人可调整 `approved_role_id`） |
| `ACCESS` | `UPGRADE_DOMAIN_ROLE` | `DOMAIN` | `domain_member` | 该域现有成员 | 目标域 `domain:members:manage` | 更新 `DomainMember.role_id` |
| `ACCESS` | `DOMAIN_REGISTRATION` | `PLATFORM` | `agent_domain` | 活跃登录用户 | 平台 `domain:manage` | 单事务原子创建 `AgentDomain` + DEV/QA `Project` + 任命申请人为 `DOMAIN_OWNER` |
| `ACCESS` | `USER_REGISTRATION` | `PLATFORM` | `sys_user` | `REGISTRATION_MODE=APPROVAL` 且无邀请码注册时自动生成 | 平台 `user:write` | 激活 `SysUser.status='ACTIVE'`；拒绝置为 `DISABLED` 并递增 `token_version` |

### 2.2 明确裁撤或免审的内容

| 对象 / 操作 | 裁决结论 | 依据 |
| :--- | :--- | :--- |
| **`DataSource` 向上发布 / 提升 / 同步上游** | **彻底裁撤** | 物理地址与库凭据按阶段强隔离，剥离后只能产出不可用空壳。保留：管理员直接建 `DOMAIN`/`PLATFORM` 公共只读源、脱敏 `Fork`、`impact`、`deprecate`。 |
| **`Environment` 跨阶段协议模板复用**（`clone-template` / `sync-protocol`） | **免审保留** | 目标方主动拉取脱敏协议且完整保留本阶段地址与密钥，无需前置审批。 |
| **`Environment` 开启 `allow_dev_debug`** | **免审保留** | DEV 在未开放时不可枚举 QA 环境列表；由 QA `env:manage_shared` 按联调窗口主动开关。 |
| **持权者直接发布 / 提升 / 编辑 / 软废弃共享资产** | **免审直办（前置确认弹窗）** | 持权者直接执行不自审；若该资产存在在途 `PENDING` 审批单，直接发布/采纳时**自动将该审批单置为 `APPROVED` 并通知申请人**。 |
| **`TestCase.review_status`（用例内容评审）** | **保持独立，不建审批单** | 用例自身质量门禁属性，保持在用例详情页直接评审。 |
| **`CaseCandidate`（候选转正 / 拒绝）** | **保持独立，不建审批单** | 运维/测试日常分诊动作（Triage），保持在候选工作台直接操作。 |

---

## 3. 总体架构与单表归一模型

### 3.1 分层架构图

```mermaid
flowchart TB
    subgraph Clients["统一客户端入口"]
        Center["全局审批中心 /approvals & 顶栏徽标"]
        BizUI["资产页 / 环境页 / 用例流转 / 入驻 / 用户页\n(统一调用 /api/v1/approvals 并复用审阅组件)"]
        MCP["MCP manage_approvals (confirm_token)"]
    end

    subgraph API["单一规范 API 层"]
        UnifiedAPI["/api/v1/approvals/*\n唯一提交、查询、详情、决策与撤回入口"]
        AuthReg["POST /api/v1/auth/register\n(APPROVAL 模式内部原子建 USER_REGISTRATION 单)"]
    end

    subgraph Engine["统一审批引擎 services/approvals/"]
        Core["ApprovalService\n状态机 · FOR UPDATE 行锁 · dedupe_key 幂等 · 实时 RBAC · 防自审 · STALE · 审计 · 通知"]
        Registry["ApprovalHandlerRegistry (按 kind 路由)"]
        HAsset["AssetHandler\nASSET_PUBLISH / ASSET_PROMOTE_PLATFORM"]
        HEnv["EnvShareHandler\nENV_SHARE_IN_PROJECT"]
        HCase["CaseFlowHandler\nCASE_PROMOTION / CASE_TRANSFER"]
        HAccess["AccessHandler\nJOIN_* / UPGRADE_* / DOMAIN_REG / USER_REG"]
    end

    subgraph Storage["单一存储与基础设施"]
        DB[("PostgreSQL 唯一审批表\napproval_request (ENABLE + FORCE RLS)")]
        Cron["cron_main.py\n分布式锁过期扫描 (cron:approval-expiry)"]
        Notif["NotificationEvent\nCATEGORY_APPROVAL (PLATFORM/DOMAIN/PROJECT/USER)"]
        Audit["SysAuditLog\napproval.* 统一审计时间线"]
    end

    Center --> UnifiedAPI
    BizUI --> UnifiedAPI
    MCP --> UnifiedAPI
    UnifiedAPI --> Core
    AuthReg --> Core
    Core --> Registry
    Registry --> HAsset & HEnv & HCase & HAccess
    Core --> DB
    Cron --> Core
    Core --> Notif
    Core --> Audit
```

### 3.2 唯一审批表 `approval_request` 结构（`models/approval.py`）

全库仅维护 `approval_request` 一张审批事实表；审批操作历史时间线统一复用 `sys_audit_log`（`resource='approval_request' AND resource_id=:id`），不另建附表。

| 列名 | SQLAlchemy / PG 类型 | 可空 / 默认 | 说明 |
| :--- | :--- | :--- | :--- |
| `id` | `Integer` PK | `NOT NULL` | 审批单全局唯一主键 |
| `kind` | `String(32)` | `NOT NULL` | 11 种审批类型枚举（§2.1） |
| `category` | `String(16)` | `NOT NULL` | `ASSET` / `CASE` / `ACCESS` |
| `status` | `String(24)` | `NOT NULL`, `'PENDING'` | 全系统唯一 8 状态枚举（§4.1） |
| `target_scope` | `String(16)` | `NOT NULL` | `PROJECT` / `DOMAIN` / `PLATFORM` |
| `source_domain_id` | `Integer` FK `agent_domain.id` (`SET NULL`) | `NULL` | 发起业务域 ID |
| `source_project_id` | `Integer` FK `project.id` (`SET NULL`) | `NULL` | 发起项目 ID |
| `target_domain_id` | `Integer` FK `agent_domain.id` (`SET NULL`) | `NULL` | 目标/审批业务域 ID |
| `target_project_id` | `Integer` FK `project.id` (`SET NULL`) | `NULL` | 目标/审批项目 ID |
| `resource_type` | `String(32)` | `NOT NULL` | 资源类型编码 |
| `resource_id` | `Integer` | `NULL` | 源资源主键 |
| `resource_code` | `String(128)` | `NULL` | 源编码（资产 code / `domain_code` / `username` / 用例编码） |
| `result_resource_id` | `Integer` | `NULL` | 审批通过产出的目标资源 ID |
| `source_version` | `Integer` | `NULL` | 提交时源版本号（`version` / `current_version` / `revision`） |
| `source_updated_at` | `DateTime` | `NULL` | 提交时源更新时间 |
| `source_hash` | `String(64)` | `NULL` | 源非敏感字段规范化 JSON 的 SHA-256（**严禁含密钥**） |
| `title` | `String(255)` | `NOT NULL` | 列表展示标题 |
| `summary` | `Text` | `NULL` | 脱敏摘要 |
| `submit_note` | `Text` | `NULL` | 申请人说明 / 申请理由 |
| `detail_json` | `JSON` | `NULL` | 按 `kind` 存放脱敏结构化明细（列表查询 `defer` 延迟加载，借助 PG TOAST 保持列表高速） |
| `requested_by_id` | `Integer` FK `sys_user.id` (`SET NULL`) | `NULL` | 申请人用户 ID |
| `requested_by_name` | `String(64)` | `NOT NULL` | 申请人用户名快照 |
| `reviewer_id` | `Integer` FK `sys_user.id` (`SET NULL`) | `NULL` | 审批人用户 ID |
| `reviewer_name` | `String(64)` | `NULL` | 审批人用户名快照 |
| `review_comment` | `Text` | `NULL` | 审批意见 / 拒绝原因 / 退回意见 |
| `reviewed_at` | `DateTime` | `NULL` | 审批时间（naive 时间，与 `db.base.now()` 一致） |
| `expires_at` | `DateTime` | `NULL` | 过期时间（`NULL` 表示不自动过期） |
| `dedupe_key` | `String(160)` | `NULL` | 全平台唯一待审幂等锁键 |
| `last_error` | `Text` | `NULL` | 执行失败脱敏错误摘要 |
| `created_at` / `updated_at` | `DateTime` | `NOT NULL` | `TimestampMixin` |

### 3.3 索引与 PostgreSQL RLS 策略

**7 个核心索引**：
- `ux_approval_pending_dedupe`：`UNIQUE (dedupe_key) WHERE status = 'PENDING' AND dedupe_key IS NOT NULL`
- `ix_approval_target_project`：`(target_project_id, status, created_at)`
- `ix_approval_target_domain`：`(target_domain_id, status, created_at)`
- `ix_approval_target_scope`：`(target_scope, kind, status, created_at)`
- `ix_approval_requester`：`(requested_by_id, status, created_at)`
- `ix_approval_resource`：`(resource_type, resource_id, status)`
- `ix_approval_expires`：`(expires_at) WHERE status = 'PENDING' AND expires_at IS NOT NULL`

**PostgreSQL RLS（[`db/rls.py`](../../backend/agent_eval/db/rls.py)：`enable_approval_rls`，`ENABLE + FORCE`）**：

```sql
CREATE POLICY p_approval_participant ON approval_request
FOR ALL
USING (
    current_setting('app.bypass_rls', true) = 'on'
    OR requested_by_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
    OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
    OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
    OR (
        target_scope = 'DOMAIN'
        AND target_domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
        AND current_setting('app.can_write_domain', true) = 'on'
    )
)
WITH CHECK (
    current_setting('app.bypass_rls', true) = 'on'
    OR requested_by_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
    OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
    OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
    OR (
        target_scope = 'DOMAIN'
        AND target_domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
        AND current_setting('app.can_write_domain', true) = 'on'
    )
);
```

- **Alembic Clean-Slate 迁移**：在基于 `h3c4d5e6f7a8` 的新迁移中，直接创建 `approval_request`、7 个索引与 `p_approval_participant` RLS 策略，并 `DROP TABLE IF EXISTS case_promotion, project_join_request, domain_registration_request`；同步更新演示种子脚本直接写入 `ApprovalRequest`。
- **全局查询防线**：`/approvals` 与 `/approvals/summary` 在短作用域 `open_bypass_session()` 内先实时计算当前用户的三层 RBAC 可审批项目/域/平台集合，再拼装严格参数化 `WHERE` 条件（Fail-Closed）。

### 3.4 `detail_json` 结构化契约（严禁明文密钥）

| `kind` | `detail_json` 字段 |
| :--- | :--- |
| `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` | `overwrite_existing`, `target_existing_id`, `target_existing_version`, `impact_snapshot`（含 `total` / `dev_cases` / `qa_cases` / `qa_golden_cases` / `env_count`）, `stripped_secret_fields`, `dependency_warnings`, `single_active_conflict`, `changelog`, `source_preview` |
| `ENV_SHARE_IN_PROJECT` | `env_code`, `from_visibility`, `to_visibility`, `api_method`, `api_path`, `variable_keys`, `secret_variable_keys`, `has_basic_auth`, `has_mtls`, `last_health_status`, `last_health_at` |
| `CASE_PROMOTION` / `CASE_TRANSFER` | `direction`, `action_type`, `lineage_key`, `source_candidate_id`, `attached_trace_uid`, `source_snapshot`, `gate_report`, `evidence_snapshot`, `target_version_at_submit`, `preserve_golden` |
| `JOIN_*` / `UPGRADE_*` | `requested_role_id`, `requested_role_code`, `requested_role_name`, `approved_role_id`, `approved_role_code` |
| `DOMAIN_REGISTRATION` | `domain_code`, `domain_name`, `description`, `stages` |
| `USER_REGISTRATION` | `username`, `display_name`, `email_masked`, `phone_masked` |

---

## 4. 统一状态机、幂等锁与并发控制

### 4.1 全系统唯一 8 状态机

```mermaid
stateDiagram-v2
    [*] --> FAILED_PRECONDITION : 前置硬门禁不通过(如用例四道门禁失败)
    [*] --> PENDING : 提交成功并占有 dedupe_key

    PENDING --> APPROVED : approve (行锁 + 实时 RBAC + 防自审 + 非 STALE + 原子执行)
    PENDING --> REJECTED : reject (必填原因)
    PENDING --> CHANGES_REQUESTED : request-changes (CASE_* / ASSET_PUBLISH)
    PENDING --> WITHDRAWN : withdraw (申请人撤回)
    PENDING --> EXPIRED : cron 超时自动过期
    PENDING --> STALE : approve 检出源版本或摘要漂移

    CHANGES_REQUESTED --> PENDING : resubmit (刷新源快照并重新校验 dedupe_key)
    CHANGES_REQUESTED --> WITHDRAWN : withdraw

    STALE --> PENDING : resubmit (确认最新源版本并重新提交)
    STALE --> WITHDRAWN : withdraw

    APPROVED --> [*]
    REJECTED --> [*]
    WITHDRAWN --> [*]
    EXPIRED --> [*]
    FAILED_PRECONDITION --> [*]
```

### 4.2 统一 `dedupe_key` 公式

| `kind` | `dedupe_key` 格式 |
| :--- | :--- |
| `ASSET_PUBLISH` | `ASSET_PUB:{resource_type}:{resource_id}:D:{target_domain_id}` |
| `ASSET_PROMOTE_PLATFORM` | `ASSET_PROM:{resource_type}:{resource_id}:PLATFORM` |
| `ENV_SHARE_IN_PROJECT` | `ENV_SHARE:P:{target_project_id}:E:{resource_id}` |
| `CASE_PROMOTION` / `CASE_TRANSFER` | `CASE_FLOW:D:{target_domain_id}:L:{lineage_key}`（无血缘候选：`CASE_FLOW:CAND:{source_candidate_id}`） |
| `JOIN_PROJECT` / `UPGRADE_PROJECT_ROLE` | `ACCESS:P:{target_project_id}:U:{requested_by_id}` |
| `JOIN_DOMAIN` / `UPGRADE_DOMAIN_ROLE` | `ACCESS:D:{target_domain_id}:U:{requested_by_id}` |
| `DOMAIN_REGISTRATION` | `DOMAIN_REG:{domain_code_lower}` |
| `USER_REGISTRATION` | `USER_REG:{resource_id}` |

### 4.3 并发、回滚与定时过期

- **重复提交防重**：捕获 `ux_approval_pending_dedupe` 唯一约束冲突返回 `409 Conflict`（携带 `existing_approval_id`）；
- **并发防双审**：决策动作全部以 `SELECT ... FOR UPDATE` 锁行复核状态，已终态返回 `409 ALREADY_DECIDED`，已过期返回 `409 EXPIRED`；
- **STALE 持久化**：审批时检测到源资产版本或 `source_hash` 漂移，独立提交 `status='STALE'` 后再返回 `409 APPROVAL_STALE`；
- **执行失败回滚**：Handler 抛出业务异常时事务回滚，审批单维持 `PENDING`，脱敏摘要写入 `last_error` 并记 `approval.execute_failed` 审计；
- **定时过期**：`APPROVAL_TTL_DAYS` 默认 `14` 天（`CASE_*` / `USER_REGISTRATION` 默认不过期 `expires_at=NULL`）；[`cron_main.py`](../../backend/agent_eval/cron_main.py) 新增 `_approval_expiry_loop`（Redis 分布式锁 `cron:approval-expiry`，每 5 分钟批量扫描置 `EXPIRED` 并通知申请人）。

---

## 5. 四大领域 Handler 闭环细则

### 5.1 共享资产 Handler（`ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM`）

覆盖 5 类 L2 资产：`prompt_template`、`caliber`、`capability`、`model_config`、`telemetry_provider`。

- **Prompt 模板**：对比 `PromptTemplateVersion.content` 与 `variables` Diff；通过后写入新 `PromptTemplateVersion` 并对齐源 `forked_from_id/version`；若域负责人在 `domain-candidates` 直接采纳，自动将对应 `PENDING` 审批单置为 `APPROVED` 并通知申请人。
- **业务口径**：展示定义/别名/规则 Diff 与跨阶段影响面；通过后创建或升版 `DOMAIN`/`PLATFORM` 口径。
- **取数能力**：提交/审批时自动预检 `source_code`（若仅绑私有 `source_id` 则解析其 `DataSource.code`）并提示目标域/QA 阶段是否存在同名 `DataSource` 及认证状态；通过后剥离私有 `source_id` 改按 `source_code` 路由。
- **模型配置（防线上事故底线）**：
  1. 提单时拒绝回环地址（`127.0.0.1` / `localhost` / `::1`）；
  2. **更新已有共享模型时强制保留目标既有 `api_key_encrypted` / `serve_password_encrypted`**（同时修复 `asset_collaboration.py` 直接发布路径的同源 Bug），仅审批人显式传入新凭据时才覆盖；
  3. **首次新建共享模型时**：审批人可在通过弹窗中可选填新密钥（服务端实时加密直写目标资产，永不落审批表）；未填密钥则强制以 **`is_active = False`** 落库并提示“待补密后启用”；
  4. 目标作用域已有同单活角色（`SIMULATOR` / `CASE_AUTHOR`）活跃模型时，默认 `is_active = False` 并显式提示。
- **外部运行底座（`TelemetryProvider`）**：
  1. 提单拒绝回环地址；补齐 `asset_impact` 对 `Environment.telemetry_provider_id` 及关联活跃用例的引用统计、补齐 `asset_scope._asset_kind`；
  2. 更新已有共享底座时**保留目标既有 `auth_config`**；首次新建且未填新 `auth_config`（且审批人未勾选“确认免鉴权”）时默认 `is_active = False`。
- **直办接口收口**：`/{asset}/{id}/publish-to-domain` 严格仅允许域写权者直办；`/{asset}/{id}/promote-platform` 严格仅允许 `SYSTEM_ADMIN` 直办（非管理员 403）；彻底移除所有 `/{asset}/{id}/request-publish` 旧端点。

### 5.2 `DataSource` 伪共享裁撤清单

- 后端 [`api/v1/capabilities.py`](../../backend/agent_eval/api/v1/capabilities.py)：`DATASOURCE_SPEC` 仅挂载 `frozenset({"impact", "fork", "deprecate"})`，移除 `publish` / `request_publish` / `promote` / `sync`；
- 前端 [`OpsView.vue`](../../frontend/src/views/OpsView.vue)：移除数据源的“吸收上游 / 发布至域 / 申请发布 / 提升至平台”按钮；
- MCP [`mcp/tools/ops.py`](../../backend/agent_eval/mcp/tools/ops.py)：移除 `data_source` 的 `publish_to_domain` / `request_publish` / `sync`。

### 5.3 执行环境转共享 Handler（`ENV_SHARE_IN_PROJECT`）

- **唯一场景**：项目内无 `env:manage_shared` 成员将本人 `PERSONAL` 环境申请转为本项目 `SHARED` 团队共享环境（持权者直接编辑切换）。
- **审批详情防凭据误公开**：展示接口摘要、最近探活状态，并**醒目列出全部环境变量键名、敏感变量键名列表与数量、是否含 BasicAuth/mTLS**（零明文回显），提醒审批人核对不含申请人私人账号或私人 Token。
- **审批通过执行**：行锁复核审批人持有本项目 `env:manage_shared`、环境未归档且非 STALE → 原子置 `visibility='SHARED'`、`owner_user_id=None`。
- **旧端点清理**：彻底移除 `/environments/{env_id}/request-publish` 及其借壳的 `asset.domain_updated` 通知。

### 5.4 用例流转 Handler（`CASE_PROMOTION` / `CASE_TRANSFER`）

- 完整保留四道门禁、不可变快照 `source_snapshot`、基线乐观锁、血缘双向单在途锁、黄金集盲测与 `preserve_golden`、`UPDATE` 保留目标 `environment_id`；
- 全系统统一状态为 `PENDING` / `FAILED_PRECONDITION` / `APPROVED` / `CHANGES_REQUESTED` / `REJECTED` / `WITHDRAWN`；
- `api/v1/case_flow.py` 仅保留上游基线查询/对比/同步端点，全部审批流转端点收口至 `/api/v1/approvals`。

### 5.5 成员、域与账号注册 Handler（`JOIN_*` / `UPGRADE_*` / `DOMAIN_REGISTRATION` / `USER_REGISTRATION`）

- `JOIN_*` / `UPGRADE_*`（支持多域批量拆单）、`DOMAIN_REGISTRATION` 统一走 `/api/v1/approvals`，彻底移除 `workspaces.py` 中旧的 `/join-requests*`、`/domain-registrations*` 与 `/approvals/pending` 端点；
- `USER_REGISTRATION`：`POST /api/v1/auth/register` 在 `APPROVAL` 模式无邀请码时同事务创建 `SysUser(status='PENDING')` + `ApprovalRequest(kind='USER_REGISTRATION')` 并通知平台 `user:write` 管理员；彻底移除 `/users/{id}/approve` 与 `/users/{id}/reject`；
- `services/auth/service.py:role_usage` 改查 `approval_request` 防误删被在途入组申请引用的角色。

---

## 6. 通知子系统统一升级

### 6.1 修复 `DOMAIN` 通知黑洞 & 新增 `USER` 定向回执

1. **修复 [`matcher.py`](../../backend/agent_eval/services/notifications/matcher.py) 的 `DOMAIN` 候选人与权限判定**：
   - `scope == "DOMAIN"` 且 `required_permission == "domain:asset_write"` 时，候选人与实时验权均对齐 `can_manage_domain_assets`（纳入活跃 `DomainMember` ∪ 该域活跃 QA 项目的维护权限成员 ∪ 全平台活跃 `SYSTEM_ADMIN`）；
   - 其他 `DOMAIN` 权限（如 `domain:members:manage`）纳入活跃 `DomainMember` ∪ `SYSTEM_ADMIN`。
2. **新增 `scope == "USER"`**：
   - 仅定向投递给 `owner_user_id`（校验 `SysUser.status == 'ACTIVE'`，不依赖项目/域权限），确保零项目或权限变更用户仍可收到本人申请回执。

### 6.2 统一通知事件目录（`CATEGORY_APPROVAL = "APPROVAL"`「审批与采纳」）

移除旧的 `case_promotion.*`、`case_transfer.*`、`prompt.publish_requested` 碎片事件，统一注册 13 个规范事件：

| `event_type` | `scope` | `required_permission` | 说明 |
| :--- | :--- | :--- | :--- |
| `approval.case_flow_submitted` | `PROJECT` | `case_flow:promote_approve` | 收到用例晋级 / 下发 / 坏例转交申请 |
| `approval.asset_publish_requested` | `DOMAIN` | `domain:asset_write` | 收到共享资产（Prompt/口径/能力/模型/底座）发布申请 |
| `approval.asset_promote_requested` | `PLATFORM` | `domain:manage` | 收到域共享资产提升至平台申请 |
| `approval.env_share_requested` | `PROJECT` | `env:manage_shared` | 收到个人环境转为项目共享申请 |
| `approval.project_access_requested` | `PROJECT` | `project:members:manage` | 收到项目入组 / 角色升级申请 |
| `approval.domain_access_requested` | `DOMAIN` | `domain:members:manage` | 收到业务域加入 / 角色升级申请 |
| `approval.domain_registration_requested` | `PLATFORM` | `domain:manage` | 收到新业务域注册申请 |
| `approval.user_registration_requested` | `PLATFORM` | `user:write` | 收到新用户自助注册待审账号 |
| `approval.approved` | `USER` | —（`owner_user_id`） | 申请已通过（含资产待补密提醒等） |
| `approval.rejected` | `USER` | —（`owner_user_id`） | 申请已被拒绝（含原因） |
| `approval.changes_requested` | `USER` | —（`owner_user_id`） | 申请被退回修改（含意见） |
| `approval.expired` | `USER` | —（`owner_user_id`） | 申请已超时过期 |
| `approval.withdrawn` | 跟随目标作用域 | 同对应提交通知 | 申请人撤回待审申请 |

所有事件 `payload_json` 统一携带 `approval_id`、`kind`、`status`、`resource_type`、`resource_id`、`deep_link: "/approvals?id={id}"`，`agent_hint.suggested_tools` 统一指向 `("manage_approvals",)`。

---

## 7. 唯一规范 REST API（`/api/v1/approvals`）

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `POST` | `/api/v1/approvals` | 统一提交审批申请（按 `kind` 校验强类型请求体；多域加入支持一次提交批量拆单返回列表） |
| `GET` | `/api/v1/approvals` | 统一审批箱列表：`box=incoming\|outgoing\|history`、`category`、`kind`、`status`、`domain_id`、`project_id`、`keyword`、分页（延迟加载 `detail_json`，每行返回实时 `actions`） |
| `GET` | `/api/v1/approvals/summary` | 顶栏徽标与审批中心计数（`incoming_total`、`outgoing_pending`、`by_category`、`by_kind`） |
| `GET` | `/api/v1/approvals/pending-map` | 按 `resource_type` + `resource_ids` 批量查在途单映射（供各资产/环境页渲染“审批中”徽标） |
| `GET` | `/api/v1/approvals/{id}` | 审批详情（`detail_json` + 实时 Diff + 最新影响面 + 风险警告 + `actions` + 审计时间线） |
| `GET` | `/api/v1/approvals/{id}/evidence-trace` | 用例流转单附带的脱敏执行证据调用链详情 |
| `POST` | `/api/v1/approvals/{id}/approve` | 审批通过并执行（支持 `comment`、`break_glass`、`approved_role_id`、`preserve_golden`、`overwrite_existing`、`credential_patch`、`confirm_no_auth`） |
| `POST` | `/api/v1/approvals/{id}/reject` | 审批拒绝（`comment` 必填） |
| `POST` | `/api/v1/approvals/{id}/request-changes` | 退回修改（`comment` 必填，支持 `CASE_*` / `ASSET_PUBLISH`） |
| `POST` | `/api/v1/approvals/{id}/withdraw` | 申请人撤回（`PENDING` / `CHANGES_REQUESTED` / `STALE`） |
| `POST` | `/api/v1/approvals/{id}/resubmit` | 申请人刷新源快照并重新提交（`CHANGES_REQUESTED` / `STALE`） |

---

## 8. 前端审批中心、业务页闭环与 MCP 工具

### 8.1 前端架构
- **全局审批中心 `/approvals`**（`ApprovalsView.vue` + 可复用 `<ApprovalBoard>` / `<ApprovalDetailDrawer>`）：
  - 所有活跃登录用户可访问；`AppShell.vue` 顶栏徽标读取 `GET /api/v1/approvals/summary` 并随 WebSocket 审批事件实时刷新；通知收件箱点击直达 `/approvals?id={id}`；
  - 详情抽屉按 `kind` 渲染专属审阅区（资产 Diff + 影响面 + 模型/底座可选补密表单；环境转共享变量键名与敏感变量告警卡；用例流转四道门禁 + 快照 Diff + Trace + `preserve_golden`；入组角色调整下拉；新域与脱敏新用户资料），按钮严格由后端 `actions` 控制。
- **业务页瘦身与按钮互斥**：
  - `PromotionsView.vue`：上方保留上游基线同步工具条，下方直接复用 `<ApprovalBoard category="CASE" :project-id="currentProject.id" />`；
  - `SettingsView.vue`（模型 & 环境）、`TelemetryProvidersPanel.vue`、`OpsView.vue`（口径 & 能力；**裁撤数据源共享按钮**）、`PromptsView.vue`：实现“直办 vs 申请”按权限严格互斥 + 确认弹窗 + `pending-map`“审批中”徽标；
  - `OnboardingView.vue` / `ProjectSettingsView.vue` / `DomainsView.vue` / `UsersView.vue`：统一调用 `/api/v1/approvals`，删除各自重复的审批弹窗与状态机代码。

### 8.2 MCP 闭环
- 新增统一工具 **`manage_approvals`**（`list` / `summary` / `get` / `submit` / `approve` [强制 `confirm_token`] / `reject` / `request_changes` / `withdraw` / `resubmit`）；
- `manage_case_flow` 精简为上游基线预览/对比/同步/忽略，审批处置统一由 `manage_approvals` 处理；
- 各资产 MCP 工具移除零散 `request_publish`（统一走 `manage_approvals(action="submit")`），`data_source` 移除 `publish_to_domain` / `sync`。

---

## 9. 安全风险矩阵（Security Risk Matrix）

| 编号 | 风险场景 | 强制缓解措施 | 自动化验证点 |
| :--- | :--- | :--- | :--- |
| **SEC-01** | 权限变更/离职后审批越权 | 审批执行前实时重算三层 RBAC 权限并校验目标项目/域活跃；`PROJECT`/`USER` PAT 禁止审批 `ACCESS` 类申请；MCP `approve` 强制两阶段 `confirm_token` | 降权/移出成员审批旧单返回 403；PAT 审批入组返回 403；无 `confirm_token` 不落库 |
| **SEC-02** | 自我审批绕过 | 拦截 `requested_by_id == reviewer.id` 返回 403；仅 `SYSTEM_ADMIN` 显式传 `break_glass=True` 可放行并强制记审计标记 | 普通/域负责人自审 403；超管默认自审 403，显式 `break_glass` 审计可查 |
| **SEC-03** | 密钥外泄或覆盖清空现网密钥 | `approval_request` 表、详情 API、通知、审计零明文密钥与完整 PII；覆盖发布保留现网密文；新建缺密默认 `is_active=False`；环境转共享列出变量键名与敏感变量数提醒审批人 | 断言 DB/响应/通知/审计不含明文密钥与完整邮箱；覆盖发布原密文字节级不变 |
| **SEC-04** | 源配置漂移误发布与并发双审 | `ux_approval_pending_dedupe` 唯一锁防重提交；`SELECT ... FOR UPDATE` 防双审；源版本/哈希漂移独立落 `STALE` 返回 409 | 并发双提单/双审 1 成 1 409；改源资产后审批返回 409 且落 `STALE` |
| **SEC-05** | SQL 注入 / SSRF / 跨租户越权 | 全程 ORM 参数化查询；`base_url` 经 `net_guard` 校验并拒绝回环地址；`approval_request` 启用低权限 PG `ENABLE + FORCE RLS` + 全局实时 RBAC 硬过滤 | `127.0.0.1` 提单 400；低权限 `agenteval_app` 下跨租户查询 0 泄露 |
| **SEC-06** | 前端 XSS 与不安全交互 | Vue 模板自动转义（严禁 `v-html`）；严禁原生 `alert/confirm/prompt`；通知 `deep_link` 仅允许站内白名单相对路径 | 静态检查无 `v-html`/原生弹窗；注入 `<script>` 原样转义 |

> `TODO(security)`：多审批人会签（Four-Eyes Principle）与外部企业审批流（如钉钉/飞书 OA 回调）待企业 IdP/IM 基础设施接入后按需在 `ApprovalService` 扩展。

---

## 10. 分期实施与验收标准

- **Phase 1（单表底座与核心引擎）**：`ApprovalRequest` 模型 + Clean-Slate Alembic 迁移（建新表、删 3 旧表、启用 RLS）+ `ApprovalService` + 4 大 Handler + `asset_collaboration` 密钥保留与影响面修复 + `DataSource` 裁撤 + Cron 过期扫描 + 种子脚本更新。
- **Phase 2（统一 API、通知与 MCP）**：`/api/v1/approvals/*` 唯一路由 + 删除 20+ 旧审批端点 + `matcher.py` `DOMAIN` 修复 & `USER` scope + `CATEGORY_APPROVAL` 13 个事件 + `manage_approvals` MCP 工具。
- **Phase 3（前端审批中心与全页闭环）**：`/approvals` 审批中心 & 可复用组件 + 顶栏徽标 & 通知深链 + 全部业务页切换统一 API、按钮互斥与“审批中”徽标。

**验收标准**：
- [ ] 全库仅存唯一审批表 `approval_request`（3 张旧表已删），`alembic upgrade / downgrade / check` 全绿，低权限 PG 账号 RLS 跨租户 0 泄露；
- [ ] 全系统统一 8 状态枚举，无 `PENDING_REVIEW` / `GATE_FAILED` / `CANCELLED` 残留；
- [ ] 11 种 `kind` 完整覆盖全生命周期、并发防重/防双审、STALE、防自审、实时重算权限；
- [ ] 覆盖发布保留现网密钥、新建缺密默认停用、回环拦截、环境转共享变量警示、全链路零明文密钥与完整 PII；
- [ ] `DataSource` 伪发布/同步路由、前端按钮、MCP 动作彻底移除；
- [ ] `DOMAIN` 通知覆盖域成员/QA 维护者/超管，`USER` 回执精准送达申请人，前端深链直达 `/approvals?id={id}`；
- [ ] 后端全量 `pytest`（含 `test_unified_approvals.py`）与前端 `npm run build` 全部通过。
