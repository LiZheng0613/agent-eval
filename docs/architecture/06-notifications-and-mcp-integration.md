---
doc_id: FEATURE-06
title: 可插拔通知订阅中心与 MCP 集成指南
status: Accepted
version: 2.0.0
updated: 2026-12-07
scope: Notifications / WebSocket / Webhook & SPI / MCP Streamable HTTP / PAT / Client Setup
---

# 06 · 可插拔通知订阅中心与 MCP 集成指南

本文档整合平台 **统一通知中心（5 表模型、24 规范事件、User RLS、WebSocket 推送、`GENERIC_WEBHOOK` 与 Python SPI 定制）** 与 **MCP Streamable HTTP 协议接入（三类用户绑定令牌、42 Tools / 11 Resources / 6 Prompts 完整清单、两阶段 `confirm_token` 与客户端实战配置）**。

---

## 1. 统一通知订阅中心

### 1.1 数据模型与 User RLS（`models/notification.py`）

| 表名 | 隔离模型 | 职责 |
| :--- | :--- | :--- |
| `notification_preference` | User RLS (`p_user_owned`) | 用户全局开关（`inbox_enabled` 默认开、`websocket_enabled` 默认开、`external_push_enabled` 默认关）与 `quiet_hours` 免打扰时段（支持可选 IANA `timezone`，如 `Asia/Shanghai` / `UTC`；非法时区安全回退本地时钟） |
| `notification_channel` | User RLS (`p_user_owned`) | 用户自建外部通道（`GENERIC_WEBHOOK` 或 SPI 插件），敏感头 / `signing_secret` / `bearer_token` / 含敏感 query 的 URL 统一 Fernet 加密存储为 `*_encrypted`，回显 `***`；创建后不可改 `channel_type` |
| `notification_subscription` | User RLS (`p_user_owned`) | 个人中心订阅勾选矩阵（`target_kind: INBOX\|WEBSOCKET\|CHANNEL`、`event_type` 精确或通配、`scope_type: ALL_ACCESSIBLE\|DOMAIN\|PROJECT\|OWN_ONLY`、`condition_config`） |
| `notification_delivery` | User RLS (`p_user_owned`) | 个人收件箱与外部 Outbox 投递表（`PENDING/SENDING/SENT/FAILED/SKIPPED_QUIET/DEAD`）；免打扰仅抑制 WS 与外部通道，`INBOX` 始终落库 |
| `notification_event` | 平台元数据 | 脱敏事件快照与标准 `agent_hint_json`（严禁存报文原文或密钥） |

### 1.2 全平台 24 个规范事件目录（`services/notifications/catalog.py`）

所有事件匹配实时执行 **账号 `ACTIVE` + 作用域权限实时校验**（投递前在 WS 与外部 Outbox 均二次复验）：

| 分类 (`category`) | 数量 | 事件编码 (`event_type`) | 作用域 (`scope`) 与权限规则 |
| :--- | :---: | :--- | :--- |
| **`APPROVAL`** | 13 | 提交（8）：`approval.case_flow_submitted` / `approval.env_share_requested` / `approval.project_access_requested`（`PROJECT`）；`approval.asset_publish_requested` / `approval.domain_access_requested`（`DOMAIN`，对齐 `can_manage_domain_assets` ∪ 超管）；`approval.asset_promote_requested` / `approval.domain_registration_requested` / `approval.user_registration_requested`（`PLATFORM`）<br>回执（5）：`approval.approved` / `approval.rejected` / `approval.changes_requested` / `approval.expired`（**`USER`**）；`approval.withdrawn`（继承对应提交作用域） | 全部携带 `approval_id` 与 `deep_link: "/approvals?id={id}"`；**`USER` 作用域事件严格限定仅投递 `owner_user_id` 本人**，即使他人订阅 `approval.*` 也零泄露 |
| **`TASK`** | 3 | `task.completed`, `task.failed`, `task.aborted` | `PROJECT`（`task:read`） |
| **`QUALITY`** | 1 | `quality.pass_rate_drop` | `PROJECT`（`task:read`）；发射端不设硬编码阈值，是否投递完全由订阅行 `pass_rate_below` / `min_fail_count` 等条件决定，未显式订阅不套用默认开箱即用策略 |
| **`ASSET`** | 3 | `prompt.publish_domain`（`PROJECT`）, `asset.domain_created` / `asset.domain_updated`（`DOMAIN`） | `prompt:read` / `domain:asset_write` |
| **`TELEMETRY`** | 1 | `telemetry.backfill_failed` | `PROJECT`（`execution:read`） |
| **`PLATFORM`** | 3 | `ops.worker_offline`（`ops:platform:read`）, `admin.user_role_changed` / `admin.security_event`（`audit:read`） | `PLATFORM` |

### 1.3 WebSocket 实时推送与 `agent_hint` 协议

