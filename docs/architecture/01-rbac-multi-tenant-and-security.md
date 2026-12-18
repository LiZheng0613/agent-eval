---
doc_id: FEATURE-01
title: 权限体系、多租户隔离与安全架构
status: Accepted
version: 3.0.0
updated: 2026-12-07
scope: RBAC / Multi-Tenant / PostgreSQL RLS / Onboarding / Auth / Audit / Security
---

# 01 · 权限体系、多租户隔离与安全架构

本文档为平台 **三层 RBAC 权限体系、多租户组织与 PostgreSQL RLS 纵深隔离、自助入驻引导、字段级密钥保护及审计边界** 的唯一权威设计文档。

---

## 1. 组织工作空间模型与 39 表数据分层

### 1.1 术语对齐与三层组织模型（`models/workspace.py`）

> **Plan A 术语映射规范（界面与文档统一口径，后端 API/DB 保持兼容）**：
> - **面向用户统一四级层级**：`个人（PERSONAL） < 团队（Project / STAGE） < 项目（AgentDomain / DOMAIN） < 平台（PLATFORM）`
> - **内部代码/数据库标识符不变**：`AgentDomain`（表 `agent_domain`、作用域 `DOMAIN`）对应界面中的 **「项目」**；`Project`（表 `project`、`stage = DEV|QA`、作用域 `STAGE`/`PROJECT`）对应界面中的 **「团队」**；`PLATFORM` 对应 **「平台」**。本文在阐述用户概念时统一使用 **团队 / 项目 / 平台**，涉及代码、表名、权限码与枚举值时保留精确标识对照。

平台采用 **`平台（Platform）→ 项目（AgentDomain）→ 团队（Project，DEV/QA）`** 三层组织结构：

| 模型 | 物理表 | 界面名称 | 核心约束与语义 |
| :--- | :--- | :--- | :--- |
| **`AgentDomain`** | `agent_domain` | **项目** | `code` 唯一且创建后不可改；代表独立业务 Agent（如 `ask-bill`）；停用后其下所有团队访问、令牌、定时任务与 Worker 抢占立即阻断 |
| **`DomainMember`** | `domain_member` | **项目成员** | `UNIQUE(domain_id, user_id)`；绑定 `scope='DOMAIN'` 项目角色，支持一主多项目，按 `DEV`/`QA` 自动继承团队权限并治理项目共享资产 |
| **`Project`** | `project` | **团队** | `domain_id` FK(`RESTRICT`)、`code` 唯一、`stage`（`DEV`\|`QA` 创建后不可改）、**`UNIQUE(domain_id, stage)`**（严格保障 `1 项目 = 1 DEV 团队 + 1 QA 团队`）；含 `max_concurrency` 与三类留存天数（默认 DEV 14/30/30 天，QA 180/180/180 天） |
| **`ProjectMember`** | `project_member` | **团队成员** | `UNIQUE(project_id, user_id)`；绑定 `scope='PROJECT'` 团队角色，决定单团队内直属业务权限 |
| **`ProjectInvite`** | `project_invite` | **团队/项目邀请码** | 仅存 SHA-256 `code_hash` 与前缀；支持团队/项目邀请码，`SELECT ... FOR UPDATE` 原子核销防超发。签发者被移出团队/项目、降权、进入非 `ACTIVE` 状态、角色被禁用或绑定项目/域停用时，同事务吊销其签发的未失效邀请码（纯升权不吊销）；核销时再次复核签发者仍活跃且仍具备授予该角色的权限 |
| **`ApprovalRequest`** | `approval_request` | **审批单** | 全平台唯一审批事实表（详见 [`02-unified-approval-and-asset-governance.md`](02-unified-approval-and-asset-governance.md)） |
| **`SysApiToken`** | `sys_api_token` | **API / MCP 令牌** | 用户绑定型三类 API/MCP 令牌（`PROJECT` 团队级 / `USER` 个人多团队 / `GLOBAL` 超管全局）；鉴权仅用 SHA-256 `token_hash`，另存 `enc:v1:` 加密明文供持有人通过 reveal 接口再次查看（本人专属，查看写审计日志，历史令牌无密文需重签） |

### 1.2 全平台 39 张物理表五层隔离矩阵

