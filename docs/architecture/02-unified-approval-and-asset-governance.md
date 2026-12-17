---
doc_id: FEATURE-02
title: 统一审批中心与全平台资产治理
status: Accepted
version: 2.0.0
updated: 2026-12-07
scope: Approvals / L2 Assets / Case Flow / Environment Governance / MCP / Security
---

# 02 · 统一审批中心与全平台资产治理

本文档为平台 **全平台 8 类资产协作边界、唯一审批表 `approval_request`、11 类审批 Handler、唯一 REST API（`/api/v1/approvals`）、全局审批中心 UI 与 `manage_approvals` MCP 工具** 的唯一权威设计文档。

---

## 1. 全平台 8 类资产协作与共享治理矩阵

### 1.1 四级归属与核心原则（Plan A 术语口径）

> **界面统一归属层级**：`个人（PERSONAL） < 团队（STAGE / Project） < 项目（DOMAIN / AgentDomain） < 平台（PLATFORM）`。下表与审批说明中，后端枚举 `STAGE`/`PROJECT` 对应界面 **「仅本团队 / 团队」**，`DOMAIN` 对应 **「项目共享 / 项目」**，`PLATFORM` 对应 **「平台共享 / 平台」**。

1. **同一把尺子进 L2**：同项目下 DEV 与 QA 团队必须对齐的评判/业务标准进入 L2 三级共享（`PLATFORM 平台共享 / DOMAIN 项目共享 / STAGE 仅本团队`，按 `STAGE > DOMAIN > PLATFORM` 就近解析），作用域创建后不可变（`400 SCOPE_IMMUTABLE`）。
2. **物理连接与密钥强隔离**：指向不同物理数据库或被测服务地址的资产严禁向上共享明文凭据；覆盖更新共享资产时保留目标既有密文，首次新建/共享缺密默认停用。
3. **持权直办自动完结**：已具备目标项目资产写权（`domain:asset_write`）或团队共享环境管理权（`env:manage_shared`）的操作者可直接执行动作（界面按钮为 `共享到项目` / `共享到平台`），并在同一事务内按固定锁序自动完结该资源名下的在途 `PENDING` 审批单。