- **端点**：`WS /api/v1/ws/notifications`（支持 `?since_id=<delivery_id>` 断线补推；补推前复核 `websocket_enabled` 与免打扰，关闭或免打扰时只发 `ready` 帧含 `unread_count`，不补推打扰帧；生产环境拒绝 `?token=` 明文 JWT，仅接受一次性 `?ticket=` 或标准 Authorization 头）；
- **双模鉴权**：Web UI 使用 `POST /auth/ws-ticket`（60s 一次性票据）；外部 Agent / 手机端小助手携带 `Authorization: Bearer ae_pat_...`（需含 `notification:read` scope），每 20s 周期复验 fail-closed；
- **帧协议**：下行 `notification.created`（含 `agent_hint`：`project_id`、`project_code`、`resource_type`、`resource_id`、`metrics`、`suggested_tools`、`suggested_prompt`）、`notification.read`、`notification.read_all`、`pong`；上行 `{"type": "ping"}` 与 `{"type": "ack", "delivery_id": 123}`。

### 1.4 外部通道配置与四点位 SPI 定制

1. **`GENERIC_WEBHOOK`（零代码声明式）**：
   - 字段：`url`（保存/更新/测试/发信均走 `net_guard` DNS 级 SSRF 校验）、`method`（`POST`\|`PUT`）、`headers`、`signing_secret`（生成 `X-AgentEval-Timestamp` + `X-AgentEval-Signature: sha256=...`）、`bearer_token`、`body_template`（Jinja2 沙箱渲染，可用 `event.*` / `agent_hint.*` / `recipient.*`，留空发标准信封 JSON）、`timeout_seconds`（1–15s，默认 5s）。
2. **Python 通道 SPI 插件**：
   - 放 `backend/agent_eval/services/notifications/channels/plugins/*.py`（`pkgutil` 自动发现）或通过环境变量 `NOTIFICATION_PLUGIN_MODULES` 外部挂载；使用 `@register_notification_channel` 实现 `validate_config(config)` 与 `async def send(ctx: ChannelSendContext) -> ChannelSendResult`；
   - **安全红线**：必须使用平台托管的 `ctx.http_client`（禁重定向 + SSRF 白名单），严禁在插件直连 DB 或把原始报文/密钥写入通知体；`config_schema` 标 `"x-secret": true` 自动加密与脱敏，更新时遇到 `"***"` 保留既有密文。
3. **扩展自定义事件与条件规则**：
   - 自定义事件：`register_notification_event(NotificationEventDef(...))`；
   - 自定义条件：`@register_condition`（内置 `pass_rate_below`、`min_fail_count`、`levels`）。

---

## 2. MCP Streamable HTTP 集成架构与实战配置

### 2.1 传输架构与安全边界

- **协议端点**：`POST /mcp`（FastMCP `stateless_http=True, json_response=True`，通过 `httpx.ASGITransport` 进程内直调 `/api/v1`，零额外端口、完全复用三层 RBAC / PG `FORCE RLS` / 审计溯源）；
- **生产强鉴权**：强制使用用户绑定令牌（`PROJECT` / `USER` `ae_pat_*` 或超管专属 `GLOBAL` `ae_adm_*`），每次请求按 **`实时三层权限 ∩ token.scopes`** 同时裁剪 `tools/list` 与 `resources/list`；`tools/call` 对隐藏/无权工具在入口 fail-closed 拒绝，口径与 `tools/list` 100% 一致；浏览器 `Origin` 须在 `CORS_ORIGINS` 白名单内；`MCP_ALLOW_DEV_BYPASS=false`（生产启动强制校验）；
- **连接级项目绑定（防误操作其他项目）**：`PROJECT` 令牌锁定单一项目；`USER` 令牌受 `allowed_project_ids` 白名单约束。连接头携带 `X-Project-Id` / `X-Project-Code` 时整个连接锁定到该项目，工具参数再传其他项目返回 `403 MCP_PROJECT_LOCKED`；连接头未携带项目时，调用项目级工具必须显式传入白名单内的 `project_id` / `project_code`，否则返回 `400 MCP_PROJECT_REQUIRED`，**绝不回退默认项目**；`GLOBAL` 令牌同样必须显式指定项目（或由连接头绑定），不会静默落到默认项目。通知收件箱 / 订阅管理属于用户级自服务，不受该约束；审批单只能查看、处置令牌范围（项目锁 / 白名单 / 连接绑定项目）内的记录；所有工具返回值统一回显本次生效的 `project`（`id` / `code` / `name`）。
- **两阶段确认门禁（`mcp/confirm.py`）**：删除、批量导入、立即执行或启动 / 重跑任务、发布到业务域、发布 Prompt 新版本、候选转正 / 转交、覆盖环境变量池、关闭密钥脱敏（`mask_secrets=false`）以及审批通过 / 驳回 / 退回等高危或不可逆动作，首次调用不带 `confirm_token` 仅返回预览（文案以 `[项目: 名称 (code)]` 开头）与 120s 一次性 `confirm_token`（Valkey 仅存 `用户 + 令牌 + tool + action + project + params` 的 SHA-256 指纹，不存明文密钥），确认后携相同参数与 `confirm_token` 再次调用才原子消费并执行。普通单条用例增改与执行标注不需要确认。
- **审计与大响应保护**：每次 `tools/call` 落一条 `mcp.tool.call` 审计（工具名、参数名、生效项目、令牌 ID、结果；**不记录参数值**），并与 Web / 直接调用 REST 的写操作审计区分调用通道；原始报文、导出记录、版本快照、事实取证与任务失败聚合均有字节或条数上限（`MCP_RAW_MAX_BYTES`），超限时标记 `truncated=true`。