| 隔离层级 | 表数量 | 作用域与 RLS 策略 | 包含物理表 |
| :--- | :---: | :--- | :--- |
| **L1 平台控制面层** | 14 | 无 RLS；由应用层平台权限码（`require_platform_permission`）与归属校验控制 | `agent_domain`, `domain_member`, `project`, `project_member`, `project_invite`, `sys_api_token`, `sys_user`, `sys_role`, `sys_permission`, `sys_user_role`, `sys_role_permission`, `sys_audit_log`, `grader_eval`, `notification_event` |
| **L2 混合共享资产层** | 7 | 三态互斥约束 `ck_*_scope_exclusive`（`project_id IS NULL OR domain_id IS NULL`）；RLS：`p_hybrid_select` + `p_hybrid_write`（校验 `app.can_write_domain`） | `model_config`, `prompt_template`, `prompt_template_version`, `data_source`, `capability`, `caliber`, `telemetry_provider` |
| **L3 团队强隔离业务层** | 13 | `project_id NOT NULL`；RLS：`p_tenant_isolation`（严格匹配 `app.current_project_id`） | `environment`, `environment_variable`, `test_case`, `test_case_revision`, `gold_query`, `fact_result`, `case_candidate`, `batch_task`, `case_retry_request`, `execution_record`, `turn_trace`, `judge_result`, `maintenance_run` |
| **统一审批参与方隔离表** | 1 | RLS：`p_approval_participant`（申请人 / 源目标团队 / 目标项目维护者） | `approval_request` |
| **用户私有通知层** | 4 | `user_id NOT NULL`；RLS：`p_user_owned`（严格匹配 `app.current_user_id`） | `notification_preference`, `notification_channel`, `notification_subscription`, `notification_delivery` |

---

## 2. 三层 RBAC 权限体系（70 项权限 · 11 个内置角色）

### 2.1 权限目录严格作用域隔离（`core/permissions.py`）

`sys_permission.scope` 严格区分 `PLATFORM`、`DOMAIN`、`PROJECT` 三类，**某作用域角色严禁跨作用域勾选权限码**：

| 作用域 | 分组 | 核心权限码 |
| :--- | :--- | :--- |
| **`PLATFORM`** | 账号与角色 | `user:read`, `user:write`, `user:reset_password`, `role:read`, `role:write`, `role:assign` |
| **`PLATFORM`** | 全局项目与运维 | `domain:manage`, `audit:read`, `grader:run`, `ops:workers:read`, `ops:workers:drain`, `ops:platform:read`, `ops:cleanup` |
| **`PLATFORM`** | 个人自服务通知 | `notification:read`, `notification:subscribe_self`（允许用户 PAT 勾选，服务层强绑 `user_id == current_user.id`） |
| **`DOMAIN`** | 所属项目治理 | `domain:read`, `domain:members:manage`, `domain:projects:manage`（含子团队 `PATCH /workspaces/projects/{id}` 配置调整）, `domain:asset_write` |
| **`PROJECT`** | 团队治理与令牌 | `project:read`, `project:manage`, `project:members:manage`, `project:tokens:self`, `project:tokens:manage` |
| **`PROJECT`** | 大盘 / 用例 / 流转 | `dashboard:read`, `stats:read`, `case:read/create/update/delete/import/export/review/freeze/rollback/debug/tier_golden`, `case_flow:pull/promote_submit/promote_approve` |
| **`PROJECT`** | 任务 / 执行 / 基础设施 | `task:read/create/stop/delete/export`, `execution:read/retry/export/annotate`（`execution:export` 与 `case:export` 共同放行执行记录导出）, `environment:read/write/secret_read`（外部运行底座 TelemetryProvider 共享此组权限）, `env:manage_shared`, `model:read/write/test/secret_read` |
| **`PROJECT`** | 评测资产与清理 | `prompt:read/write/rollback`, `capability:read/write/execute`, `caliber:read/write`, `candidate:read/triage/promote`, `maintenance:read/write` |

### 2.2 11 个内置角色与团队继承机制

#### L0 平台角色（`scope = "PLATFORM"`）