| 资产类型 | 共享态 / 独立态 | 向上共享或协作入口（UI 动作） | 核心安全与防呆规则 |
| :--- | :--- | :--- | :--- |
| **1. `PromptTemplate`** | `PLATFORM`（平台共享） / `DOMAIN`（项目共享） / `STAGE`（仅本团队） | 无项目写权提 `ASSET_PUBLISH`（`申请项目共享`）；项目升级提 `ASSET_PROMOTE_PLATFORM`（`共享到平台`）；持写权直办（`共享到项目`） | 版本号递增不覆写历史；`source_hash` 含最新 `PromptTemplateVersion.content/variables/changelog`；支持 `复制到本团队 / 同步更新 / 下线停用 / 引用情况` |
| **2. `Caliber`** | `DOMAIN`（项目权威口径）/ `STAGE`（团队迭代草案） | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 跨团队影响面预检（DEV/QA/黄金集用例数）；活跃引用禁止物理删除 |
| **3. `Capability`** | `DOMAIN`（项目共享取数模板）/ `STAGE`（团队草案） | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 提单自动预检绑定 `DataSource.code` 在目标项目/QA 可解析性及 `status == CERTIFIED` 并生成告警；按团队 `DataSource.code` 动态路由 |
| **4. `ModelConfig`** | `PLATFORM` / `DOMAIN`（共享算力）/ `STAGE`（仅本团队实验配置） | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 拒回环地址（`base_url` + `serve_url`）；覆盖保留目标既有密文；新建/共享缺密强制 `is_active=False`（审批通过时支持 `credential_patch` 加密直写目标）；单活角色（`SIMULATOR`/`CASE_AUTHOR`）冲突保护 |
| **5. `TelemetryProvider`** | `PLATFORM` / `DOMAIN`（共享观测底座）/ `STAGE`（仅本团队实验底座） | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 拒回环 `base_url`；覆盖保留目标 `auth_config` 密文；新建/共享无鉴权默认 `is_active=False`，审批通过可 `credential_patch` 或显式 `confirm_no_auth=True` 启用 |
| **6. `DataSource`** | 管理员直接建 `PLATFORM`/`DOMAIN` 公共只读库；常态按 `STAGE`（DEV/QA 团队）同名 `code` 独立配置 | **裁撤向上共享（物理库强隔离，杜绝空壳共享源）** | 仅保留脱敏 `复制到本团队`（Fork，强制清空 `endpoint_url` 与 `auth_config`）、`引用情况`、`下线停用` |
| **7. `Environment`** | 严守 L3 团队隔离，区分 `SHARED`（团队共享）/ `PERSONAL`（仅个人） | 团队内无 `env:manage_shared` 者提 `ENV_SHARE_IN_PROJECT` 审批（`申请团队共享`）转本团队 `SHARED`；跨团队为免审脱敏协议复用（`复用对端配置` / `同步对端配置`）与 QA `allow_dev_debug` 单条调试代理 | 审批页显式列变量键名、敏感变量键名与数量（零明文），防误公开个人账号凭据；`clone-template` 强制清空 `base_url`/密钥/证书且并发重置为 10；`sync-protocol` 绝不覆盖目标 `base_url`/密钥/`max_concurrency`；`allow_dev_debug` 严禁用于批量任务 |
| **8. `TestCase` & `CaseCandidate`** | 严守 L3 团队隔离 | `CASE_PROMOTION`（`提交到 QA`，过五道门禁）与 `CASE_TRANSFER`（`下发到 DEV` / `转交 DEV`，附脱敏 Trace 或坏例候选） | 同血缘首次 `CREATE` 后续 `UPDATE`；双向单在途锁（`PENDING`/`CHANGES_REQUESTED`/`STALE`）；基线乐观锁；`CREATE` 统一重置目标 `status=ACTIVE` 与团队本地字段（`review_status`/`reviewed_by`/`dataset_version`/`owner`/`dedupe_hash`）；`UPDATE` 保留目标 `environment_id`，若契约/语义字段变更则使已 `APPROVED` 评审失效；`QA_GOLDEN` 对纯 DEV 成员盲测过滤，更新默认回落 `QA_BASELINE`（持 `case:tier_golden` 可勾 `preserve_golden`，仍触发评审重审）；软删用例自动使在途流转 `STALE`；坏例候选驳回→`REJECTED`、撤回→`NEW` |

> 批量任务与执行记录/Trace 严禁跨团队共享，仅随流转单经受控代理接口 `GET /api/v1/approvals/{id}/evidence-trace` 只读查看单笔脱敏证据。权限按操作者身份选择校验项目：提单人在**源项目**持 `case:read`、或审批人在**目标项目**持 `case:read` 均可查看，解决 DEV 提单人查看自己证据被 403 的问题。历史直写接口 `/case-flow/pull` 与 `/case-flow/cases/{id}/sync-upstream` 已永久停用；页面通过 `对比 QA 变更` 只读查看差异并可选择 `忽略此版本`。

---

## 2. 唯一审批表 `approval_request` 与状态机

### 2.1 物理模型与索引（`models/approval.py`）

全平台所有审批统一落库单表 **`approval_request`**，操作时间线统一复用 `sys_audit_log`（`resource='approval_request' AND resource_id=:id`）：

- **核心定位列**：`kind`（11 种）、`category`（`ASSET` / `CASE` / `ACCESS`）、`status`（8 状态）、`target_scope`（`PROJECT` / `DOMAIN` / `PLATFORM`）、`source_domain_id`、`source_project_id`、`target_domain_id`、`target_project_id`、`resource_type`、`resource_id`、`resource_code`、`result_resource_id`；
- **防漂移与幂等列**：`source_version`、`source_updated_at`、`source_hash`（脱敏规范化 SHA-256）、`dedupe_key`、`expires_at`、`last_error`；
- **业务载荷列**：`title`、`summary`、`submit_note`、`detail_json`（列表查询默认 `defer`，通过 SQL JSON 投影返回轻量脱敏 `detail_summary`，绝不存明文密钥或未脱敏 PII）；
- **关键索引（7 个）**：
  - `ux_approval_pending_dedupe`：`UNIQUE (dedupe_key) WHERE status = 'PENDING' AND dedupe_key IS NOT NULL`（全平台统一待审防重锁）；
  - `ix_approval_target_project`、`ix_approval_target_domain`、`ix_approval_target_scope`、`ix_approval_requester`、`ix_approval_resource`；
  - `ix_approval_expires`：`(expires_at) WHERE status = 'PENDING' AND expires_at IS NOT NULL`。
