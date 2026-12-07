---
doc_id: ARCH-002
title: 多租户隔离、Trace 分治与容器化发布架构设计
status: Accepted
version: 2.0.0
created: 2026-12-03
updated: 2026-12-05
superseded_by: docs/architecture/009-unified-approval-and-asset-governance.md
scope: Backend / PostgreSQL RLS / Trace Storage / Containers / Deployment
---

# ARCH-002：多租户隔离、Trace 分治与容器化发布架构设计

> **职责边界**：本文档是 **PostgreSQL 事务级 RLS、Trace 冷热物理分治、五类进程容器化与零停机蓝绿发布** 的权威规范；**三层 RBAC（`PLATFORM → DOMAIN → PROJECT`）、全平台 8 类资产协作边界、用户自助注册/引导/主管晋升、数据可见性治理与三类 MCP 令牌体系** 统一以 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 为单一真相源，**统一审批表 `approval_request` 与全平台审批闭环** 统一以 [`ARCH-009`](009-unified-approval-and-asset-governance.md) 为单一真相源，本文不重复定义。
> **适用对象**：架构评审、研发/测试协作交接、生产部署运维与后续二次开发参考
> **技术栈基线**：Python 3.12 / FastAPI / SQLAlchemy 2.0（`AsyncSession` + `asyncpg`）/ Alembic / PostgreSQL 16 / Redis 7 / FastMCP 1.x / Nginx 1.27 / Vue 3.5 + TypeScript 5.6 + Pinia + vue-router 4

---

## 1. 总体架构目标与核心设计红线

### 1.1 四大核心设计原则

1. **业务域硬隔离（Domain Isolation）**：不同业务线 Agent（如 `ask-bill` 问账、`ask-plan` 问计、`ask-cause` 问因）在 PostgreSQL 内核层通过 `ENABLE + FORCE ROW LEVEL SECURITY` 强制隔离，除平台全局共享底座外零数据互通。
2. **严格 `1 域 = 1 DEV + 1 QA` 阶段解耦（Stage Decoupling）**：每个业务域下最多存在 1 个开发空间（`DEV`）与 1 个测试空间（`QA`），数据库强制 `UNIQUE(domain_id, stage)`。双方拥有独立的用例库、执行环境、批量任务、执行记录及物理磁盘 Trace 目录，开发调测与正式回归互不污染。
3. **共享语义，绑定连接（Shared Semantics, Bound Infrastructure）**：业务口径、取证能力、数据源模板、领域 4 类 Prompt 与模型配置按 `PLATFORM / DOMAIN / STAGE` 三级治理；`DOMAIN` 层标准由测试负责人或平台管理员维护，底层连接与密钥通过 `{{VAR}}` 占位符随阶段环境动态绑定并全链路脱敏。
4. **零新增中间件 + 长耗时用例必达终态（Zero Extra Middleware & Graceful Drain）**：全系统仅依赖 `FastAPI + PostgreSQL 16 + Redis 7 + Nginx`；后端同一镜像拆分为 `db-init / api / worker-qa / worker-dev / cron` 角色，支持蓝绿 API 切换与 Worker 并存软排空，发版 `< 20s` 返回且绝不中断在途长耗时用例。

### 1.2 架构红线（不可突破）

| 维度 | 强制规范 |
| :--- | :--- |
| **PG 双角色与启动熔断** | 迁移/建库使用表所有者账号 `agenteval`；应用运行时强制使用低权限账号 `agenteval_app`（`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`）。应用启动期执行 `verify_rls_runtime_role()`，检测到 `SUPERUSER` 或 `BYPASSRLS` 直接阻断启动。 |
| **事务级 RLS 与 Fail-Closed** | 严禁会话级 `SET`；全部 GUC 使用 `SELECT set_config(..., true)` 并由 SQLAlchemy `after_begin` 事件覆盖同会话多次 `commit()` 的上下文重放。未设上下文时默认拒绝（读返回 0 行、写抛出权限错误）。 |
| **时间与状态口径** | 全部时间列使用 naive `DateTime` + `agent_eval.db.base.now()`（容器 `TZ=Asia/Shanghai`），入参 ISO 带时区时间统一经 `normalize_local()` 归一化；执行终态为 `PASS`，排队态为 `QUEUED`，任务终止态为 `ABORTED`。 |
| **Expand-and-Contract 迁移** | 零停机发布期严禁破坏性 `DROP COLUMN` 或破坏性改列类型，保障新老 API / Worker 容器并存期前向兼容。 |
| **长耗时用例必达终态** | Worker 进入 `DRAINING` 后停止抢占新用例，**严禁 `task.cancel()`**，持续为在途用例续租直至全部自然进入终态、写库落盘后以退出码 `0` 退场。 |