| 角色编码 | 名称 | 权限范围 | 保护规则 |
| :--- | :--- | :--- | :--- |
| `SYSTEM_ADMIN` | 系统管理员 | 隐式全量（穿透全部平台、项目与团队） | 不可改权/禁用/删除；全平台至少保留 1 名活跃超管 |
| `PLATFORM_AUDITOR` | 平台审计员 | `audit:read`, `user:read`, `role:read`, `ops:workers:read`, `ops:platform:read`, `notification:read`, `notification:subscribe_self` | 全平台只读审计与运维观测（含 `/admin/ops` 平台运维页）+ 个人通知订阅，无业务数据写权 |
| `PLATFORM_MEMBER` | 普通平台成员 | `notification:read`, `notification:subscribe_self` | 所有用户默认底座，无任何业务团队越权 |

#### L1 项目角色（`scope = "DOMAIN"`）

`sys_role` 通过 `dev_role_id` / `qa_role_id` 指向活跃 `PROJECT` 团队角色（可为 `NULL` 表示无权进入对应团队），原生支持自定义项目角色（`sync_auth_seed` 保留管理员已自定义的派生关系与权限增删）：

| 角色编码 | 项目级治理权限 | 继承 **DEV 团队** 角色 | 继承 **QA 团队** 角色 | 典型岗位 |
| :--- | :--- | :--- | :--- | :--- |
| `DOMAIN_OWNER` | `domain:read`, `domain:members:manage`, `domain:projects:manage`, `domain:asset_write` | `PROJECT_OWNER` | `PROJECT_OWNER` | 项目负责人 |
| `DOMAIN_QA_LEAD` | `domain:read`, `domain:asset_write` | `PROJECT_VIEWER` | `PROJECT_OWNER` | 测试主管（QA 团队负责人 + 项目共享资产维护 + DEV 团队只读观测） |
| `DOMAIN_DEV_LEAD` | `domain:read` | `PROJECT_OWNER` | `PROJECT_VIEWER` | 开发主管（DEV 团队负责人 + QA 团队只读观测） |
| `DOMAIN_VIEWER` | `domain:read` | `PROJECT_VIEWER` | `PROJECT_VIEWER` | 项目访客（产品 / 架构师跨团队只读） |

#### L2 团队角色（`scope = "PROJECT"`）

| 角色编码 | 核心权限边界 | 典型岗位 |
| :--- | :--- | :--- |
| `PROJECT_VIEWER` | 团队全模块在线只读 + `project:read`；无写权、无导出、无密钥、无 PAT | 团队访客 |
| `PROJECT_RUNNER` | `VIEWER` + 用例/任务/执行/个人环境/Prompt 日常读写、调试、导出、跨团队流转提交 + `project:tokens:self` | 团队成员（开发 / 测试） |
| `PROJECT_MAINTAINER` | `RUNNER` + 审核/冻结/回滚、流转审批、模型/口径/能力维护、团队密钥读取、数据清理；在 QA 团队额外生效 `case:tier_golden`、`env:manage_shared` 与项目共享资产写权 | 团队专家（开发骨干 / QA 审核人） |
| `PROJECT_OWNER` | `MAINTAINER` + `project:manage` + `project:members:manage` + `project:tokens:manage` | 团队负责人 |

### 2.3 实时算权、引用保护与会话失效规则

1. **团队有效权限唯一真相源**（`core/project_scope.py::compute_project_permissions`）：
   - 非受限 `SYSTEM_ADMIN` → 全量权限；
   - 普通用户 → `直属 ProjectMember 权限 ∪ 所属项目 DomainMember 按当前 DEV/QA 团队继承权限 ∪ (非 PAT 保留平台 audit:read) ∪ {"project:read"}`；
   - 无任何命中时 **Fail-Closed 直接返回 `403`**。
