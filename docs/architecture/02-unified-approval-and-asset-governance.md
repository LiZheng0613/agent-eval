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

### 1.1 四级归属与核心原则

1. **同一把尺子进 L2**：同域 DEV 与 QA 必须对齐的评判/业务标准进入 L2 三级共享（`PLATFORM / DOMAIN / STAGE`，按 `STAGE > DOMAIN > PLATFORM` 就近解析），作用域创建后不可变（`400 SCOPE_IMMUTABLE`）。
2. **物理连接与密钥强隔离**：指向不同物理数据库或被测服务地址的资产严禁向上共享明文凭据；覆盖更新共享资产时保留目标既有密文，首次新建/提升缺密默认停用。
3. **持权直办自动完结**：已具备目标域写权或共享环境管理权的操作者可直接执行动作，并在同一事务内按固定锁序自动完结该资源名下的在途 `PENDING` 审批单。

| 资产类型 | 共享态 / 独立态 | 向上共享或流转入口 | 核心安全与防呆规则 |
| :--- | :--- | :--- | :--- |
| **1. `PromptTemplate`** | `PLATFORM` 兜底 / `DOMAIN` 标准 / `STAGE` 调优副本 | 无域写权提 `ASSET_PUBLISH`；域升级提 `ASSET_PROMOTE_PLATFORM`；持域写权直办 | 版本号递增不覆写历史；`source_hash` 含最新 `PromptTemplateVersion.content/variables/changelog`；支持 `Fork / Sync / Deprecate / Impact` |
| **2. `Caliber`** | `DOMAIN` 权威口径 / `STAGE` 迭代草案 | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 跨阶段影响面预检（DEV/QA/QA_GOLDEN 用例数）；活跃引用禁止物理删除 |
| **3. `Capability`** | `DOMAIN` 共享取数模板 / `STAGE` 草案 | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 提单自动预检绑定 `DataSource.code` 在目标域/QA 可解析性及 `status == CERTIFIED` 并生成告警；按阶段 `DataSource.code` 动态路由 |
| **4. `ModelConfig`** | `PLATFORM` / `DOMAIN` 共享算力 / `STAGE` 实验配置 | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 拒回环地址（`base_url` + `serve_url`）；覆盖保留目标既有密文；新建/提升缺密强制 `is_active=False`（审批通过时支持 `credential_patch` 加密直写目标）；单活角色（`SIMULATOR`/`CASE_AUTHOR`）冲突保护 |
| **5. `TelemetryProvider`** | `PLATFORM` / `DOMAIN` 共享观测底座 / `STAGE` 实验底座 | `ASSET_PUBLISH` / `ASSET_PROMOTE_PLATFORM` / 持权直办 | 拒回环 `base_url`；覆盖保留目标 `auth_config` 密文；新建/提升无鉴权默认 `is_active=False`，审批通过可 `credential_patch` 或显式 `confirm_no_auth=True` 启用 |
| **6. `DataSource`** | 管理员直接建 `PLATFORM`/`DOMAIN` 公共只读库；常态按 `STAGE` 同名 `code` 独立配置 | **裁撤向上发布 / 提升 / 同步上游**（物理库强隔离，杜绝空壳共享源） | 仅保留脱敏 `Fork`（强制清空 `endpoint_url` 与 `auth_config`）、`impact`、`deprecate` |
| **7. `Environment`** | 严守 L3 项目隔离，区分 `SHARED` / `PERSONAL` | 项目内无 `env:manage_shared` 者提 `ENV_SHARE_IN_PROJECT` 审批转本项目 `SHARED`；跨阶段为免审脱敏协议拉取（`clone-template` / `sync-protocol`）与 QA `allow_dev_debug` 单条调试代理 | 审批页显式列变量键名、敏感变量键名与数量（零明文），防误公开个人账号凭据；`clone-template` 强制清空 `base_url`/密钥/证书且并发重置为 10；`sync-protocol` 绝不覆盖目标 `base_url`/密钥/`max_concurrency`；`allow_dev_debug` 严禁用于批量任务 |
| **8. `TestCase` & `CaseCandidate`** | 严守 L3 阶段隔离 | `CASE_PROMOTION`（DEV→QA 四道门禁）与 `CASE_TRANSFER`（QA→DEV 附脱敏 Trace / 坏例候选转交） | 同血缘首次 `CREATE` 后续 `UPDATE`；双向单在途锁；基线乐观锁；`UPDATE` 保留目标 `environment_id`；`QA_GOLDEN` 对纯 DEV 成员盲测过滤，更新默认回落 `QA_BASELINE`（持 `case:tier_golden` 可勾 `preserve_golden`） |