---

## 2. 系统架构全景图

```mermaid
flowchart TB
    subgraph Client["客户端与外部集成"]
        Browser["Vue 3 SPA 浏览器\n(Tab 独立内存 activeProjectId\n/p/:projectCode/... & /domains & /onboarding & /admin/...)"]
        Agent["外部 AI Agent / CI\n(PROJECT/USER: ae_pat_* | GLOBAL: ae_adm_*)"]
    end

    subgraph Edge["边缘与反向代理层"]
        TLS["宿主机 TLS 网关 (可选)\nHTTPS 443 -> 127.0.0.1:8080"]
        NGX["frontend 容器 (Nginx 1.27 非 root)\nSPA 静态资源 + /api/* + /mcp + /ws/*\n动态加载 upstream_api.inc 蓝绿切换"]
    end

    subgraph App["后端五类进程无状态容器群 (同一非 root 镜像 UID 10001, read_only: true)"]
        API["api (ae-api-{TAG})\nUvicorn 多 Worker\nHTTP / WebSocket / MCP\nINLINE_WORKER_ENABLED=false"]
        WQA["worker-qa (ae-worker-qa-{TAG})\nWORKER_STAGE_FILTER=QA\nrestart: on-failure"]
        WDEV["worker-dev (ae-worker-dev-{TAG})\nWORKER_STAGE_FILTER=DEV\nrestart: on-failure"]
        CRON["cron\n定时计划入队 + 按项目 TTL 清理\n+ 孤儿租约回收"]
        INIT["db-init (一次性容器)\nalembic upgrade head\n+ 幂等建低权限账号与默认种子"]
    end

    subgraph Infra["基础设施层 (零新增中间件)"]
        PG[("PostgreSQL 16\n35 张表 + FORCE RLS\n4-GUC 事务级上下文")]
        RD[("Redis 7\n并发槽位 ZSET / Worker 心跳\n唤醒队列 / 分布式锁 / EventBus")]
        FS[("共享卷 trace_data\n/data/traces/{domain}/{stage}/p_{pid}/...\nZstd 压缩冷数据")]
    end

    Browser --> TLS --> NGX
    Agent --> TLS
    NGX --> API
    INIT -.迁移账号 agenteval.-> PG
    API & WQA & WDEV & CRON -- "低权限 agenteval_app" --> PG
    API & WQA & WDEV & CRON --> RD
    API & WQA & WDEV & CRON --> FS
```

---

## 3. 多租户组织模型与数据分层

### 3.1 三层组织工作空间与控制面模型（`models/workspace.py`）

> 角色权限矩阵与成员入驻/主管晋升流程详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 3、6 节，此处仅列出物理表与库级约束。