2. **自定义角色删除 6 处引用保护**：删除前综合校验 `sys_user_role`、`domain_member`、`project_member`、`sys_role.dev_role_id/qa_role_id`、未吊销 `project_invite`、待审 `approval_request`，任一存在引用返回 `409 Conflict`。
3. **升权零中断、降权秒失效**：
   - 新增授权/升级角色（比较变更前后域 / 派生项目权限集合，纯新增/升权）：实时算权并触发读缓存 `bump_epoch`，**不递增 `token_version`、不吊销历史邀请码、不踢出当前会话**；
   - 停用账号/锁定（含登录失败自动锁定）、降权或移出成员：递增 `token_version`；停用/锁定同事务**永久吊销该用户全部 PAT 与其签发的全部有效邀请码**（重新启用/解锁不复活旧凭据）；降权/移除仅吊销失去成员资格项目的 PAT 与对应范围历史邀请码，并令 WebSocket 在 20s 周期复验内主动断开；
   - 业务域/项目停用（`is_active=false`）：同事务永久吊销绑定该范围的 `PROJECT` PAT 与有效邀请码，并将该范围在途 `PENDING`/`CHANGES_REQUESTED` 审批置为 `STALE`（受控 `bypass` 避免 RLS 漏行），重新启用同样不复活旧凭据。

---

## 3. 三道纵深数据隔离防线（PG RLS + ORM + 应用层）

```mermaid
flowchart LR
    REQ["HTTP / WS / MCP 请求"] --> AUTH["1. 认证与三层 RBAC\nJWT/PAT 实时校验 + 令牌 scopes 交集"]
    AUTH --> CTX["2. 租户上下文中间件\n成对 set/reset ContextVar"]
    CTX --> ORM["3. SQLAlchemy 守卫\ndo_orm_execute 过滤 + before_flush 写校验"]
    ORM --> RLS["4. PostgreSQL FORCE RLS\n低权限账号 agenteval_app (NOBYPASSRLS)\n单条 SQL 注入 5 个事务级 GUC"]
    RLS --> DB[("PostgreSQL 18")]
```

### 3.1 低权限运行时账号与启动熔断

- 表结构迁移由高权限所有者账号（`MIGRATION_DATABASE_URL`，如 `agenteval`）执行；
- `api` / `worker` / `cron` 强制使用低权限运行时账号（`DATABASE_URL`，如 `agenteval_app`：`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`）；
- `ENFORCE_RLS_RUNTIME_CHECK=true` 时，应用启动自动运行 `verify_rls_runtime_role()`，若误配 `SUPERUSER` 或 `BYPASSRLS` 直接熔断拒绝启动。

### 3.2 五个事务级 PostgreSQL GUC 变量

每个 DB 事务在 `after_begin` 事件中通过**单条合并 SQL**（`SELECT set_config(...), ...`）注入 5 个事务级变量（`is_local = true`）：

| GUC 变量 | 作用 |
| :--- | :--- |
| `app.bypass_rls` | 默认 `'off'`；仅 `open_bypass_session()` 与 `temporary_bypass_rls()` 短作用域设为 `'on'`，退出后 `finally` 无条件复位 |
| `app.current_project_id` | 锁定 L3 团队强隔离表与 L2 `STAGE`（仅本团队）行 |
| `app.current_domain_id` | 锁定 L2 `DOMAIN`（项目共享）行与 `approval_request` 项目边界 |
| `app.can_write_domain` | 仅当前主体持有对应项目 `domain:asset_write`（含项目成员及 QA 维护者）或非降权超管时为 `'on'` |
| `app.current_user_id` | 锁定 4 张用户私有通知表（`p_user_owned`）与审批表申请人本人记录（`p_approval_participant`） |

### 3.3 实时通道、前端隔离与字段级安全红线

1. **WebSocket 与 EventBus Fail-Closed 隔离**：
   - `api/v1/ws.py` 建连核验 `ACTIVE` 状态、`token_version` 与目标团队/通知权限，每 20s 周期复验，失效立即断连；
   - `core/event_bus.py` 内存分发强制校验 `event.get("project_id") == allowed_project`（通知帧按 `user_id` 定向分发），阻断跨租户串流。
