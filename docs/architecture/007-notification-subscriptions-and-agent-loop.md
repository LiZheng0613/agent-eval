---
doc_id: ARCH-007
title: 可插拔通知订阅矩阵、默认 WebSocket 推送与移动端 MCP 闭环架构
status: Proposed
version: 1.0.0
created: 2026-12-06
updated: 2026-12-06
superseded_by: docs/architecture/009-unified-approval-and-asset-governance.md
scope: Backend / Frontend / Notifications / WebSocket / Webhook & SPI Plugins / Personal Center / MCP Loop Closure / Security
---

# ARCH-007：可插拔通知订阅矩阵、默认 WebSocket 推送与移动端 MCP 闭环架构

> **前置依赖**：本文档基于 [`ARCH-001`](001-rbac-asset-governance-and-onboarding.md)（三层 RBAC、`L2` 资产协作与用户绑定型 MCP 令牌）、[`ARCH-002`](002-multi-tenant-and-container-architecture.md)（PG 事务级 RLS）、[`ARCH-003`](003-mcp-integration.md)（FastMCP Streamable HTTP）与 [`ARCH-005`](005-stack-modernization-caching-and-worker-resilience.md)（Valkey / ControlStore / EventBus / Cron 底座）构建。
> **配套开发手册**：[`GUIDE-007`](../guides/007-notification-channel-custom-guide.md)（`GENERIC_WEBHOOK` 模板配置字典、Python SPI 通道插件开发模板、自定义事件与条件规则扩展点、安全红线与零依赖单测模板）。
> **设计哲学**：
> 1. **个人主权与全员升级**：通知能力不再绑定 `audit:read` 审计流水，所有登录用户在**个人中心（`/me`）**自主决定是否接收站内通知、是否开启默认 WebSocket 推送、是否开启外部推送，以及按消息类型逐项勾选订阅矩阵；
> 2. **核心收口 + 可插拔扩展**：「核心仓只交付默认 WebSocket 广播、通用 `GENERIC_WEBHOOK`（声明式模板 + HMAC 签名）与可靠 Outbox 引擎，不在主干硬编码第三方 IM；所有内网特定小助手/网关/规则均通过标准 SPI 点位零侵入接入」；
> 3. **安全载荷与 MCP 实时闭环**：外部推送只含脱敏摘要与路由引导 `agent_hint`，绝不外泄测试正文或凭据；外部助手持用户本人 `ae_pat_*` 令牌通过 `/mcp` 动态切换 `project_id` 并受实时三层 RBAC 与两阶段 `confirm_token` 约束完成闭环操作。

---

## 1. 背景、痛点与核心目标

### 1.1 现有体系三大断点

对照当前仓库实现（[`notifications.py`](../../backend/agent_eval/services/notifications/)、[`ws.py`](../../backend/agent_eval/api/v1/ws.py)、[`mcp/server.py`](../../backend/agent_eval/mcp/server.py)、[`AppShell.vue`](../../frontend/src/components/AppShell.vue)），要实现**「小助手/个人端收订阅消息 → 手机端外部 Agent 调 MCP 操控」**存在三类结构性缺口：