| 模型 | 表名 | 关键约束与字段 | 治理语义 |
| :--- | :--- | :--- | :--- |
| **`AgentDomain`** | `agent_domain` | `code` 唯一且**创建后不可修改**；`is_active` | 代表独立业务 Agent（如 `ask-bill`）；停用后其下所有项目访问、令牌、定时任务与 Worker 抢占立即阻断。 |
| **`DomainMember`** | `domain_member` | `UNIQUE(domain_id, user_id)`；`role_id` 指向 `scope='DOMAIN'` 角色 | 业务域级主管/架构师/资产管理员绑定，支持一主多域、零成员直管 `DEV`/`QA` 双项目并写 `DOMAIN` 共享资产。 |
| **`Project`** | `project` | `domain_id` FK(`RESTRICT`)；`code` 唯一；`stage`（`DEV`\|`QA`，创建后不可改）；**`UNIQUE(domain_id, stage)`**；`max_concurrency`；三类留存天数；`is_active` | 严格保证 **`1 域 = 1 DEV + 1 QA`**。默认留存：DEV 14/30/30 天，QA 180/180/180 天。 |
| **`ProjectMember`** | `project_member` | `UNIQUE(project_id, user_id)`；`role_id` 指向 `scope='PROJECT'` 角色 | 决定普通用户在当前项目内的业务权限来源。 |
| **`ProjectInvite`** | `project_invite` | `code_hash`（SHA-256 唯一）、`project_id`、`role_id`、`max_uses`/`used_count`、`expires_at`、`revoked_at` | 项目/域负责人签发的邀请码，支持注册或登录后自助入项。 |
| **`ApprovalRequest`** | `approval_request` | `kind`（11 种）、`status`（统一 8 状态）、`target_scope`、`dedupe_key` 部分唯一索引 `ux_approval_pending_dedupe` | **全平台唯一审批事实表**（见 [`ARCH-009`](009-unified-approval-and-asset-governance.md)），统一承载用例流转、5 类 L2 资产发布/提升、项目内环境转共享、入组/升级、新域注册与自助注册账号审批，取代原分散的 3 张旧审批表。 |
| **`SysApiToken`** | `sys_api_token` | `user_id`、`token_scope`（`PROJECT`\|`USER`\|`GLOBAL`）、可选 `project_id`、`token_hash`（SHA-256 唯一）、非空 `scopes`、naive `expires_at`、`revoked_at` | 用户绑定型三类 API/MCP 令牌（详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 7 节）。 |

### 3.2 四层数据隔离矩阵