2. **字段级密钥与 PII 隔离**：
   - **L2 资产密钥**：通过 `can_reveal_asset_secret(user, asset, perm)` 严控——`PLATFORM`（平台共享）密钥仅 `SYSTEM_ADMIN` 可解密；`DOMAIN`（项目共享）密钥仅 `SYSTEM_ADMIN` 与持本项目 `domain:asset_write` 且持 `perm` 者可解密；`STAGE`（仅本团队）按团队写/密钥权控制；
   - **个人环境密钥**：`PERSONAL`（仅个人）环境明文密钥与证书仅 `owner_user_id == user.id` 或 `SYSTEM_ADMIN` 可读；DEV 阶段将 `PERSONAL` 翻转为 `SHARED` 仅允许环境归属人、平台管理员或具备 `env:manage_shared` / `project:manage` 的成员，且同事务自动完结在途 `ENV_SHARE_IN_PROJECT` 审批单；
   - **日志/Trace/快照脱敏**：密码、API Key、Bearer Token、Basic Auth、mTLS 私钥、敏感环境变量在入库、缓存、Trace 落盘、通知载荷与审计中统一脱敏或 Fernet 加密存储；
   - **平台运维接口**：`/ops/*` 使用 `require_platform_permission()`，严禁通过 `X-Project-Id` 团队权限穿透，PAT 恒拒绝；
   - **审计日志边界**：团队态审计仅返回当前团队及同项目共享事件，绝不混入平台全局日志；`PLATFORM_AUDITOR` 仅凭平台 `audit:read` 访问平台级审计。
3. **前端多标签页上下文隔离**：
   - `frontend/src/api/client.ts` 以 Tab 内独立内存变量 `activeProjectId` 注入 `X-Project-Id`；
   - 路由严格区分 `/p/:projectCode/...`（`canInProject`）、`/domains` & `/onboarding` & `/approvals` & `/me`（独立治理壳）、`/admin/...`（`canPlatform`）。

---

## 4. 自助注册、工作空间入驻与三类用户绑定令牌

### 4.1 可配置自助注册（`REGISTRATION_MODE`）

- `OPEN`（默认）：注册即 `ACTIVE`，绑定零业务权限的 `PLATFORM_MEMBER`；
- `APPROVAL`：无邀请码时初始 `PENDING`，同事务自动生成 `USER_REGISTRATION` 审批单（详见文档 02）；携带有效邀请码则直接激活并原子入组；
- `INVITE_ONLY`：必须提供有效团队/项目邀请码，单事务原子完成注册与入组；
- `DISABLED`：关闭自助注册，仅管理员建号。
- **防护**：`POST /auth/register` 施加 IP 固定窗口限流（默认 10 次/小时）；`POST /auth/login` 施加 IP + 用户名限频防密码喷洒；严格忽略客户端传入的 `role_ids` / `status` / `is_admin`；密码须 ≥8 字符且 UTF-8 ≤72 字节（bcrypt 异步哈希）；**密码首尾不得包含空白字符**（后端校验直接 422，前端注册表单同步提示，登录按原文比对，避免注册成功但再次登录失败）。

### 4.2 团队与项目中心（`/onboarding`）与项目总览（`/domains`）

- 零团队用户访问 `/` 自动落入 `/onboarding`：支持 **凭邀请码一键加入**（`POST /workspaces/invites/redeem`，IP 限流 + 行锁核销）、**申请加入或升权团队/项目角色**（支持多项目批量申请，按项目拆单）、**申请新建项目**（至少选择一个团队；审批通过自动创建 `AgentDomain` + 所选 `DEV/QA` 团队 + 任命申请人为 `DOMAIN_OWNER`）；
- 拥有任意 `DomainMember` 或 ≥2 个团队的用户侧边栏自动展示 **项目总览（`/domains`）**，仅聚合当前用户有权访问的团队指标。

### 4.3 三类用户绑定 API / MCP 令牌（`sys_api_token`）

| `scope_type` | 前缀 | 签发资格 | 作用范围与实时校验 |
| :--- | :--- | :--- | :--- |
| **`PROJECT`** | `ae_pat_` | 持 `project:tokens:self` 或 `project:tokens:manage` 的成员 | 锁定单一 `project_id`（单团队）；生效权限 = `实时团队权限 ∩ token.scopes`（剔除 `PAT_FORBIDDEN_PERMISSIONS`）；移出团队即同事务吊销。**MCP 默认推荐**：连接配置自带 `X-Project-Id`，任何跨项目请求头或工具参数都会被拒绝 |
| **`USER`** | `ae_pat_` | 任意已入组用户（至少在 1 个可访问项目持令牌签发资格） | `project_id=NULL`，**新签发时必须声明非空 `allowed_project_ids` 白名单**（存量未声明的令牌保持兼容，跟随本人全部有权项目）；调用时经 `X-Project-Id` / `project_code` 解析目标项目并校验白名单；严禁访问平台管理面（`403 MCP_PLATFORM_FORBIDDEN`） |
| **`GLOBAL`** | `ae_adm_` | **仅 `SYSTEM_ADMIN`**（强制显式非空 `scopes` 与有效期，最长 365 天） | 平台与全团队；每次请求实时校验签发者仍为活跃 `SYSTEM_ADMIN` |