- **PostgreSQL `FORCE RLS`（`p_approval_participant`）**：允许 `app.bypass_rls = 'on'`、申请人本人（`requested_by_id = app.current_user_id`）、源/目标团队（`source_project_id` / `target_project_id = app.current_project_id`）、以及目标项目资产维护者（`target_scope = 'DOMAIN' AND target_domain_id = app.current_domain_id AND app.can_write_domain = 'on'`）访问。

### 2.2 统一 8 状态机与合法流转

```mermaid
stateDiagram-v2
    [*] --> FAILED_PRECONDITION: 提交前置门禁未通过（如 CASE 四道门禁失败）
    [*] --> PENDING: 提交成功（扣住 dedupe_key）
    PENDING --> APPROVED: 审批人通过（行锁 + STALE 复核 + 原子执行）
    PENDING --> REJECTED: 审批人拒绝（必填理由）
    PENDING --> CHANGES_REQUESTED: 审批人退回修改（CASE_* / ASSET_PUBLISH）
    PENDING --> WITHDRAWN: 申请人撤回
    PENDING --> STALE: 审批时检测源资产版本/指纹漂移
    PENDING --> EXPIRED: Cron 扫描超过 TTL（默认 14 天；USER_REGISTRATION 不过期）
    CHANGES_REQUESTED --> PENDING: 申请人修改后 resubmit（重新执行校验/门禁并刷新快照）
    STALE --> PENDING: 申请人确认后 resubmit（重新执行校验/门禁并刷新快照）
```

### 2.3 并发与防死锁保证

1. **行锁串行化**：`approve` / `reject` / `request_changes` / `withdraw` / `resubmit` 均使用 `SELECT ... FOR UPDATE` 锁定审批单；
2. **统一加锁顺序（防 `40P01` 死锁）**：审批执行路径与持权直办自动完结路径（含 `asset_collaboration.py` 与 `api/v1/prompts.py`）均先按 `ORDER BY id FOR UPDATE` 锁定同资源 `PENDING` 审批行，再写入/更新目标资产；
3. **防自审 + 超管 Break-Glass**：除 `SYSTEM_ADMIN` 显式传 `break_glass=True`（写专项审计）外，任何用户不得审批自己发起的单据（`403 SELF_APPROVAL_FORBIDDEN`）；
4. **失败不污染终态**：执行失败记录 `last_error` 仅对 `status == 'PENDING'` 生效，审批单保持待审可重试；
5. **过期扫描并发安全**：`expire_overdue()` 使用 `FOR UPDATE SKIP LOCKED` + 条件更新 `WHERE id = :id AND status = 'PENDING'` 且检查 `rowcount == 1`，防止覆写并发中刚通过的审批单。
6. **审批存在性与令牌项目锁（R2-D04）**：对受限个人令牌保留 `403 APPROVAL_PROJECT_LOCKED` 错误码契约以兼容客户端诊断与既有测试；所有读写动作（`approve` / `reject` / `request_changes` / `withdraw` / `resubmit` / 详情 / 证据追踪）均**先校验令牌项目锁与主体可见性，再校验状态 / 类型 / 内容**，确保零状态、类型、内容泄露。数值 ID 的“不存在（404）与越界存在（403）”存在性枚举风险经架构决策接受并在此记录（不统一改为 404）。

---

## 3. 11 类审批类型与四大 Handler 闭环