| 层级 | 作用域条件 | RLS 策略 | 包含数据表 |
| :--- | :--- | :--- | :--- |
| **L1 平台全局/控制面层** | 不启用 RLS（由应用层三层 RBAC 权限码与归属校验控制） | 无 | `agent_domain`、`domain_member`、`project`、`project_member`、`project_invite`、`sys_api_token`、`sys_user`、`sys_role`、`sys_permission`、`sys_user_role`、`sys_role_permission`、`sys_audit_log`（含可选 `project_id`/`domain_id`）、`grader_eval`、`notification_event` |
| **L2 混合共享层（7 张）** | 三态互斥（`ck_*_scope_exclusive`：`project_id IS NULL OR domain_id IS NULL`）<br>• `PLATFORM`: `pid=NULL, did=NULL`<br>• `DOMAIN`: `pid=NULL, did=D`<br>• `STAGE`: `pid=P, did=NULL` | `p_hybrid_select` + `p_hybrid_write`（含 `app.can_write_domain` 硬校验） | `model_config`、`prompt_template`、`prompt_template_version`、`data_source`、`capability`、`caliber`、`telemetry_provider`（6 张业务键表配三段部分唯一索引，版本表配 `(template_id, version)` 唯一约束） |
| **L3 强隔离业务层（13 张）** | `project_id NOT NULL` | `p_tenant_isolation`（严格匹配 `app.current_project_id`） | `environment`（含 `allow_dev_debug` / `share_template_in_domain`）、`environment_variable`、`test_case`、`test_case_revision`、`gold_query`、`fact_result`、`case_candidate`、`batch_task`、`case_retry_request`、`execution_record`、`turn_trace`、`judge_result`、`maintenance_run` |
| **统一审批参与方隔离表（1 张）** | 申请人、源/目标项目参与方及目标域资产维护者可见 | `p_approval_participant`（详见 [`ARCH-009`](009-unified-approval-and-asset-governance.md#33-索引与-postgresql-rls-策略)） | `approval_request`（含全平台统一待审防重部分唯一索引 `ux_approval_pending_dedupe`） |
| **用户私有通知表（4 张）** | `user_id NOT NULL` | `p_user_owned`（严格匹配 `app.current_user_id`，见 [`ARCH-007`](007-notification-subscriptions-and-agent-loop.md)） | `notification_preference`、`notification_channel`、`notification_subscription`、`notification_delivery` |

---

## 4. 三道纵深数据隔离防线（PG RLS + ORM + 应用层）

### 4.1 四个事务级 PG GUC 变量

每个请求/受控会话通过 `set_config(..., true)` 注入并由 SQLAlchemy `@event.listens_for(Session, "after_begin")` 在每次 `commit()` 后的新事务中自动重放：

| 变量名 | 取值 | 作用 |
| :--- | :--- | :--- |
| `app.bypass_rls` | `'on'` / `'off'` | 仅限受控内部运维/流转/`PLATFORM` 短写入块（`temporary_bypass_rls`），默认 `'off'`。 |
| `app.current_project_id` | 整数字符串 / `''` | 锁定 L3 业务表与 L2 `STAGE` 行读写范围。 |
| `app.current_domain_id` | 整数字符串 / `''` | 锁定 L2 `DOMAIN` 行与 `approval_request` 业务域边界。 |
| `app.can_write_domain` | `'on'` / `'off'` | 仅当当前主体持有对应业务域 `domain:asset_write`（含域成员及 QA 维护/负责人）或非降权平台管理员时为 `'on'`，PG 内核级阻断无权主体改写 `DOMAIN` 共享标准（详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 3.3、4.4 节）。 |
| `app.current_user_id` | 整数字符串 / `''` | 锁定用户私有通知表（`p_user_owned`）与统一审批表申请人本人记录（`p_approval_participant`）。 |

### 4.2 PostgreSQL RLS 策略定义（`agent_eval/db/rls.py`）

```sql
-- 1. L3 强隔离表 (13 张)
CREATE POLICY p_tenant_isolation ON <table> FOR ALL
USING (
  current_setting('app.bypass_rls', true) = 'on'
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
)
WITH CHECK (
  current_setting('app.bypass_rls', true) = 'on'
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
);

-- 2. L2 混合共享表 (6 张)
CREATE POLICY p_hybrid_select ON <table> FOR SELECT
USING (
  current_setting('app.bypass_rls', true) = 'on'
  OR (project_id IS NULL AND domain_id IS NULL)
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
  OR (project_id IS NULL AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer)
);

CREATE POLICY p_hybrid_write ON <table> FOR ALL
USING (
  current_setting('app.bypass_rls', true) = 'on'
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
  OR (
    project_id IS NULL
    AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
    AND current_setting('app.can_write_domain', true) = 'on'
  )
)
WITH CHECK (
  current_setting('app.bypass_rls', true) = 'on'
  OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
  OR (
    project_id IS NULL
    AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
    AND current_setting('app.can_write_domain', true) = 'on'
  )
);

-- 3. 统一审批表 (approval_request，详见 ARCH-009)
CREATE POLICY p_approval_participant ON approval_request FOR ALL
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
WITH CHECK ( ... 同上 ... );
```

### 4.3 ORM 双保险与短作用域 Bypass

1. **`do_orm_execute` 查询拦截**：非 bypass 的 ORM `SELECT` 自动附加 `with_loader_criteria`，作为 PG RLS 外的第二道查询防线。
2. **`before_flush` 写入与删除守卫**：遍历 `[*session.new, *session.dirty, *session.deleted]`，严格校验 `project_id`、`domain_id` 与 `can_write_domain_var`。
3. **`temporary_bypass_rls(session)` 短作用域**：`PLATFORM` 共享资产写入时仅包裹单次落库，`finally` 先无条件复位 4 个 `ContextVar` 再以 `suppress(Exception)` 恢复 PG GUC，防止事务中止覆盖原异常且杜绝请求剩余周期处于 bypass。
4. **HTTP 请求上下文复位**：`main.py` 中 `tenant_context_middleware` 在每个请求进出成对 `set`/`reset` 全部 8 个租户 `ContextVar`。

---

## 5. 权限、令牌与实时通道安全边界

### 5.1 三层 RBAC、数据可见性与三类 MCP 令牌（单一真相源）

* **三层 RBAC（`PLATFORM → DOMAIN → PROJECT`）**：平台级（`SYSTEM_ADMIN` / `PLATFORM_AUDITOR` / `PLATFORM_MEMBER`）、业务域级（`DOMAIN_OWNER` / `DOMAIN_ARCHITECT` / `DOMAIN_ASSET_MANAGER` / `DOMAIN_VIEWER`）与项目级（`PROJECT_OWNER` / `PROJECT_MAINTAINER` / `PROJECT_RUNNER` / `PROJECT_VIEWER`），以及自定义角色与严格作用域隔离规则，统一见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 3 节。
* **字段级密钥、环境、运维与审计可见性**：`PLATFORM` 模型密钥仅 `SYSTEM_ADMIN` 可见、`PERSONAL` 环境密钥仅本人与超管可见、跨租户运维操作走 `require_platform_permission`、审计日志按 `project_id`/`domain_id` 分层收口，详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 5 节。
* **三类用户绑定 API/MCP 令牌**：`PROJECT`（`ae_pat_*` 锁定单项目）、`USER`（`ae_pat_*` 多项目动态权限交集）与 `GLOBAL`（`ae_adm_*` 仅 `SYSTEM_ADMIN` 可签发、显式 scopes + 强制过期时间），详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 7 节与 [`ARCH-003`](003-mcp-integration.md) 第 3 节。

### 5.2 WebSocket 与 EventBus Fail-Closed 通道隔离

* **WS 鉴权与周期复验（`api/v1/ws.py`）**：WebSocket 建连校验账号 `ACTIVE` 状态、`token_version` 以及当前主体对目标项目的有效访问权（支持 `ProjectMember`、`DomainMember` 与平台管理员）；长连接每 20 秒周期复验成员资格、项目与业务域活跃态，失效或顶号时立即主动断开；`/ws/executions/{id}` 兼容 `QUEUED` / `PENDING` / `RUNNING`。
* **EventBus 严格租户隔离（`core/event_bus.py`）**：Redis Pub/Sub 事件到达内存分发器 `EventBus._deliver_task` 时强制执行 Fail-Closed 校验——凡 `event.get("project_id") != allowed_project` 的事件一律静默丢弃，杜绝跨项目任务进度或执行日志串流。

---

## 6. 核心业务治理闭环（存储与运行时契约）

### 6.1 L2 共享资产库级约束与三级就近解析

> 全平台 8 类资产（`ModelConfig` / `PromptTemplate` / `Caliber` / `Capability` / `DataSource` / `Environment` / `TestCase` / `CaseCandidate`）的统一协作、双向同步、脱敏剥离与防越权闭环详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 4 节，此处保留底层数据库与解析约束：

* **作用域不可变（防劫持）**：5 类 L2 资产表（`model_config`、`prompt_template`、`data_source`、`capability`、`caliber`）的 `PUT` 接口始终校验原有 `scope_type` 的写权，传入不同 `scope` 返回 `400 SCOPE_IMMUTABLE`。
* **统一就近优先级**：`core/asset_scope.py`（`resolve_l2_by_code`、`resolve_l2_map_by_codes`、`resolve_default_prompt_by_type`）严格遵循 `STAGE > DOMAIN > PLATFORM`，同优先级按 `max(id)` 取一条，避免 `MultipleResultsFound`；`Capability` 通过 `DataSource.code` 自动按当前阶段就近绑定数据源连接，跨阶段迁移零手改。
* **库级唯一约束**：L2 表以 `ck_*_scope_exclusive` 保证 `project_id` / `domain_id` 互斥；5 张业务键表使用 `uq_*_platform/_domain/_project` 三段部分唯一索引，版本表使用 `(template_id, version)` 唯一约束。回滚至旧版本迁移前需先处理跨作用域同名数据。

### 6.2 `DEV ↔ QA` 双向流转与直写收口

> 双向单血缘并发防冲突、5 重重复流转防呆（零变更守卫 / 基线更新保留 `environment_id` / `QA_GOLDEN` 盲测隔离 / `preserve_golden` 冻结保护 / 撤销与拒绝冷却）详见 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md) 第 4.6 节：