> 批量任务与执行记录/Trace 严禁跨阶段共享，仅随流转单经受控代理接口 `GET /api/v1/approvals/{id}/evidence-trace` 只读查看单笔脱敏证据。历史直写接口 `/case-flow/pull` 与 `/case-flow/cases/{id}/sync-upstream` 已永久停用。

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
- **PostgreSQL `FORCE RLS`（`p_approval_participant`）**：允许 `app.bypass_rls = 'on'`、申请人本人（`requested_by_id = app.current_user_id`）、源/目标项目（`source_project_id` / `target_project_id = app.current_project_id`）、以及目标域资产维护者（`target_scope = 'DOMAIN' AND target_domain_id = app.current_domain_id AND app.can_write_domain = 'on'`）访问。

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

---

## 3. 11 类审批类型与四大 Handler 闭环

| Category | `ApprovalKind` | 目标作用域 | 发起前提 | 审批人权限 | 审批通过原子动作 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`ASSET`** | `ASSET_PUBLISH` | `DOMAIN` | 持当前项目对应模块 `write` 权；源为未废弃 `STAGE` 资产 | 源域 `can_manage_domain_assets`（`DOMAIN` 资产写权 / QA 维护者 / 超管） | 发布或覆盖更新至 `DOMAIN`（保留目标密文 / 可选补密 / 单活保护） |
| **`ASSET`** | `ASSET_PROMOTE_PLATFORM` | `PLATFORM` | 持源域 `can_manage_domain_assets`；源为未废弃 `DOMAIN` 资产 | `SYSTEM_ADMIN` | 提升或覆盖更新至 `PLATFORM`（新建缺密默认停用，支持可选补密） |
| **`ASSET`** | `ENV_SHARE_IN_PROJECT` | `PROJECT` | 环境 `owner_user_id == me` + 持 `environment:write` + **不持** `env:manage_shared` | 同项目 `env:manage_shared` | `visibility: PERSONAL → SHARED`（`STALE` 校验覆盖 `base_url`、全协议模板与 `secret_variable_keys`） |
| **`CASE`** | `CASE_PROMOTION` | `PROJECT` | DEV 持 `case_flow:promote_submit`；过四道门禁（契约/模板/14 天 PASS 证据/血缘去重） | 同域 QA 持 `case_flow:promote_approve` | 基线乐观锁复核 → 创建/更新 QA 用例 + 同步 `GoldQuery`（可选 `preserve_golden`） |
| **`CASE`** | `CASE_TRANSFER` | `PROJECT` | QA 持 `case_flow:promote_submit`（用例或坏例候选） | 同域 DEV 持 `case_flow:promote_approve` | 基线乐观锁复核 → 创建/更新 DEV 用例 + 候选置 `PROMOTED` |
| **`ACCESS`** | `JOIN_PROJECT` | `PROJECT` | 非该项目成员 | 目标项目 `project:members:manage` | 创建 `ProjectMember`（审批人可覆写同作用域活跃角色并回写 `detail_json`） |
| **`ACCESS`** | `UPGRADE_PROJECT_ROLE` | `PROJECT` | 项目现有成员 | 目标项目 `project:members:manage` | 升级 `ProjectMember.role_id` |
| **`ACCESS`** | `JOIN_DOMAIN` | `DOMAIN` | 非该域成员（支持 `domain_ids` 批量拆单） | 目标域 `domain:members:manage` | 创建 `DomainMember` |
| **`ACCESS`** | `UPGRADE_DOMAIN_ROLE` | `DOMAIN` | 业务域现有成员 | 目标域 `domain:members:manage` | 升级 `DomainMember.role_id` |
| **`ACCESS`** | `DOMAIN_REGISTRATION` | `PLATFORM` | 任意活跃登录用户 | 平台 `domain:manage` | 创建 `AgentDomain` + `DEV/QA` `Project` + 绑定申请人为 `DOMAIN_OWNER` |
| **`ACCESS`** | `USER_REGISTRATION` | `PLATFORM` | `REGISTRATION_MODE=APPROVAL` 自助注册自动生成（手工补建仅限超管或 `user:write`） | 平台 `user:write` | `SysUser.status: PENDING → ACTIVE`（拒绝则置 `DISABLED` 并递增 `token_version`） |