1. **通知覆盖面窄且仅有被动拉取**：
   - 现有 `GET /api/v1/notifications` 仅从 `SysAuditLog` 投影少量账号/协作流水，且前端 [`AppShell.vue`](../../frontend/src/components/AppShell.vue#L103) 受限于 `audit:read`；
   - 批量任务终态（完成/失败/熔断）、通过率骤降、Telemetry 异步回填失败等高频研发运维事件仅通过 [`event_bus.py`](../../backend/agent_eval/core/event_bus.py) 推给当前打开的任务页面，既无持久化收件箱，也无用户订阅开关、外部 Webhook 或个人 WebSocket 推送流。
2. **缺少个人中心统一控制面与可插拔扩展底座**：
   - 用户散落在侧栏底部的密码弹窗、MCP 令牌弹窗与铃铛之间切换，缺少统一的**个人中心（`/me`）**；
   - 没有让用户自主勾选「消息类型 × 投递方式（站内 / WebSocket / 外部通道）」及「是否发送通知推送」的订阅矩阵，也没有面向内网定制 IM/小助手网关的标准 SPI 扩展点位。
3. **MCP 工具链存在多项目切换与审批闭环盲区**：
   - [`ARCH-003`](003-mcp-integration.md) 设计了 `USER`（跨多项目个人令牌）与 `GLOBAL`（超管全局令牌），但当前 [`mcp/client.py`](../../backend/agent_eval/mcp/client.py) 与全部 35 个工具均未支持工具参数级 `project_id` / `project_code` 切换，且拦截了 `/workspaces/my`，导致手机端固定配置一套 `USER` 令牌的小助手无法跨项目响应通知；
   - 协同通知占比最高的 `case-flow` 晋级/流转审批、`telemetry/refresh` 手工重拉、`TelemetryProvider` 管理、L2 资产域发布/采纳、运维算力池 `/ops/workers` 尚未暴露到 MCP，`tools/list` 也未按 PAT `scopes` 动态裁剪。

### 1.2 核心设计目标（Goals）

1. **内部通知全面升级 + 默认 WebSocket 实时推送**：新增统一事件流与个人收件箱（支持未读数、单条已读、全部已读、全员按 RBAC 可见），并默认开启 `WS /api/v1/ws/notifications`（同时支持浏览器 `ws-ticket` 与外部小助手 `ae_pat_*` / `ae_adm_*` 长连接，支持 `since_id` 断线补推与 `ack` 已读回执）。
2. **个人中心（`/me`）订阅矩阵与总开关**：用户可在个人中心自主控制「站内通知总开关」「WebSocket 实时推送开关（默认开）」「外部消息推送总开关（默认关）」「免打扰时段」，并按事件分类逐行勾选订阅矩阵、项目作用域与触发阈值。
3. **可插拔三层 SPI 扩展点位**：内置 `GENERIC_WEBHOOK`，并通过 `EventCatalog`、`BaseSubscriptionCondition`、`BaseNotificationChannel` 三类注册表与 `channels/plugins/` 自动发现机制，支持内网按项目零侵入扩展通道、事件与规则。
4. **MCP 移动端闭环全量补齐**：打通工具参数级 `project_id` / `project_code` 动态切换、`get_my_context`、`tools/list` 按 PAT `scopes` 动态裁剪、`manage_notifications`、`manage_case_flow`、`manage_telemetry_provider` + 回填重拉、L2 资产协作、`manage_ops_workers` 与 `compact` 精简输出。

---

## 2. 总体架构与端到端时序

### 2.1 系统分层架构图

```mermaid
flowchart TB
    subgraph Producers["1. 平台事件发射源 (业务解耦)"]
        P1["BatchTask 终态与通过率告警 (scheduler.py)"]
        P2["用例晋级与流转审批 (case_flow)"]
        P3["L2 资产域协作请求 (asset_collaboration)"]
        P4["Telemetry 回填失败 (telemetry/scheduler.py)"]
        P5["平台管理与算力异常 (audit / ops)"]
    end

    subgraph Engine["2. 可插拔通知订阅核心"]
        CAT["事件目录注册表 EventCatalog"]
        EMIT["统一事件发射器 emitter.py (生成脱敏摘要 + agent_hint)"]
        MAT["订阅矩阵匹配器 matcher.py (实时三层 RBAC ∩ 作用域 ∩ 条件SPI)"]
        PREF["个人中心偏好与总开关 (inbox / websocket / external_push / quiet_hours)"]
    end

    subgraph Delivery["3. 双轨投递传输层"]
        WS["默认 WebSocket 广播 (EventBus Redis -> /ws/notifications)"]
        OUT["Cron Outbox 异步投递 (指数退避 + Redis 锁 + net_guard)"]
        PLUG["通道 SPI 注册表 (内置 GENERIC_WEBHOOK + plugins/*.py)"]
    end

    subgraph Loop["4. 个人端与手机 Agent MCP 闭环"]
        UI["Web 个人中心 /me 与侧栏铃铛 (useNotificationStream)"]
        BOT["外部小助手 / 网关 (WS 长连接或 Webhook 接收 agent_hint)"]
        MCP["FastAPI /mcp (动态 tools/list + project_id 切换 + confirm_token)"]
    end

    Producers --> CAT --> EMIT --> MAT
    PREF --> MAT
    MAT --> WS --> UI
    MAT --> WS --> BOT
    MAT --> OUT --> PLUG --> BOT
    BOT --> MCP
```

### 2.2 手机端「收消息 → 调 MCP 闭环操控」时序图

```mermaid
sequenceDiagram
    participant SCH as 调度器 / 业务服务
    participant MAT as 订阅匹配与投递引擎
    participant BOT as 外部小助手 (WS / Webhook)
    participant USER as 用户手机端
    participant MCP as FastAPI /mcp (USER PAT)

    SCH->>MAT: emit_notification_event("approval.case_flow_submitted", project_id=12, resource_id="38")
    MAT->>MAT: 校验审批人实时 RBAC (case_flow:promote_approve) + 勾选矩阵 + 总开关
    alt WebSocket 通道已开启且在线
        MAT-->>BOT: WS Push (脱敏摘要 + agent_hint: project_id=12, approval_id=38, suggested_tools)
    else 外部推送通道已开启
        MAT->>BOT: POST Webhook (HMAC-SHA256 签名 + 脱敏摘要 + agent_hint)
    end
    BOT->>USER: 手机推送通知卡片 ("项目QA收到用例晋级审批单 #38")
    USER->>BOT: "帮我看看 Diff 和证据，没问题就批准"
    BOT->>MCP: tools/call manage_approvals(action="get", approval_id=38)
    MCP-->>BOT: 返回快照 Diff、门禁报告与证据 Trace 摘要
    BOT->>MCP: tools/call manage_approvals(action="approve", approval_id=38)
    MCP-->>BOT: 返回预览摘要 + 一次性 confirm_token (120s TTL)
    BOT->>USER: "门禁全绿，是否确认批准审批单 #38？"
    USER->>BOT: "确认"
    BOT->>MCP: tools/call manage_approvals(action="approve", approval_id=38, confirm_token="...")
    MCP-->>BOT: 事务合入 QA 成功并落审计 (actor_id=真实用户) + 推送 approval.approved 回执给申请人
```

---

## 3. 数据模型、RLS 隔离与权限目录

### 3.1 新增 5 张核心表结构

新增 ORM 模块 `backend/agent_eval/models/notification.py`（统一导出至 [`models/__init__.py`](../../backend/agent_eval/models/__init__.py)），由线性 Alembic 迁移脚本 `g1a2b3c4d5e6_arch007_notification_subscriptions.py`（`down_revision = "f6c2a8d4e1b9"`）建表：

| 表名 | 归属与隔离模型 | 核心字段 | 说明 |
| :--- | :--- | :--- | :--- |
| `notification_preference` | 用户级（User RLS） | `user_id` (PK, FK `sys_user.id`)、`inbox_enabled` (bool, 默认 `true`)、`websocket_enabled` (bool, 默认 `true`)、`external_push_enabled` (bool, 默认 `false`)、`quiet_hours` (JSON)、`updated_at` | 用户全局通知总开关；新用户无记录时按默认策略生效（站内开、WS 开、外部关） |
| `notification_channel` | 用户级（User RLS） | `id`、`user_id`、`name`、`channel_type`（`GENERIC_WEBHOOK` 或 SPI 插件名）、`is_active`、`config_json`（敏感字段存 `*_encrypted` Fernet 密文）、`quiet_hours`、`last_test_at`、`last_test_status`、`last_error` | 用户自建外部接收通道配置与最近探活状态 |
| `notification_subscription` | 用户级（User RLS） | `id`、`user_id`、`target_kind` (`INBOX` \| `WEBSOCKET` \| `CHANNEL`)、`channel_id` (FK, 仅 `CHANNEL` 非空)、`event_type`（精确或前缀通配如 `task.*`）、`enabled`、`scope_type` (`ALL_ACCESSIBLE` \| `DOMAIN` \| `PROJECT` \| `OWN_ONLY`)、`domain_id`、`project_id`、`condition_config` (JSON) | 个人中心订阅勾选矩阵的持久化事实表 |
| `notification_event` | 平台/租户元数据 | `id`、`event_uid` (UUID 唯一幂等键)、`event_type`、`category`、`level`、`domain_id`、`project_id`、`project_code`、`stage`、`actor_user_id`、`actor_username`、`owner_user_id`、`resource_type`、`resource_id`、`title`、`message`、`payload_json`、`agent_hint_json`、`dispatch_status` (`PENDING` \| `DISPATCHED`) | 标准事件快照；仅存脱敏汇总指标与 `agent_hint`，不含报文原文或密钥 |
| `notification_delivery` | 用户级（User RLS） | `id`、`event_id` (FK)、`user_id` (FK)、`delivery_kind` (`INBOX` \| `WEBSOCKET` \| `EXTERNAL`)、`channel_id` (FK, 可空)、`status` (`PENDING` \| `SENDING` \| `SENT` \| `FAILED` \| `SKIPPED_QUIET` \| `DEAD`)、`read_at`、`attempts`、`next_retry_at`、`http_status`、`error_message`、`sent_at` | 个人收件箱条目与外部投递 Outbox 表；`INBOX` 记录承载已读未读状态与 `since_id` 增量游标；免打扰仅抑制 `WEBSOCKET` / `EXTERNAL`，`INBOX` 始终落库，被抑制的外部投递保留 `SKIPPED_QUIET` 状态可追溯 |

关键索引约束：
- `notification_subscription` 唯一索引：`uq_notif_sub_cell` 覆盖 `(user_id, target_kind, COALESCE(channel_id, 0), event_type, scope_type, COALESCE(domain_id, 0), COALESCE(project_id, 0))`；
- `notification_delivery` 部分索引：`ix_notif_delivery_outbox_due` 覆盖 `(next_retry_at)` where `delivery_kind = 'EXTERNAL' AND status IN ('PENDING', 'FAILED') AND next_retry_at IS NOT NULL`；
- `notification_delivery` 收件箱索引：`ix_notif_delivery_user_inbox` 覆盖 `(user_id, id DESC)` where `delivery_kind = 'INBOX'`。

### 3.2 PostgreSQL 用户级 RLS 隔离

在 [`db/rls.py`](../../backend/agent_eval/db/rls.py) 新增 `enable_user_owned_rls(op, table_name)`，对 `notification_preference`、`notification_channel`、`notification_subscription`、`notification_delivery` 启用 `ENABLE + FORCE ROW LEVEL SECURITY`：

```sql
USING (
    current_setting('app.bypass_rls', true) = 'on'
    OR user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
)
WITH CHECK (
    current_setting('app.bypass_rls', true) = 'on'
    OR user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
)
```

配套在 [`core/context.py`](../../backend/agent_eval/core/context.py) 新增 `current_user_id_var`，由认证依赖写入并在 [`db/session.py`](../../backend/agent_eval/db/session.py) `_apply_rls()` 中设置事务级 `app.current_user_id`；Cron 后台任务通过 `open_bypass_session()` 读取待匹配事件和投递 Outbox，投递前仍显式按用户实时 RBAC 验权。

### 3.3 权限码与个人 PAT 边界

在 [`core/permissions.py`](../../backend/agent_eval/core/permissions.py) 新增两项平台级自服务权限：

- `NOTIFICATION_READ = "notification:read"`（`SCOPE_PLATFORM`）：查看本人收件箱、事件目录、订阅矩阵与投递记录；授予所有内置平台角色（`SYSTEM_ADMIN`、`PLATFORM_AUDITOR`、`PLATFORM_MEMBER`）；
- `NOTIFICATION_SUBSCRIBE_SELF = "notification:subscribe_self"`（`SCOPE_PLATFORM`）：管理本人全局开关、外部通道与订阅矩阵；授予 `SYSTEM_ADMIN`、`PLATFORM_MEMBER`。

**PAT 边界规则**：两项权限**不加入** `PAT_FORBIDDEN_PERMISSIONS`，允许用户在签发 `USER` / `PROJECT` 级 `ae_pat_*` 时显式勾选，使手机端小助手可替用户查询本人收件箱及调整静音/订阅；服务层强制绑定 `user_id == current_user.id`，任何令牌均不可读写其他用户的通道或订阅配置。

---

## 4. 四大可插拔扩展点位与异步投递设计

所有扩展模块收口在 `backend/agent_eval/services/notifications/` 下，职责严格正交：

```text
services/notifications/
├── catalog.py          # [扩展点 2] 事件目录定义与动态注册表
├── conditions.py       # [扩展点 3] 订阅过滤条件评估器 SPI 与注册表
├── channels/
│   ├── base.py         # [扩展点 1] BaseNotificationChannel Protocol 与上下文 DTO
│   ├── registry.py     # 通道注册表、Schema 导出与插件自动发现
│   ├── webhook.py      # 内置 GENERIC_WEBHOOK 声明式实现
│   └── plugins/        # 独立内部定制插件放置目录（pkgutil 自动发现）
├── agent_hint.py       # [扩展点 4] 标准化 agent_hint 构造器
├── emitter.py          # 非阻塞业务埋点发射器
├── matcher.py          # 实时三层 RBAC ∩ 勾选矩阵 ∩ 条件规则匹配器
└── dispatcher.py       # WebSocket 实时广播 + Cron Outbox 指数退避投递
```

### 4.1 扩展点 1：通道 SPI 与自动发现（`channels/`）

参考 `TelemetryProvider`（[`ARCH-006`](006-auth-pipeline-and-telemetry-extensibility.md) 第 5.2 节），平台核心只内置 `GenericWebhookChannel`（`channel_type = "GENERIC_WEBHOOK"`），其余任何内部 IM 机器人、网关或短信通道均通过 SPI 接入：

```python
@dataclass(frozen=True, slots=True)
class ChannelSendContext:
    event: NotificationEventSnapshot
    agent_hint: dict[str, Any]
    recipient_user_id: int
    recipient_username: str
    channel_id: int
    channel_name: str
    config: dict[str, Any]          # 框架已解密并完成 SSRF 预校验的通道配置
    http_client: httpx.AsyncClient  # 平台托管：follow_redirects=False、统一超时与连接池


@dataclass(slots=True)
class ChannelSendResult:
    ok: bool
    http_status: int | None = None
    error_message: str | None = None
    retryable: bool = True


@runtime_checkable
class BaseNotificationChannel(Protocol):
    channel_type: ClassVar[str]
    display_name: ClassVar[str]
    config_schema: ClassVar[dict[str, Any]]  # 含 x-secret 标记，供前端表单渲染与掩码

    def validate_config(self, config: dict[str, Any]) -> dict[str, Any]: ...
    async def send(self, ctx: ChannelSendContext) -> ChannelSendResult: ...
```

插件注册与自动加载机制：
- `@register_notification_channel` 装饰器将插件注册到全局 `_CHANNELS` 字典；
- `channels/plugins/__init__.py` 使用 `pkgutil.iter_modules` 自动导入该目录下所有非下划线模块；同时支持通过环境变量 `NOTIFICATION_PLUGIN_MODULES`（逗号分隔 Python 模块路径）在容器挂载外部扩展包而无需改动镜像源码；
- 内置 `GenericWebhookChannel` 支持：`url`、`method` (`POST` / `PUT`)、`headers`、`body_template`（经 [`services/templating/engine.py`](../../backend/agent_eval/services/templating/engine.py) Jinja2 沙箱渲染，默认提供标准 JSON 信封）、可选 `signing_secret`（生成 `X-AgentEval-Signature: sha256=<hex>` 与 `X-AgentEval-Timestamp`）。保存、更新、测试与发信前均强制调用 [`assert_url_syntax`](../../backend/agent_eval/core/net_guard.py) 与 [`assert_url_allowed`](../../backend/agent_eval/core/net_guard.py)（保存阶段即做 DNS 级 SSRF 校验）。
- **凭据保护**：顶层敏感字段与嵌套 `headers` 中命中 `x-secret` / 敏感键名（`Authorization`、`X-Api-Key`、`X-Auth-Token` 等）的键统一 Fernet 加密为 `*_encrypted`，回显 `***`；`url` 含 `access_token` / `key` 等敏感 query 参数时整条 URL 加密存 `url_encrypted`，API 回显经 `mask_url_credentials` 掩码，发送前由 `recipient_config()` 递归解密还原。通道创建后不允许变更 `channel_type`（422）。

### 4.2 扩展点 2：动态事件目录注册（`catalog.py`）

通过 `register_notification_event(NotificationEventDef(...))` 声明全部事件元信息。个人中心订阅矩阵、REST `/notifications/catalog`、以及事件发射校验均以该目录为单一真相源：

| 分类 (`category`) | 事件编码 (`event_type`) | 最小权限 (`required_permission`) | 作用域 (`scope`) | 推荐 MCP 工具 (`suggested_tools`) |
| :--- | :--- | :--- | :--- | :--- |
| `TASK` | `task.completed` / `task.failed` / `task.aborted` | `task:read` | `PROJECT` | `get_task_progress`, `get_task_failures`, `control_task` |
| `QUALITY` | `quality.pass_rate_drop` | `task:read` | `PROJECT` | `get_task_failure_summary`, `compare_environments` |
| `APPROVAL` | `approval.case_flow_submitted` / `approval.env_share_requested` / `approval.project_access_requested` | `case_flow:promote_approve` / `env:manage_shared` / `project:members:manage` | `PROJECT` | `manage_approvals` |
| `APPROVAL` | `approval.asset_publish_requested` / `approval.domain_access_requested` | `domain:asset_write` / `domain:members:manage` | `DOMAIN`（对齐 `can_manage_domain_assets` 与 `SYSTEM_ADMIN`） | `manage_approvals` |
| `APPROVAL` | `approval.asset_promote_requested` / `approval.domain_registration_requested` / `approval.user_registration_requested` | `domain:manage` / `user:write` | `PLATFORM` | `manage_approvals` |
| `APPROVAL` | `approval.approved` / `approval.rejected` / `approval.changes_requested` / `approval.expired` / `approval.withdrawn` | —（`USER` 仅定向 `owner_user_id`；`withdrawn` 跟随目标作用域） | `USER` / 目标作用域 | `manage_approvals` |
| `ASSET` | `prompt.publish_domain` / `asset.domain_created` / `asset.domain_updated` | `prompt:read` / `domain:asset_write` | `PROJECT` / `DOMAIN` | `manage_prompt`, `manage_model`, `manage_caliber` |
| `TELEMETRY` | `telemetry.backfill_failed` | `execution:read` | `PROJECT` | `refresh_execution_telemetry`, `manage_telemetry_provider` |
| `PLATFORM` | `ops.worker_offline` | `ops:platform:read` | `PLATFORM` | `manage_ops_workers` |
| `PLATFORM` | `admin.user_role_changed` / `admin.security_event` | `audit:read` | `PLATFORM` | `manage_access_and_audit` |

> **作用域与审批事件统一说明（对齐 [`ARCH-009`](009-unified-approval-and-asset-governance.md)）**：
> 1. 原分散的 `case_promotion.*`、`case_transfer.*` 与 `prompt.publish_requested` 统一收口为 `CATEGORY_APPROVAL`（13 个规范事件），所有审批通知 `payload_json` 均携带 `approval_id` 与 `deep_link: "/approvals?id={id}"`；
> 2. `matcher.py` 新增 **`scope = "USER"`**（仅校验 `owner_user_id` 且用户 `ACTIVE`，不依赖项目/域权限）承接申请人回执，并修复 `scope = "DOMAIN"` 候选人与权限判定以对齐 `can_manage_domain_assets`（覆盖 `DomainMember`、QA 项目维护者与 `SYSTEM_ADMIN`）。

**事件生产者闭环**（目录内注册事件均有真实发射点）：

| 事件 | 生产者 |
| :--- | :--- |
| `task.completed` / `task.failed` / `task.aborted` / `quality.pass_rate_drop` | `services/engine/scheduler.py` 任务终态钩子 |
| `approval.*`（8 类提交 + 5 类流转回执） | `services/approvals/service.py` 统一审批引擎（含 `auth/service.py` 自助注册 `PENDING` 联动与 `cron_main.py` 过期扫描） |
| `prompt.publish_domain` / `asset.domain_created` / `asset.domain_updated` | `services/asset_collaboration.py` 与 `api/v1/prompts.py` 持权直接发布/更新域共享资产路径 |
| `telemetry.backfill_failed` | `services/telemetry/scheduler.py` 回填终态失败 |
| `ops.worker_offline` | `services/engine/queue.py::reclaim_orphans` 检测 Worker 租约 / 心跳超时并判定丢失 |
| `admin.user_role_changed` | 用户创建、状态变更、平台角色调整、解锁、重置密码、角色权限变更 |
| `admin.security_event` | 连续登录失败锁定、重置密码吊销历史令牌等安全事件 |

### 4.3 扩展点 3：可插拔条件评估器（`conditions.py`）

订阅矩阵行级 `condition_config` 通过 `@register_condition` 注册评估器，默认内置 3 类：
- `pass_rate_below`（`float`，如 `95.0`）：仅当任务通过率低于阈值时触发；
- `min_fail_count`（`int`，如 `1`）：失败用例数达到下限时触发；
- `levels`（`list[str]`，如 `["warning", "error"]`）：仅在命中指定告警级别时触发。

### 4.4 扩展点 4：标准化 `agent_hint` 协议与默认 WebSocket 广播

每条事件在生成时附带标准 `agent_hint` 结构，统一写入 `NotificationEvent.agent_hint_json`，并在 **WebSocket 帧**与 **Webhook/SPI 上下文**中完整透传：

```json
{
  "schema_version": 1,
  "event_uid": "evt_01hf...",
  "event_type": "task.failed",
  "project_id": 12,
  "project_code": "ask-bill-qa",
  "domain_id": 3,
  "stage": "QA",
  "resource_type": "batch_task",
  "resource_id": "142",
  "metrics": {
    "pass_rate": 88.0,
    "failed_count": 6,
    "total_cases": 50
  },
  "suggested_tools": ["get_task_failures", "get_execution_trace", "control_task"],
  "suggested_prompt": "triage_notification_alert"
}
```

#### 默认 WebSocket 推送机制（`EventBus` + `WS /api/v1/ws/notifications`）

1. **EventBus 扩展**：在 [`core/event_bus.py`](../../backend/agent_eval/core/event_bus.py) 增加 `kind="notification"` 分发分支，维护 `_notification_subscribers: dict[int, set[asyncio.Queue]]`（按 `user_id` 索引），提供 `subscribe_notifications(user_id)`、`unsubscribe_notifications(user_id, queue)` 与 `publish_notification(user_id, payload)`，复用既有 Redis Pub/Sub 实现 API 与 Cron 跨进程、多副本广播。
2. **WS 端点双模鉴权**：在 [`api/v1/ws.py`](../../backend/agent_eval/api/v1/ws.py) 新增 `WS /api/v1/ws/notifications`：
   - **浏览器 Web UI**：沿用 `POST /auth/ws-ticket` 签发 60s 一次性票据（`?ticket=...`），每 20s 周期复验账号活跃态、JTI 与 `token_version`；
   - **外部小助手 / 移动端网关**：支持标准请求头 `Authorization: Bearer ae_pat_...` 或 `ae_adm_...`，复用 `_resolve_pat` 实时校验用户状态、令牌过期/吊销与 `notification:read` scope，周期复验同样 fail-closed。
3. **增量补推与交互帧**：
   - 握手连接支持可选 Query 参数 `since_id`（拉取最近未读的增量通知快照）；
   - 服务端下行帧类型：`notification.created`、`notification.read`、`notification.read_all`、`pong`；
   - 客户端上行帧支持：`{"type": "ping"}` 与 `{"type": "ack", "delivery_id": 123}`（即时标记收件箱已读并向同账号其他在线端同步未读数）。

---

## 5. 个人中心与订阅矩阵交互设计

### 5.1 默认策略与开关优先级

1. **默认启用（开箱即用）**：新用户或未显式配置过的用户，默认 `inbox_enabled = true`、`websocket_enabled = true`、`external_push_enabled = false`；默认接收站内与 WebSocket 的核心工作流通知（如个人发起任务的终态、待自己审批的晋级/流转、与自己相关的退回提醒）。`/notifications/catalog` 为每个事件下发 `default_inbox` / `default_websocket`，前端据此初始化未保存过的矩阵。
2. **按用户独立判定，显式退订严格生效**：默认候选集与显式订阅用户取并集；若某用户对某投递目标存在命中当前事件的显式订阅行（精确事件优先于 `task.*` 通配），则严格按该行 `enabled` / 作用域 / 条件决定，`enabled=false` **绝不回退默认开启**；仅当该用户没有任何显式订阅行时才套用默认策略。因此“一人订阅、全员静默”不再可能，取消勾选保存后即可真正退订。
3. **总开关优先**：全局开关（`inbox_enabled` / `websocket_enabled` / `external_push_enabled`）作为总闸门生效；关闭「外部消息推送总开关」后不生成任何 `EXTERNAL` Outbox 任务，站内与 WebSocket 仍按各自开关独立工作。免打扰时段仅抑制 `WEBSOCKET` / `EXTERNAL`，`INBOX` 始终落库。
4. **匹配判定流水线**：
   - `事件发射` → `过滤活跃用户（SysUser.status=ACTIVE 且角色 ACTIVE）` → `实时校验用户对目标域/项目/平台是否仍持有 event_def.required_permission` → `按用户匹配显式订阅行或默认策略` → `评估总开关、条件与免打扰` → `生成 INBOX / 广播 WS / 写入 EXTERNAL Outbox`。

### 5.2 前端界面规划（[`PersonalCenterView.vue`](../../frontend/src/views/PersonalCenterView.vue) & [`AppShell.vue`](../../frontend/src/components/AppShell.vue)）

- **全站实时铃铛（`AppShell.vue` + `useNotificationStream.ts`）**：
  - 所有登录用户均可连接 `/ws/notifications`；
  - 收到 `notification.created` 帧时实时更新侧栏未读红点与右上角轻量 Toast；弹窗内展示来源项目标签、未读圆点、单条标已读、一键全部已读、资源直达与「前往个人中心管理订阅」入口。
- **独立路由 `/me`（个人中心）5 个 Tab**：
  1. **消息收件箱**：支持按未读/已读、分类、项目筛选及资源直达；
  2. **订阅与推送开关**：
     - 顶部三联总开关卡片：「站内通知（默认开）」「WebSocket 实时推送（默认开）」「外部通道推送（Webhook/SPI，默认关）」+ 全局免打扰时段；
     - **消息类型勾选矩阵表**：按事件分类折叠，支持**分类全选/反选**；每行显示事件名称与说明，列依次为 `站内通知`、`WebSocket` 以及用户新建的各个外部通道名称，支持逐格勾选，并可在行尾配置作用域（全部有权限项目 / 指定域 / 指定项目 / 仅与我相关）与触发条件（如 `通过率 < 95%`）；
  3. **外部接收渠道**：支持新建/编辑/启停 `GENERIC_WEBHOOK` 与 SPI 注册的其他通道，表单严格按 `/notifications/catalog` 返回的 `config_schema` 动态生成并掩码敏感字段，提供「测试发送」按钮验证连通性；
  4. **投递日志**：分页查看 `notification_delivery`（`EXTERNAL`）的状态、`http_status`、重试次数与错误原因；
  5. **安全与 MCP 令牌**：整合修改密码与 [`MyMcpTokensModal.vue`](../../frontend/src/components/MyMcpTokensModal.vue) 能力，引导用户签发 `USER` 多项目令牌供外部小助手使用。

---

## 6. 移动端 MCP 闭环补齐规范

基于 [`ARCH-003`](003-mcp-integration.md) 的现有 35 个工具体系，补齐以下 **6 项**能力（落地后共 **41 Tools / 11 Resources / 6 Prompts**）以打通手机端外部 Agent 全链路操控：

### 6.1 工具调用级 `project_id` / `project_code` 动态切换与身份自检

1. **上下文覆盖**：在 [`core/context.py`](../../backend/agent_eval/core/context.py) 新增 `mcp_token_scope_type_var` 与 `mcp_project_override_var`；项目级 MCP 工具统一增加可选参数 `project_id: int | None = None`、`project_code: str | None = None`：
   - 当令牌为 `USER` 或 `GLOBAL` 时，[`InternalBackendClient`](../../backend/agent_eval/mcp/client.py) 优先将本次工具传入的 `project_id` / `project_code` 注入 `X-Project-Id` / `X-Project-Code` 请求头（单次工具调用作用域，结束后自动 `reset` 防止协程串号）；
   - 当令牌为 `PROJECT` 锁死单项目令牌且传入了与绑定项目不一致的 `project_id` / `project_code` 时，立即返回 `403 MCP_PROJECT_LOCKED`。
2. **个人自检工具**：在 [`mcp/client.py`](../../backend/agent_eval/mcp/client.py#L243-L257) 的非全局黑名单中显式放行只读自服务端点 `GET /api/v1/workspaces/my`、`/api/v1/auth/me` 与 `/api/v1/notifications/*`，并在 [`mcp/tools/dashboard.py`](../../backend/agent_eval/mcp/tools/dashboard.py) 新增只读工具 **`get_my_context`** 与 Resource `agent-eval://me/projects`，让外部 Agent 连接后立刻获取当前身份、令牌类型、`scopes` 及可切换的项目清单。

### 6.2 `tools/list` 按真实权限与 PAT `scopes` 动态裁剪

在 [`mcp/server.py`](../../backend/agent_eval/mcp/server.py) 为每个注册工具绑定静态能力元数据（所需 `scope_type` 与权限前缀/集合）。当客户端发起 `tools/list` 请求时，根据当前请求上下文中的 `mcp_token_scope_type_var` 与 `mcp_scopes_var` 实时过滤返回列表：
- `PROJECT` / `USER` 令牌自动隐藏仅限 `GLOBAL` 的平台管理工具（`manage_access_and_audit`、`manage_maintenance`、`manage_ops_workers`）；
- `GLOBAL` 令牌保留平台工具资格，但同样按 `mcp_scopes_var` 逐工具裁剪：仅持 `dashboard:read` 的 `ae_adm_*` 不会看到审计 / Worker 等高权工具；
- 未申请 `case:write` 等写作用域的只读令牌自动隐藏对应写/破坏性工具，减少移动端 Agent 上下文消耗与误调用。

### 6.3 新增与增强 MCP 工具矩阵

| 工具名 | 所属模块 | 动作 / 能力 | 安全与移动端适配 |
| :--- | :--- | :--- | :--- |
| `get_my_context` | `mcp/tools/dashboard.py` | 返回当前用户、`token_scope`、`scopes`、可访问域与项目列表 | 只读；不受单项目上下文限制 |
| `manage_notifications` | `mcp/tools/dashboard.py` | `inbox` / `mark_read` / `mark_all_read` / `catalog` / `get_preferences` / `update_preferences` / `list_channels` / `get_matrix` / `upsert_matrix` / `test_channel` | 只读动作需 `notification:read`，写动作需 `notification:subscribe_self`；只读 PAT 也能看到并执行 `inbox` / `mark_read`；支持 `compact=True` |
| `manage_approvals` | `mcp/tools/approvals.py` | 统一审批工具（[`ARCH-009`](009-unified-approval-and-asset-governance.md)）：`list` / `summary` / `get` / `get_evidence_trace` / `submit` / `approve` / `reject` / `request_changes` / `withdraw` / `resubmit`（覆盖 11 类审批） | `approve` 强制接入 [`confirm.py`](../../backend/agent_eval/mcp/confirm.py) 两阶段 `confirm_token`（120s TTL）；`ACCESS` 类禁非全局 PAT 审批 |
| `manage_case_flow` | `mcp/tools/case_flow.py` | 聚焦上游基线比对与同步：`list_upstream_cases` / `list_upstream_updates` / `get_upstream_diff` / `sync_upstream` / `ignore_upstream`（流转单提交与审批统一收口至 `manage_approvals`） | 遵循 `QA_GOLDEN` 盲测过滤 |
| `refresh_execution_telemetry` | `mcp/tools/executions.py` | 触发 `POST /executions/{execution_id}/telemetry/refresh` 重拉外部调用链 | 复用现有 `control_store` 冷却限流 |
| `manage_telemetry_provider` | `mcp/tools/infra.py` | `list_types` / `list` / `get` / `create` / `update` / `delete` / `probe` / `impact` / `fork` / `publish_to_domain` / `sync` / `deprecate` | 默认掩码 `auth_config` 密钥字段；覆盖发布保留目标既有鉴权 |
| L2 资产跨阶段协作扩展 | `mcp/tools/infra.py` & `ops.py` | 为 `manage_prompt` / `manage_model` / `manage_caliber` / `manage_capability` 补齐 `impact` / `fork` / `publish_to_domain` / `sync` / `deprecate`（申请审批统一走 `manage_approvals(action="submit")`）；`data_source` 裁撤 `publish_to_domain` / `sync` 仅留 `impact` / `fork` / `deprecate`；`manage_environment` 支持 `project_id` / `project_code` 切换、`clone_template` 与 `sync_protocol` | 严格遵循 `ARCH-001` 与 `ARCH-009` 权责边界 |
| `manage_ops_workers` | `mcp/tools/admin.py` | `list_workers` / `storage_summary` / `drain_worker` / `drain_old` | 仅 `GLOBAL` `ae_adm_*` 可见；`drain_*` 接入两阶段 `confirm_token` |

同时：
- 在 `get_task_failures`、`get_execution_trace`、`list_notifications`、`manage_notifications` 中支持 `compact: bool = False` 移动端紧凑模式（截断长列表并置顶关键指标与失败归因，避免手机气泡超长）；
- 新增 Resource `agent-eval://me/inbox` 与 Prompt `triage_notification_alert`（指导外部 Agent 根据 `agent_hint` 自动切换 `project_id`、拉取异常详情并向用户征求确认）。

---

## 7. 安全风险矩阵（Security Risk Matrix）

| 编号 | 风险场景 | 潜在后果 | 强制缓解措施 | 验证方式 |
| :--- | :--- | :--- | :--- | :--- |
| **SEC-01** | 用户退场、降权或被移出项目后仍收到该项目通知推送 | 已离职/无权人员继续收到项目失败指标与评审提醒 | `matcher.py` 在投递展开与最终发信前均按用户实时三层权限重新计算 `required_permission`，不满足立即跳过；`/ws/notifications` 每 20s 复验用户状态与 PAT 有效性 | 权限剥夺后发射事件断言无 `INBOX`/`WS`/`EXTERNAL` 投递且既有 WS 被 4401/4403 关闭 |
| **SEC-02** | Webhook 配置内网地址或重定向探测云元数据/内网服务 | SSRF 攻击或内网端口探测 | `GenericWebhookChannel` 保存校验与实际发信前均调用 [`net_guard.py`](../../backend/agent_eval/core/net_guard.py) `assert_url_syntax` + `assert_url_allowed`，强制 `follow_redirects=False` | 单测注入 `127.0.0.1`、`169.254.169.254`、内网网段与 302 重定向均被 `SSRFBlockedError` 阻断 |
| **SEC-03** | 通道配置中的 Webhook Token / HMAC 密钥或外部消息载荷泄密 | 第三方 IM 群或投递日志泄漏环境密码、报文原文与凭据 | 通道敏感字段强制经 `core/crypto.py` Fernet 加密存 `*_encrypted`，接口回显统一为 `***`；`NotificationEvent` 仅允许写入脱敏摘要与 `agent_hint` ID | 单测断言 DB 密文列、API 响应掩码及外部 Webhook Payload 不含任何环境/用例敏感原文 |
| **SEC-04** | 用户 A 通过 REST / MCP / WebSocket 偷看或篡改用户 B 的订阅与收件箱 | 跨用户隐私越权或恶意关闭他人告警 | `notification_preference` / `channel` / `subscription` / `delivery` 全表开启 PG `FORCE ROW LEVEL SECURITY`（校验 `app.current_user_id`），且服务层硬校验 `user_id == current_user.id` | 低权限 `agenteval_app` 下双用户并发读写单测，断言互不可见、不可修改、不可 `ack` |
| **SEC-05** | `PROJECT` 锁定令牌或受限 PAT 借工具参数 `project_id` 越权切项目或调用超管接口 | 跨租户越权读写或突破令牌作用域 | `PROJECT` 令牌传入非绑定 `project_id` 直接 `403 MCP_PROJECT_LOCKED`；`USER` 令牌切换项目仍经过后端实时三层 RBAC 校验与 `/workspaces` 管理面拦截；`tools/list` 同步裁剪隐藏高权工具 | MCP HTTP 单测验证跨项目 403、越权 `project_id` 拒绝与 `tools/list` 裁剪结果 |
| **SEC-06** | 外部插件异常、模板死循环或 Webhook 超时拖垮调度器或业务主链路 | 任务状态机卡死或 Cron 进程 OOM | `emit_notification_event` 异常全捕获不阻断主事务；Jinja2 渲染复用 `services/templating` 循环与输出预算限制；Outbox 投递严格限定单次超时、最大重试次数与死信收口 (`DEAD`) | 故障注入单测（Webhook 500/超时/恶意 Jinja2 模板）断言主任务正常终态且 Cron 主循环存活 |

---

## 8. 全量交付清单与自动化验收标准（Definition of Done）

### 8.1 全量交付范围

1. **后端基础设施与数据层**：`models/notification.py`、Alembic 迁移 `g1a2b3c4d5e6`（含 PG 用户级 RLS）、`core/context.py` 与 `db/session.py` 用户上下文注入、`core/permissions.py` 新增通知自服务权限。
2. **可扩展通知核心与传输层**：`services/notifications/`（事件目录、条件 SPI、通道 SPI + `plugins/` + `GENERIC_WEBHOOK`、发射器、匹配器、分发器）、业务埋点（`scheduler.py` / `case_flow` / `asset_collaboration` / `telemetry/scheduler.py` / 审计事件并流）、`core/event_bus.py` 通知广播、`api/v1/ws.py` `/ws/notifications`、`cron_main.py` 异步投递循环、REST API `/api/v1/notifications/*`。
3. **MCP 闭环能力全量补齐**：`project_id` / `project_code` 动态切换、`get_my_context`、`tools/list` 按 PAT `scopes` 动态过滤、`manage_notifications`、`manage_approvals`（[`ARCH-009`](009-unified-approval-and-asset-governance.md)）、`manage_case_flow`、`refresh_execution_telemetry`、`manage_telemetry_provider`、L2 资产协作扩展、`manage_ops_workers`、移动端 `compact` 摘要与新 Prompt/Resource。
4. **前端个人中心与实时铃铛**：`useNotificationStream.ts`、全员可用的 `AppShell.vue` 实时铃铛与未读提示、`/me` 个人中心（收件箱、总开关与勾选订阅矩阵、动态通道表单、投递记录、账号安全与 MCP 令牌）。
5. **配套定制文档**：[`GUIDE-007`](../guides/007-notification-channel-custom-guide.md)。

### 8.2 自动化验收标准

1. **通知订阅、RLS、安全与 WebSocket 测试（`backend/tests/test_notification_subscriptions.py`）**：
   - 验证 `notification_preference` / `channel` / `subscription` / `delivery` 在 `agenteval_app` 低权限账号下的跨用户 PG RLS 隔离；
   - 验证 `GENERIC_WEBHOOK` 密钥 Fernet 加密、回显 `***` 保留原值语义、HMAC-SHA256 签名与 `net_guard` SSRF 拦截；
   - 验证订阅勾选矩阵匹配（`INBOX` / `WEBSOCKET` / `CHANNEL`）、总开关阻断、项目作用域过滤、`condition_config` 阈值命中、免打扰跳过与 Cron 指数退避重试；
   - 验证实时 RBAC 权限剥夺后停止推送；
   - 验证 `WS /api/v1/ws/notifications` 在 JWT `ws-ticket` 与 PAT `ae_pat_*` 双模式下的握手、实时收包、`since_id` 断线补推、`ack` 标已读与令牌吊销踢线。
2. **MCP 闭环回归测试（`test_mcp_http.py` / `test_mcp_tools_logic.py` / `test_mcp_client.py` / `test_r2_wp06_maintenance_mcp.py`）**：
   - 验证 `USER` 令牌通过工具参数 `project_id` / `project_code` 在多项目间无缝切换，及无权项目 403；
   - 验证 `PROJECT` 令牌传入非绑定项目拒绝（`403 MCP_PROJECT_LOCKED`）；
   - 验证 `tools/list` 按令牌类型与 `scopes` 动态裁剪；
   - 验证 `manage_approvals` 统一审批闭环（含 `approve` 两阶段 `confirm_token`）、`manage_case_flow` 上游比对、`manage_notifications`、`refresh_execution_telemetry`、`manage_telemetry_provider`、`manage_ops_workers`（含 `drain` 两阶段确认）。
3. **迁移与前端全量检查**：
   - `uv run pytest tests/test_migrations.py`（Alembic 线性升级/降级可逆）；
   - `uv run ruff check` 与低权限 `agenteval_app` 全量 `uv run pytest -q` 通过；
   - 前端 `npm run typecheck && npm run test && npm run build` 全部通过。