* **数据库与代理防线**：统一审批表 `approval_request` 由 `p_approval_participant` RLS 与统一部分唯一索引 `ux_approval_pending_dedupe` 防并发重复提单；强制目标侧审批、严禁自批（`403 SELF_APPROVAL_FORBIDDEN`）；跨阶段证据通过受控只读代理 `GET /api/v1/approvals/{id}/evidence-trace` 查看，不开放跨项目 Trace 裸读。
* **直写入口收口**：历史直写接口 `/case-flow/pull` 与 `/case-flow/cases/{id}/sync-upstream` 永久停用（返回 `400 DIRECT_PULL_DISABLED` / `400 DIRECT_SYNC_DISABLED`），统一收口至审批流转接口 `/case-flow/promotions` 与 `/case-flow/transfers`。

### 6.3 项目级数据治理（方案 A）与通知隔离

* **数据清理（`api/v1/maintenance.py`、`services/maintenance/cleanup.py`）**：
  * 项目内 `GET /maintenance/retention`、`POST /maintenance/cleanup/preview` 与 `POST /maintenance/cleanup/run`（需项目 `maintenance:write`）强制锁定 `project_id = current_project.id` 并使用项目独立锁 `lock:maintenance:cleanup:p_{pid}`；
  * 全平台定时清理（`cron`）及平台级入口 `POST /ops/maintenance/cleanup/run`（强检平台级权限 `ops:cleanup`，仅 `SYSTEM_ADMIN` 可触达，不可通过 `X-Project-Id` 项目权限绕过）遍历**全部项目（含已停用项目）**，确保停用项目的磁盘 Trace 按 TTL 自动回收；清理条件排除 `QUEUED / RUNNING / PENDING`。