| Category | `ApprovalKind` | 目标作用域 | 发起前提 | 审批人权限 | 审批通过原子动作 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`ASSET`** | `ASSET_PUBLISH` | `DOMAIN`（项目） | 持当前团队对应模块 `write` 权；源为未停用 `STAGE`（团队）资产 | 源项目 `can_manage_domain_assets`（`DOMAIN` 资产写权 / QA 维护者 / 超管） | 共享或覆盖更新至 `DOMAIN`（项目共享；保留目标密文 / 可选补密 / 单活保护） |
| **`ASSET`** | `ASSET_PROMOTE_PLATFORM` | `PLATFORM`（平台） | 持源项目 `can_manage_domain_assets`；源为未停用 `DOMAIN` 资产 | `SYSTEM_ADMIN` | 共享或覆盖更新至 `PLATFORM`（平台共享；新建缺密默认停用，支持可选补密） |
| **`ASSET`** | `ENV_SHARE_IN_PROJECT` | `PROJECT`（团队） | 环境 `owner_user_id == me` + 持 `environment:write` + **不持** `env:manage_shared` | 同团队 `env:manage_shared` | `visibility: PERSONAL → SHARED`（`STALE` 校验覆盖 `base_url`、全协议模板与 `secret_variable_keys`） |
| **`CASE`** | `CASE_PROMOTION` | `PROJECT`（团队） | DEV 持 `case_flow:promote_submit`（仅 `ACTIVE`）；过五道门禁（契约/模板/14 天 PASS 证据/血缘去重/跨资产私有依赖） | 同项目 QA 持 `case_flow:promote_approve` | 基线乐观锁复核 → 创建/更新 QA 用例 + 契约变更评审失效 + 同步 `GoldQuery`（可选 `preserve_golden`） |
| **`CASE`** | `CASE_TRANSFER` | `PROJECT`（团队） | QA 持 `case_flow:promote_submit`（`ACTIVE`/`DRAFT` 用例或坏例候选） | 同项目 DEV 持 `case_flow:promote_approve` | 基线乐观锁复核 → 创建/更新 DEV 用例 + 候选置 `PROMOTED`（拒绝置 `REJECTED`、撤回置 `NEW`） |
| **`ACCESS`** | `JOIN_PROJECT` | `PROJECT`（团队） | 非该团队成员 | 目标团队 `project:members:manage` | 创建 `ProjectMember`（审批人可覆写同作用域活跃角色并回写 `detail_json`） |
| **`ACCESS`** | `UPGRADE_PROJECT_ROLE` | `PROJECT`（团队） | 团队现有成员 | 目标团队 `project:members:manage` | 升级 `ProjectMember.role_id` |
| **`ACCESS`** | `JOIN_DOMAIN` | `DOMAIN`（项目） | 非该项目成员（支持 `domain_ids` 批量拆单） | 目标项目 `domain:members:manage` | 创建 `DomainMember` |
| **`ACCESS`** | `UPGRADE_DOMAIN_ROLE` | `DOMAIN`（项目） | 项目现有成员 | 目标项目 `domain:members:manage` | 升级 `DomainMember.role_id` |
| **`ACCESS`** | `DOMAIN_REGISTRATION` | `PLATFORM`（平台） | 任意活跃登录用户 | 平台 `domain:manage` | 创建 `AgentDomain`（项目）+ `DEV/QA` `Project`（团队）+ 绑定申请人为 `DOMAIN_OWNER` |
| **`ACCESS`** | `USER_REGISTRATION` | `PLATFORM` | `REGISTRATION_MODE=APPROVAL` 自助注册自动生成（手工补建仅限超管或 `user:write`） | 平台 `user:write` | `SysUser.status: PENDING → ACTIVE`（拒绝则置 `DISABLED` 并递增 `token_version`） |

> **`resubmit` 强约束**：仅申请人本人（`requested_by_id == user.id`）可重新提交，与 `withdraw` 对齐；管理员处理他人申请统一走 `reject` / `request_changes`，与 `_serialize` actions / 前端 UI 一致。`ASSET_*` 与 `ENV_SHARE_IN_PROJECT` 重新执行 `handler.prepare()` 刷新快照与指纹；`ASSET_PUBLISH` 重提保留原 `changelog`，并发撞唯一键时统一返回 `409 Conflict` 而非 500。`CASE_*` 必须重跑四道/三道门禁（`refresh_case_flow_for_resubmit`），门禁未通过直接拦截并保持不可审批状态，杜绝退回/漂移后绕过门禁合入。
>
> **直办自动完结**：持权者直接执行后，同事务完结同资源在途审批单；环境直切 `PERSONAL → SHARED` 自动完结 `ENV_SHARE_IN_PROJECT`，管理员直接添加成员自动完结该用户对该项目的 `JOIN_PROJECT`。