> **`resubmit` 强约束**：`ASSET_*` 与 `ENV_SHARE_IN_PROJECT` 重新执行 `handler.prepare()` 刷新快照与指纹；`CASE_*` 必须重跑四道/三道门禁（`refresh_case_flow_for_resubmit`），门禁未通过直接拦截并保持不可审批状态，杜绝退回/漂移后绕过门禁合入。

---

## 4. 统一 REST API、前端审批中心与 MCP 工具

### 4.1 唯一 REST API（`/api/v1/approvals`）

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| `POST` | `/approvals` | 统一提交审批（按 `kind` 路由至对应 Handler，支持多域/多用例批量拆单） |
| `GET` | `/approvals` | 统一列表（`box=incoming\|outgoing\|processed\|all`，SQL 级权限下推 + `COUNT(*)` 分页，返回轻量脱敏 `detail_summary`） |
| `GET` | `/approvals/summary` | 角标与分类计数（SQL `GROUP BY category, kind` 聚合） |
| `GET` | `/approvals/pending-map` | 批量查询资产列表的待审徽标映射（按逐行可见性过滤，跨租户零泄露） |
| `GET` | `/approvals/{id}` | 审批详情（含脱敏 `detail_json`、`source_preview`、`target_existing_preview` Diff、影响面、门禁报告、审计时间线与当前可执行 `actions`） |
| `GET` | `/approvals/{id}/evidence-trace` | `CASE_*` 审批附带执行证据的受控只读代理 |
| `POST` | `/approvals/{id}/approve` | 通过并执行（支持 `approved_role_id`、`preserve_golden`、`overwrite_existing`、`credential_patch`、`confirm_no_auth`、`break_glass`） |
| `POST` | `/approvals/{id}/reject` | 拒绝（必填 `comment`） |
| `POST` | `/approvals/{id}/request-changes` | 退回修改（必填 `comment`） |
| `POST` | `/approvals/{id}/withdraw` | 申请人撤回 |
| `POST` | `/approvals/{id}/resubmit` | 修改后重新提交 |

### 4.2 前端闭环与 MCP 入口

- **全局与项目内审批中心**：顶级路由 `/approvals`（全员及零项目用户可访问）与项目内 `/p/:projectCode/approvals` 复用 `ApprovalBoard.vue` 与 `ApprovalDetailDrawer.vue`；通知 `deep_link`（仅允许站内安全相对路径）直达 `/approvals?id={id}`；WebSocket 收到 `approval.*` 事件自动刷新导航栏待审徽标；
- **业务页按钮互斥**：Prompt / 口径 / 能力 / 模型 / 外部底座 / 环境页统一根据 `canManageDomain` / `env:manage_shared` / `auth.isAdmin` 互斥展示「直接发布」与「提交发布申请」，并挂载 `pending-map` 待审徽标；抽屉补密输入强制 `type="password"`，切换与关闭时彻底清空表单明文；
- **MCP 工具 `manage_approvals`**：支持 `list / summary / get / get_evidence_trace / submit / approve / reject / request_changes / withdraw / resubmit` 10 个动作；`approve` 强制走两阶段 `confirm_token`（120s 一次性 SHA-256 指纹绑定），并在 `tools/list` 按令牌 `scopes` 自动裁剪可见性。