* **统一通知（`api/v1/notifications.py`、`services/notifications.py`）**：
  * 普通项目成员仅可见当前项目及当前业务域的业务通知（晋级、下发、共享资产/Prompt 变更与新版本、入项/建域申请结果）；
  * 全平台账号/角色管理事件（`user.*` / `role.*`）仅平台管理员在 `include_platform=true` 时可见。

### 6.4 Trace 冷热剥离与物理团队分治

* **冷热边界**：PostgreSQL 保留状态、评分、耗时、截断摘要及检索热字段（`execution_record.case_snapshot` 写 SQL `NULL` 回查 `test_case_revision`）；10 个重型调用链字段经 Zstd（级别 3）原子落盘（`.tmp.{uuid}` + `os.replace`）。
* **物理分治目录**：`{TRACE_STORAGE_DIR}/{domain_code}/{stage_lower}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst`（兼容历史 `p_{project_id}/...` 路径），读取强校验前缀防穿越；文件按 TTL 清理后返回 `trace_expired=True` 优雅降级。
* **流式裁剪导出**：`GET /api/v1/tasks/{task_id}/export` 支持 `verdict`、`include`、`compress=gzip` 流式增量压缩；60 秒短时下载票据锁定 `project_id`。
* **脱敏与审计**：环境变量通过 `EnvContext.secret_keys/secret_values` 标记，执行器、能力服务、队列与 Trace 落盘前统一 `redact_secrets`；`SysAuditLog.domain_id` 让 DOMAIN 资产变更与通知在域内双侧可见。

### 6.5 前端多标签页与路由隔离

* `frontend/src/api/client.ts` 使用 Tab 内独立内存变量 `activeProjectId` 注入 `X-Project-Id` 与 WS `project_id`（不再读跨 Tab 共享的 `localStorage['agent_eval_current_project_id']`）；`localStorage['agent_eval_last_project']` 仅作根路径默认跳转记忆。
* `router.ts` 与 `usePermissions.ts` 严格分离三类路由上下文：
  * 项目工作区 `/p/:projectCode/...` 按 `canInProject(code) = auth.isAdmin || workspace.can(code)` 校验（禁止用平台权限越权放行项目页面）；
  * 业务域总览 `/domains` 与自助入项引导中心 `/onboarding` 按对应域/登录态守卫路由；
  * 平台管理面 `/admin/...` 仅按 `auth.canPlatform(code)` 校验；登出同步清空 `workspaceStore`。