---

## 4. 统一 REST API、前端审批中心与 MCP 工具

### 4.1 唯一 REST API（`/api/v1/approvals`）

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `POST` | `/approvals` | 统一提交审批（按 `kind` 路由至对应 Handler，支持多域/多用例批量拆单；`CASE` 类型 `created[]` 同步返回 `direction`、`action_type`、`source_case_id`、`target_case_id`、`gate_report`） |
| `GET` | `/approvals` | 统一列表（`box=incoming\|outgoing\|history`，SQL 级权限下推 + `COUNT(*)` 分页，返回轻量脱敏 `detail_summary`） |
| `GET` | `/approvals/summary` | 角标与分类计数（SQL `GROUP BY category, kind` 聚合），并返回历史箱归档总条数 `history_total`（与 `box=history` 同口径） |
| `GET` | `/approvals/pending-map` | 批量查询资产列表的待审徽标映射（按逐行可见性过滤，跨租户零泄露；`include_actionable=true` 时同步包含 `CHANGES_REQUESTED` / `STALE`，`test_case` 对同源项目 `case:read` 成员可见） |
| `GET` | `/approvals/{id}` | 审批详情（含脱敏 `detail_json`、`source_preview`、`target_existing_preview` Diff、影响面、门禁报告、`CASE` 字段级 `diff`/`target_case_tier`/`can_preserve_golden`、审计时间线与当前可执行 `actions`） |
| `GET` | `/approvals/{id}/evidence-trace` | `CASE_*` 审批附带执行证据的受控只读代理 |
| `POST` | `/approvals/{id}/approve` | 通过并执行（支持 `approved_role_id`、`preserve_golden`、`overwrite_existing`、`credential_patch`、`confirm_no_auth`、`break_glass`） |
| `POST` | `/approvals/{id}/reject` | 拒绝（必填 `comment`） |
| `POST` | `/approvals/{id}/request-changes` | 退回修改（必填 `comment`） |
| `POST` | `/approvals/{id}/withdraw` | 申请人撤回 |
| `POST` | `/approvals/{id}/resubmit` | 修改后重新提交 |

### 4.2 前端闭环与 MCP 入口

- **全局与团队内审批中心**：顶级路由 `/approvals`（全员及零团队用户可访问）与团队内 `/p/:projectCode/approvals` 复用 `ApprovalBoard.vue` 与 `ApprovalDetailDrawer.vue`；通知 `deep_link`（仅允许站内安全相对路径）直达 `/approvals?id={id}`；WebSocket 收到 `approval.*` 事件自动刷新导航栏待审徽标；
- **业务页按钮互斥**：Prompt / 口径 / 能力 / 模型 / 外部底座 / 环境页统一根据 `canManageDomain` / `env:manage_shared` / `auth.isAdmin` 互斥展示 **「共享到项目」/「共享到平台」** 与 **「申请项目共享」/「申请团队共享」**，并挂载 `pending-map` 待审徽标；用例列表（`CasesView`）与详情（`CaseDetailView`）接入 `pending-map`（覆盖 `PENDING` / `CHANGES_REQUESTED` / `STALE`）阻断重复流转并直达对应审批单（`/approvals?category=CASE&box=outgoing&id={id}`）；抽屉补密输入强制 `type="password"`，切换与关闭时彻底清空表单明文；
- **MCP 工具 `manage_approvals`**：支持 `list / summary / get / get_evidence_trace / submit / approve / reject / request_changes / withdraw / resubmit` 10 个动作；`approve` / `reject` / `request_changes` 强制走两阶段 `confirm_token`（120s 一次性 SHA-256 指纹，绑定用户、令牌、动作、项目与参数），并在 `tools/list` 按令牌 `scopes` 自动裁剪可见性。个人令牌（`PROJECT` / `USER`）只能查看、处置令牌范围（项目锁 / 白名单 / 连接绑定项目）内的审批单；审批服务的决策审计额外记录请求级项目与审批单目标项目。