### 2.2 全量 MCP 能力清单（42 Tools / 11 Resources / 6 Prompts）

#### Tools（42 个）

| 功能模块 | 数量 | 工具清单 |
| :--- | :---: | :--- |
| **大盘、上下文与通知** | 6 | `get_dashboard_overview`, `compare_environments`, `get_fact_stats`, `get_my_context`, `manage_notifications`, `list_notifications` |
| **用例资产** | 8 | `search_cases`, `get_case_detail`, `manage_case`, `manage_case_governance`, `get_case_revisions`, `get_case_trend_and_compare`, `debug_case_sandbox`, `import_or_export_cases` |
| **批量任务** | 6 | `list_tasks`, `create_task`, `get_task_progress`, `get_task_failures`, `control_task`, `update_task_config` |
| **执行、Trace 与遥测** | 8 | `list_executions`, `get_execution_trace`, `get_execution_raw_excerpt`, `annotate_execution`, `export_results`, `get_task_failure_summary`, `get_task_export_info`, `refresh_execution_telemetry` |
| **统一审批与用例流转** | 2 | `manage_approvals`（11 类统一审批 10 动作）, `manage_case_flow`（上游只读对比与流转查询） |
| **环境、模型、Prompt 与底座** | 5 | `manage_environment`, `manage_environment_variables_and_debug`, `manage_model`, `manage_prompt`, `manage_telemetry_provider` |
| **口径、候选、取数与判分器** | 4 | `manage_caliber`, `manage_candidate`, `manage_capability_and_datasource`（DataSource 仅保留 `impact/fork/deprecate`）, `manage_grader` |
| **维护、权限审计与 Worker 运维** | 3 | `manage_maintenance`, `manage_access_and_audit`, `manage_ops_workers` |

#### Resources（8 静态 + 3 模板 = 11 个）

- **静态**：`agent-eval://me/projects`、`agent-eval://me/inbox`、`agent-eval://overview/dashboard`、`agent-eval://environments`、`agent-eval://models`、`agent-eval://prompts`、`agent-eval://calibers`、`agent-eval://capabilities`；
- **模板**：`agent-eval://cases/{case_id}`、`agent-eval://tasks/{task_id}`、`agent-eval://executions/{execution_id}/trace`。

#### Prompts（6 个）

`diagnose_failed_execution`、`regression_release_report`、`author_and_debug_case`、`tune_prompt_and_verify`、`triage_notification_alert`、`ops_health_check`。

### 2.3 客户端快速接入（OpenCode / Cursor / Claude Desktop）

在 Web 界面右上角「MCP 令牌」或个人中心 `/me` 签发令牌。**推荐 `PROJECT` 单项目令牌**：锁定单个项目，生成的连接配置自带 `X-Project-Id`，Agent 无法切换到其他项目；仅在确实需要跨项目巡检时使用 `USER` 多项目令牌（必须声明项目白名单）。推荐 scopes：只读排障用 `notification:read, dashboard:read, task:read, execution:read, case:read`；审批闭环再加 `case_flow:promote_approve` / 对应写权与 `notification:subscribe_self`。

```json
// OpenCode (opencode.json) —— 单项目令牌：X-Project-Id 由「一键复制 mcpServers JSON」自动生成
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "agent-eval": {
      "type": "remote",
      "url": "https://<平台域名>/mcp",
      "enabled": true,
      "headers": {
        "Authorization": "Bearer ae_pat_替换为你的令牌",
        "X-Project-Id": "替换为项目 ID"
      }
    }
  }
}
```

```json
// 通用 mcpServers 客户端（弹窗支持一键复制）
{
  "mcpServers": {
    "agent-eval": {
      "url": "https://<平台域名>/mcp",
      "type": "http",
      "headers": {
        "Authorization": "Bearer ae_pat_替换为你的令牌",
        "X-Project-Id": "替换为项目 ID"
      }
    }
  }
}
```

首连后先调用 `get_my_context()` 查看令牌类型、连接绑定项目（`connection_bound_project_id`）与可访问的项目清单。目标项目的确定规则：

- **连接头带 `X-Project-Id` / `X-Project-Code`**（或使用 `PROJECT` 令牌）：连接锁定该项目，工具参数再传其他项目会被拒绝；
- **`USER` 令牌不带连接头**：每次调用项目级工具都必须传入白名单内的 `project_id` 或 `project_code`，不传返回 `400 MCP_PROJECT_REQUIRED`（不会回退到默认项目）；通知收件箱等用户级自服务工具除外。