---

## 7. 容器化部署与零停机热发布架构

### 7.1 同镜像五类进程编排（`docker-compose.yml` + `deploy/compose/docker-compose.prod.yml`）

| 服务角色 | 镜像与用户 | 启动入口 | 关键资源与安全配置 | 重启与探针策略 |
| :--- | :--- | :--- | :--- | :--- |
| **`db-init`** | `agent-eval/backend` (`agenteval`, UID `10001`) | `init-db` | 使用 `MIGRATION_DATABASE_URL`（`agenteval`）执行迁移、幂等建 `agenteval_app` 与种子；`cap_drop: ALL`、`no-new-privileges` | `restart: "no"`（完成后退出） |
| **`api`** | 同上 | `api`（Uvicorn `--workers ${API_WORKERS:-2}`） | 低权限 `agenteval_app`、`INLINE_WORKER_ENABLED=false`、`read_only: true`、`/tmp` tmpfs 512m、`trace_data:/data/traces`、`ulimits.nofile=65535`、CPU 2 / Mem 2G | `restart: unless-stopped`；HTTP `/health` 探针 |
| **`worker-qa` / `worker-dev`** | 同上 | `worker`（`WORKER_STAGE_FILTER=QA\|DEV`） | 同 `api` 加固基线；按项目窗口函数公平抢占 `QUEUED` + Redis ZSET 三层并发槽位（项目/环境/任务）+ 15s 续租 + 1200s 硬超时 | **`restart: on-failure`**（软排空 `exit 0` 不自动拉起）；PID 1 存活探针 |
| **`cron`** | 同上 | `cron` | 同 `api` 加固基线；CPU 1 / Mem 1G；定时计划通过 `request_task_start()` 写 `QUEUED` 入队（**不在 `cron` 内直跑批量任务**）+ 孤儿回收（回收后发唤醒）+ 按项目 TTL 清理 | `restart: unless-stopped`；PID 1 存活探针 |
| **`frontend`** | `agent-eval/frontend` (`nginx-unprivileged:1.27`, UID 非 root) | Nginx 8080 | `read_only: true`、tmpfs(`/tmp`, `/var/cache/nginx`, `/etc/nginx/conf.d`)、`cap_drop: ALL`、挂载 `./deploy/nginx/upstream_api.inc:ro`、WS/MCP 长连接 `3600s` + `proxy_buffering off` + CSP/安全头 | `restart: unless-stopped`；`/nginx-health` 探针 |
| **`postgres` / `redis`** | `postgres:16-alpine` / `redis:7-alpine` | 内置或通过 `deploy/compose/docker-compose.external-db.yml` 停用切外部托管 | PG 持久化卷 `pg_data`；Redis 强制 `--requirepass`、关闭 RDB/AOF 仅作控制面与缓存 | `restart: unless-stopped`；`pg_isready` / `redis-cli ping` |

### 7.2 零停机蓝绿与 Worker 并存软排空发布流程（`deploy/scripts/release.sh`）

```mermaid
sequenceDiagram
    participant Ops as release.sh
    participant DB as db-init / PG
    participant NGX as frontend (Nginx)
    participant API as ae-api (蓝/绿)
    participant WK as ae-worker-qa/dev (新/旧)

    Ops->>DB: 1. 前置校验 + 元库秒级备份 + 运行 db-init (Expand-and-Contract 迁移)
    Ops->>API: 2. 拉起新版 ae-api-{TAG}-{TS} 并探活 /health
    Ops->>NGX: 3. 原地覆写 upstream_api.inc -> nginx -t && nginx -s reload
    Ops->>API: 4. 优雅停止旧版 ae-api-* 并清理历史已退出 API 容器
    Ops->>WK: 5. 拉起新版 ae-worker-qa/dev-{TAG}-{TS} (WORKER_ID=容器名) 并等待心跳注册
    Ops->>WK: 6. 执行 ops_cli drain-old --keep-worker-id ... 标记全部旧 Worker=DRAINING (支持同 TAG 重发)
    Ops->>NGX: 7. 更新 cron 与 frontend 并健康检查 (< 20s 立即返回)
    Note over WK: 旧 Worker 停止抢占新用例，持续续租直至全部在途长用例自然到达终态，随后 exit 0 退场
```