令牌的签发与失效规则（`services/auth/tokens.py`、`services/auth/service.py`）：

- **有效期必填**：新签发的 `PROJECT` / `USER` 令牌必须设置有效期（`expires_in_days` 或 `expires_at`，上限 365 天）；存量无有效期的令牌保持可用。
- **改密即吊销**：管理员重置密码与用户自行修改密码都会在同一事务内吊销该账号全部未吊销令牌，并在审计 `detail` 中记录 `revoked_tokens`。
- **停用/锁定即永久撤回**：账号进入 `DISABLED` / `LOCKED` 等非 `ACTIVE` 状态（含登录失败自动锁定）时，同事务递增 `token_version`、永久吊销全部 PAT 与其签发的有效邀请码并记审计；重新启用/解锁不复活旧 JWT 与旧 PAT。
- **下载票据支持受限 PAT（R3-D02）**：`POST /auth/download-ticket` 恢复对 PAT 签发 60 秒短时下载票据，但票据载荷记录完整受限身份（`is_pat=True`、`token_id`、`user_id`、`token_scope_type`、`project_id`、`allowed_project_ids`、`scopes`）并锁定项目；兑换路径实时回查 DB 校验令牌未吊销/未过期、持有人 `ACTIVE`、项目/域有效，按 `token.scopes` 交集构造受限 `CurrentUser`（绝不还原完整用户身份/角色），再交目标导出端点执行 `require_permission` 与项目锁/白名单校验，实现零提权（受限 PAT 换票访问无权导出仍 403、吊销后立即 401）；`/auth/ws-ticket` 保持对 PAT 返回 403 不变。
- **GLOBAL 令牌的域治理收敛（R2-A05 / A1-08 契约）**：超管全局令牌 `ae_adm_` 的域级权限按 `token.scopes` 与 `DOMAIN_PERMISSION_CODES` 取交集（`domain:*` 通配符可用），并**显式约定**：持有平台级 `domain:manage` scope 时等价于授予 `DOMAIN_PERMISSION_CODES - {"domain:asset_write"}`（即隐式包含 `domain:read`、`domain:members:manage`、`domain:projects:manage`，但**明确不含** `domain:asset_write`；域共享资产维护仍需显式声明 `domain:asset_write` 或 `domain:*`）。`domain:members:manage` 控制域成员管理与对应 ACCESS 审批，`domain:projects:manage` 控制子团队配置调整；未声明且未被 `domain:manage` 隐式覆盖的域权限一律 `403`。`PUT /users/{id}/domain-roles` 批量域角色分配对 `ae_adm_` 令牌使用与单成员接口一致的 `is_domain_role_grantable`（结合 `compute_domain_permissions`）判定，支持新增 / 升权 / 降权 / 移除，同时不得操作平台超管账号或授予超出令牌平台权限的账号角色。
- **令牌不能自举**：任何令牌都不能签发、枚举、吊销令牌或再次查看明文；身份敏感的工作空间接口对个人令牌一律拒绝。
- **个人令牌的项目约束是纵深防御**：除项目解析入口外，统一审批服务与权限计算函数同样按令牌的项目锁 / 白名单裁剪，令牌只能查看、处置其项目范围内的审批单；通知列表/未读数/投递记录/已读/read-all 与通知 WebSocket 初始补推、ack、实时帧均按统一 PAT 项目范围谓词过滤（`PROJECT` 锁单项目、`USER` 按 `allowed_project_ids` 白名单且空集合 fail-closed、`GLOBAL` 保持个人通知全量语义），并收敛 `delivery_kind` 枚举。
- **不回退默认项目**：未绑定项目的 `USER` / `GLOBAL` 令牌（`ae_pat_` / `ae_adm_`）在请求未携带项目头时保持未绑定（项目级接口返回 403，MCP 项目级工具返回 `400 MCP_PROJECT_REQUIRED`），不会落到 `DEFAULT_PROJECT_CODE`。