> **蓝绿容器加固对齐**：`release.sh` 通过 `docker run` 拉起的独立蓝绿 API / Worker 容器，已与 `deploy/compose/docker-compose.prod.yml` 保持完全一致的安全与资源基线（`--read-only`、`--security-opt no-new-privileges:true`、`--cap-drop ALL`、`--cpus`/`--memory` 限额、`json-file` 日志轮转 `20m × 5`、`--ulimit nofile=65535`）；同时前置检查强校验 `DB_APP_PASSWORD`、`DEFAULT_PROJECT_CODE`、`MCP_ALLOW_DEV_BYPASS` 及外部库模式下的 `MIGRATION_DATABASE_URL`。

### 7.3 生产安全环境变量基线（`.env.docker`）

```dotenv
APP_ENV=prod
DEBUG=false
SECRET_KEY=<32位以上强随机密钥，上线后切勿随意更换>
POSTGRES_USER=agenteval
POSTGRES_PASSWORD=<强密码>
DB_APP_USER=agenteval_app
DB_APP_PASSWORD=<强密码>
ENFORCE_RLS_RUNTIME_CHECK=true
REDIS_PASSWORD=<强密码>

# 多租与执行安全硬开关（生产强制）
DEFAULT_PROJECT_CODE=
REGISTRATION_MODE=OPEN_NO_PROJECT   # 可选 OPEN_NO_PROJECT | INVITE_ONLY | ADMIN_ONLY
MCP_ALLOW_DEV_BYPASS=false
INLINE_WORKER_ENABLED=false
API_WORKERS=2
WORKER_MAX_CONCURRENCY=20
ENVIRONMENT_CONCURRENCY_LIMIT=10
CASE_HARD_TIMEOUT_SECONDS=1200

# Trace 存储与清理
TRACE_STORAGE_DIR=/data/traces
TRACE_ZSTD_LEVEL=3
TRACE_INLINE_FALLBACK=true
DEV_ENV_ARCHIVE_DAYS=14
CLEANUP_ENABLED=true
```

---

## 8. 演进边界与横向扩展路径

当前多租户隔离架构与五类进程容器化发布体系均已实现（外部 RDS 双角色迁移、蓝绿容器安全加固与同 TAG 重发软排空、`docker-entrypoint.sh` 探库与生产防呆均已闭环）。面向未来更大规模集群的演进边界如下：

1. **多宿主机 Worker 横向扩容**：当前单宿主机通过 Docker 命名卷 `trace_data:/data/traces` 实现零中间件高吞吐共享落盘；未来若需将 `worker-qa` / `worker-dev` 横向扩容至多台宿主机，将 `trace_data` 切换挂载至企业 NFS / 腾讯云 CFS 即可无缝扩展，应用代码零改造。
2. **托管数据库与 Redis 高可用**：通过叠加 `deploy/compose/docker-compose.external-db.yml` 可一键切换至外部托管 PostgreSQL RDS（同时配置低权限 `DATABASE_URL` 与高权限 `MIGRATION_DATABASE_URL`）与高可用 Redis 集群。
3. **高并发事件总线通道分片（按需演进）**：当前 `EventBus` 使用单条 Redis Pub/Sub 通道 `{prefix}events` 并在内存按 `project_id` 做 Fail-Closed 分发；若未来同时在线租户扩展至上百个且事件吞吐极高，可将 Redis 通道按 `events:p_{project_id}` 分片降低跨进程无效反序列化开销。

---
