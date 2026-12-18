---
doc_id: GUIDE-08
title: MCP 接入配置与通知订阅实战指南
status: Accepted
version: 1.0.0
created: 2026-12-06
updated: 2026-12-06
scope: MCP / Client Setup / PAT / Notification Subscription / WebSocket
---

# 08 · MCP 接入配置与通知订阅实战指南

> 本文面向平台使用者、AI 编码助手（OpenCode / Claude Code / Cursor）与外部小助手开发者，提供从 **MCP 令牌签发 → 客户端配置 → 实时/定时消息订阅 → 跨项目闭环处置** 的完整实操步骤。
> 协议架构设计见 [`06 · 可插拔通知订阅中心与 MCP 架构`](../architecture/06-notifications-and-mcp-integration.md)；若需二次开发私有推送插件或自定义条件规则，另见 [`07 · 外部通知通道与订阅规则定制指南`](07-notification-channel-custom.md)。

---

## 1. 准备工作：签发用户绑定 MCP 令牌

平台统一使用 **MCP Streamable HTTP**（`POST /mcp`）暴露 **42 Tools / 12 Resources / 6 Prompts**。生产环境强制使用绑定真实账号的个人访问令牌，所有操作均以签发者身份记录实时 RBAC 与审计日志。

### 1.1 在界面签发令牌

1. 登录平台后，点击右上角个人头像 / 导航栏中的 **「MCP 令牌」**（或进入个人中心 [`/me`](../../frontend/src/views/PersonalCenterView.vue)）。
2. 点击新建令牌，按使用场景选择令牌类型（`token_scope`）：

| 令牌类型 | 前缀 | 适用场景 | 项目切换能力 |
| :--- | :--- | :--- | :--- |
| **单团队令牌 (`PROJECT`)** | `ae_pat_` | CI 流水线、单团队专属 Agent（**默认推荐**） | 锁定创建时选定的 `project_id`；连接头自带 `X-Project-Id`，任何跨项目请求头或工具参数都会被拒绝 |
| **个人多团队令牌 (`USER`)** | `ae_pat_` | 确实需要跨项目巡检的个人助手 | 必须声明项目白名单 `allowed_project_ids`。连接头带 `X-Project-Id` 时锁定该项目；不带时每次调用项目级工具都必须显式传入白名单内的 `project_id` / `project_code` |
| **超管全局令牌 (`GLOBAL`)** | `ae_adm_` | 仅限 `SYSTEM_ADMIN` 执行全平台运维/审计巡检 | 跨平台与管理面；调用项目级工具需显式传 `project_id` / `project_code`（或连接头绑定项目），否则 `400 MCP_PROJECT_REQUIRED` |

> **防误操作建议**：把 MCP 交给「负责某个项目」的 Agent 时，请优先使用 `PROJECT` 单项目令牌。个人令牌的有效期与 `USER` 令牌的项目白名单为必填项；修改密码会自动吊销名下全部令牌。

> 除个人中心外，也可以在 **团队设置 → 「令牌」页签** 签发锁定当前团队的 `PROJECT` 令牌（按只读 / 运行与调试 / 维护管理三档权限快速勾选），同样必须填写 1–365 天有效期；签发结果可在个人中心「MCP 令牌」列表中再次查看并复制。

3. 填写名称（如 `opencode-local`）、有效期（`1–365` 天，**必填**）与 **`scopes` 权限范围**：弹窗默认只勾选基础只读权限，按需再展开写权限；权限目录按模块列出 **当前令牌类型 / 项目下可授予的权限**，直接勾选即可；也支持分组“全选本组”与按名称 / 权限码搜索。仅在确有需要时展开 **「高级：手动补充权限码」** 自由输入（逗号或空格分隔，支持 `case:*` 通配符，越权或越界通配符会即时标红并禁止提交）。选择 `USER` 类型时必须至少勾选一个项目。

> 签发后可直接点击 **「一键复制 `mcpServers` JSON」**；也可随时在「我的 MCP 令牌」列表点击 **「查看」** 再次查看完整令牌并复制（仅令牌持有人本人可见，查看行为写入审计日志）。怀疑泄露时请立即吊销。

### 1.2 推荐 `scopes` 组合

平台对每次 MCP 调用均取 **「用户当前实时三层权限 ∩ 令牌 `scopes`」**，并在 `tools/list` 时自动隐藏当前令牌无权使用的工具：

| 使用目的 | 推荐填写 `scopes` | 说明 |
| :--- | :--- | :--- |
| **只读收消息 + 消红点** | `notification:read` | 可见并调用 `get_my_context`、`list_notifications`、`manage_notifications`（只读 + `mark_read`/`mark_all_read`），同时可连 `WS /api/v1/ws/notifications` |
| **消息收发 + 通过 MCP 改订阅规则** | `notification:read, notification:subscribe_self` | 额外允许修改本人通知总开关、更新订阅矩阵及测试外部通道 |
| **日常质检排障 + 通知闭环** | `notification:read, dashboard:read, stats:read, task:read, execution:read, case:read` | 收到失败通知后可拉取 `get_task_failures`、`get_execution_trace`、`get_case_detail` 做只读分析；大盘总览 `get_dashboard_overview` 及 `agent-eval://overview/dashboard` 需 `execution:read + stats:read`，事实统计 `get_fact_stats` 仅需 `stats:read` |
| **含统一审批闭环（`manage_approvals`）** | 在上一行基础上追加 `case_flow:pull, case_flow:promote_submit, case_flow:promote_approve` | 配合两阶段 `confirm_token` 完成人工确认后审批 |

> 个人令牌（`PROJECT` / `USER`）会自动剥离平台用户/角色/运维/全局项目治理接口访问权限（触发时返回 `403 MCP_PLATFORM_FORBIDDEN`）。

---

## 2. 客户端接入配置

### 2.1 OpenCode 配置（`opencode.json`）

参考仓库根目录 [`opencode.json`](../../opencode.json)，配置为远程 Streamable HTTP MCP 服务并附带 `Authorization` 请求头：

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "agent-eval": {
      "type": "remote",
      "url": "https://<你的平台地址>/mcp",
      "enabled": true,
      "headers": {
        "Authorization": "Bearer ae_pat_替换为你的令牌",
        "X-Project-Id": "替换为项目 ID（单项目令牌由弹窗自动生成）"
      }
    }
  }
}
```

> 推荐使用 `PROJECT` 单项目令牌：复制出的配置自带 `X-Project-Id`，服务端会把连接锁定到该项目。本地开发若服务端显式开启 `MCP_ALLOW_DEV_BYPASS=true`（仅限非生产环境），可省略 `headers`。

### 2.2 Claude Desktop / Cursor / 通用 `mcpServers` 客户端

直接使用弹窗「一键复制 `mcpServers` JSON」生成的结构：

```json
{
  "mcpServers": {
    "agent-eval": {
      "url": "https://<你的平台地址>/mcp",
      "type": "http",
      "headers": {
        "Authorization": "Bearer ae_pat_替换为你的令牌",
        "X-Project-Id": "替换为项目 ID（单项目令牌由弹窗自动生成）"
      }
    }
  }
}
```

> 白名单包含多个项目的 `USER` 令牌不会写入 `X-Project-Id`，调用项目级工具时需要逐次传入项目参数；这类配置可以访问多个项目，建议按项目拆分为单项目令牌。

### 2.3 首连自检与切换项目

接入完成后，建议让 Agent 先调用一次只读自检工具：

```text
get_my_context()
```

返回结果包含当前用户基本信息、`token_scope`、`scopes` 以及可切换的项目列表 `projects`（每项含 `id`、`code`、`name`、`stage`、`domain_id`、`domain_code`、`role`）。后续调用业务工具时：

- **使用 `PROJECT` 令牌（推荐）**：复制出的 `mcpServers` JSON 已自带 `X-Project-Id`，所有工具调用固定在该项目内执行；传入其他项目的 `project_id` / `project_code` 会触发 `MCP_PROJECT_LOCKED`。
- **使用 `USER` 令牌**：必须显式指定项目，二选一——① 在连接头配置 `X-Project-Id` / `X-Project-Code`（须在令牌白名单内），之后与 `PROJECT` 令牌一样锁定该项目；② 不配置连接头，每次调用项目级工具时传入白名单内的 `project_id=<id>` 或 `project_code="<code>"`，不传会返回 `400 MCP_PROJECT_REQUIRED`（不会回退到默认项目）。项目级 Resources（如 `agent-eval://environments`、`agent-eval://cases/{id}`）没有工具参数，必须通过连接头 `X-Project-Id` / `X-Project-Code` 绑定项目，否则同样返回 `MCP_PROJECT_REQUIRED`。
- **使用 `GLOBAL` 令牌**：可通过参数 `project_id` / `project_code` 指定目标项目；连接头未绑定项目时必须显式指定，否则项目级工具返回 `400 MCP_PROJECT_REQUIRED`（不会回退默认项目）。项目级 Resources 同样需要先在连接头配置 `X-Project-Id` / `X-Project-Code` 绑定项目（`agent-eval://me/*` 用户级自服务资源不受限）。可先调用 `get_my_context` 获取可访问项目清单。

每次工具返回都会带 `project`（`id` / `code` / `name`），表示本次调用实际生效的项目；二次确认结果的文案以 `[项目: 名称 (code)]` 开头，请在确认前核对目标项目。

---

## 3. 配置与管理消息订阅（个人中心 & MCP）

平台通知系统遵循 **「个人中心可随时配置 + MCP 工具等价操控」** 原则：新用户默认开启 **站内收件箱（INBOX）** 与 **WebSocket 实时推送（WEBSOCKET）**；外部 Webhook 推送默认关闭，需按需开启并配置通道。

### 3.1 方式一：Web 个人中心可视化配置

访问前端 **`/me`**（个人中心）：
1. **全局总开关**：独立控制 **站内通知 (`inbox_enabled`)**、**WebSocket 实时推送 (`websocket_enabled`)**、**外部通道推送 (`external_push_enabled`)** 以及免打扰时段（`quiet_hours`）。
2. **订阅矩阵勾选**：按 6 大事件分类（批量任务 / 质量告警 / 用例流转 / L2 资产协作 / Telemetry 回填 / 平台运维与审计）逐行勾选 `INBOX`、`WEBSOCKET` 及自定义外部通道；可为每行指定作用域（全部有权限团队 `ALL_ACCESSIBLE` / 指定项目 `DOMAIN` / 指定团队 `PROJECT` / 仅本人发起 `OWN_ONLY`）与条件阈值（如 `pass_rate_below`、`min_fail_count`、`levels`）。
3. **外部通道管理**：在「外部接收渠道」页签点击通道卡片（或「新建通道」）打开配置弹窗，可添加 `GENERIC_WEBHOOK`（或已注册的定制通道插件），填写 URL（保存即做 SSRF 白名单检查）、请求头 / Signing Secret / Bearer Token（Fernet 加密存储与 `***` 脱敏回显），并一键发送测试消息。请求体模板为宽松大编辑器：留空发送标准 JSON 信封；填写后按 Jinja2 沙箱渲染，右上角「可用变量」汇总 `event.*` / `recipient.*` / `agent_hint.*` 与内置函数/过滤器，并列出**全部可订阅事件**（`event_type`）方便按事件类型写条件分支。

### 3.2 方式二：通过 MCP 工具 `manage_notifications` 订阅与操控

> 需令牌包含 `notification:read`；写操作（`update_preferences`、`upsert_matrix`、`test_channel`）需额外包含 `notification:subscribe_self`。

#### Step 1：查看当前可用事件目录、通道类型与条件 Schema

```json
{
  "tool": "manage_notifications",
  "arguments": {
    "action": "catalog"
  }
}
```

#### Step 2：查看或修改全局总开关

```json
{
  "tool": "manage_notifications",
  "arguments": {
    "action": "update_preferences",
    "payload": {
      "inbox_enabled": true,
      "websocket_enabled": true,
      "external_push_enabled": false,
      "quiet_hours": {
        "enabled": true,
        "start": "23:00",
        "end": "08:00"
      }
    }
  }
}
```

#### Step 3：查询现有通道与已保存订阅矩阵

```json
{ "tool": "manage_notifications", "arguments": { "action": "list_channels" } }
{ "tool": "manage_notifications", "arguments": { "action": "get_matrix" } }
```

#### Step 4：增量或全量更新订阅矩阵（`upsert_matrix`）

- 推荐在仅追加/调整少数规则时设置 `"replace": false`（增量幂等更新，不会删掉未列出的已有行）；
- 设置 `"replace": true` 时会以 `rows` **全量替换**当前用户的全部自定义订阅行。

示例：仅订阅任务失败与通过率低于 `95%` 告警到 WebSocket，并通过 `CHANNEL #3` 推送：

```json
{
  "tool": "manage_notifications",
  "arguments": {
    "action": "upsert_matrix",
    "payload": {
      "replace": false,
      "rows": [
        {
          "target_kind": "WEBSOCKET",
          "event_type": "task.failed",
          "enabled": true,
          "scope_type": "ALL_ACCESSIBLE"
        },
        {
          "target_kind": "CHANNEL",
          "channel_id": 3,
          "event_type": "quality.pass_rate_drop",
          "enabled": true,
          "scope_type": "PROJECT",
          "project_id": 12,
          "condition_config": {
            "pass_rate_below": 95.0,
            "levels": ["warning", "error"]
          }
        }
      ]
    }
  }
}
```

> 若引用了不存在的 `channel_id`、`domain_id` 或 `project_id`，接口会明确返回 `422`。
>
> **默认策略与显式接管（R1-A37 / R1-D08）**：event catalog 的 `default_inbox` / `default_websocket` 按事件声明（`quality.pass_rate_drop` 默认均为 `false`，其它事件默认均为 `true`）。某用户只要对某事件保存过**任意**显式订阅行（任意作用域 / 目标），即视为已接管该事件配置，只按匹配当前作用域的显式行投递，不再对未覆盖作用域回退默认开启；只有完全没有该事件显式行时才按事件默认开关投递。前端订阅矩阵按 catalog 默认初始化，保存时显式行原样入库（含 `enabled=false`）。

#### Step 5：拉取未读与回执已读

```json
{
  "tool": "manage_notifications",
  "arguments": {
    "action": "inbox",
    "unread_only": true,
    "compact": true,
    "limit": 20
  }
}
```

处理完告警后消除红点：

```json
{
  "tool": "manage_notifications",
  "arguments": {
    "action": "mark_read",
    "delivery_id": 1088
  }
}
```

亦可一次性全部已读：`manage_notifications(action="mark_all_read")`；或直接让 Agent 挂载只读资源 `agent-eval://me/inbox` 与 Prompt `triage_notification_alert`。

---

## 4. 实时接收推送：`WS /api/v1/ws/notifications` 接入协议

如果希望外部 Agent / 小助手在无公网回调地址的前提下 **秒级收通知**，可使用同一枚具有 `notification:read` scope 的 `ae_pat_*` 建立 WebSocket 长连接：

1. **连接地址与鉴权**：
   - `wss://<你的平台地址>/api/v1/ws/notifications?since_id=<上次收到的最大 inbox_delivery_id>`
   - 请求头携带：`Authorization: Bearer ae_pat_...`
   - PAT（`ae_pat_*` / `ae_adm_*`）不支持调用 `POST /auth/ws-ticket`（返回 `403 PAT_WS_TICKET_UNSUPPORTED`）；ws-ticket 仅用于浏览器 JWT 会话，外部 Agent 直接使用 Authorization 头连接。
2. **建连初始帧**：连接成功后先收到一条就绪帧，随后按 `since_id`（统一使用 `inbox_delivery_id` 游标）补推 `id > since_id` 的**最新 200 条**未读站内消息（按 `inbox_delivery_id` 升序下发）：
   ```json
   {
     "type": "ready",
     "data": {
       "user_id": 7,
       "unread_count": 3,
       "since_id": 1085,
       "replay_truncated": false,
       "missed_count": 0
     }
   }
   ```
   若未读超过 200 条，`ready` 中 `replay_truncated=true` 并额外下发一条 `{"type": "replay_truncated", "data": {"replay_truncated": true, "missed_count": 123, "since_id": 1085, "unread_count": 323}}`；客户端收到后应调用 REST `GET /notifications` 刷新收件箱与未读数（避免漏掉更早未读）。
3. **事件推送帧（`notification.created`）**：消息体内包含 `agent_hint`（含 `project_id`、`project_code`、`resource_type`、`resource_id`、`suggested_tools`、`suggested_prompt`）与 `inbox_delivery_id`（游标优先使用它，缺失时回退 `delivery_id`）。Agent 可据此调用对应 MCP 工具排查。后续工具调用只能落在令牌可访问的项目内：使用带 `X-Project-Id` 的单项目配置时固定在该项目；使用多项目令牌且未绑定连接时，需显式传入白名单内的 `project_id`。
4. **心跳与上行回执**：
   - 服务端在 20 秒无事件时发送 `{"type": "ping", "timestamp": "..."}`；客户端可发送 `{"type": "ping"}` 获取 `pong`。
   - 客户端处理完成后发送 `{"type": "ack", "delivery_id": 1088}` 即可标记已读，服务端会向该用户所有在线连接同步广播 `notification.read` 帧更新未读数。
5. **异常关闭码**：
   - `4401`：令牌失效、过期、被吊销或用户权限/状态不再有效（需停止无限重连并更换有效令牌）；
   - `4403`：缺少 `notification:read` 权限或 `scope`。

---

## 5. 高危动作的两阶段确认（`confirm_token`）

通过 MCP 执行高危或不可逆动作时，平台内置两阶段保护。**需要确认的动作**：

| 类别 | 动作 |
| :--- | : --- |
| 删除 | `manage_case(action="delete")`、各资产的 `delete` / `delete_source` / `delete_capability` / `delete_role`、`manage_notifications(action="delete_channel")`、`manage_ops_workers` 的排空 |
| 批量与真实执行 | `import_or_export_cases(action="import")` 的正式导入（`dry_run=false`）、`create_task` 立即执行（`schedule_type="IMMEDIATE"` 且 `auto_start=true`）、`control_task` 的 `start` / `run_now` / `resume` / `retry_failed` / `continue_rounds` / `retry_cases` / `retry_case` / `abort` / `stop_plan`、真实数据清理 |
| 跨项目传播 | `publish_to_domain`（环境 / Prompt / 口径 / 取数能力 / 外部底座）、Prompt `create_version` / `rollback`（回滚需 `prompt:rollback`）、L2 资产 `deprecate`、候选 `promote` / `reject` / `transfer_to_dev`、环境变量池 `replace_variables`、`manage_case_flow(action="ignore_upstream")`（需 `case:update`，预览目标用例与上游 Diff） |
| 审批与权限 | `manage_approvals` 的 `approve` / `reject` / `request_changes`、用例 `rollback`、重置账号密码 |
| 密钥明文 | 任何工具传入 `mask_secrets=false`（关闭密钥 / 原始报文脱敏） |

> `manage_ops_workers(action="drain_old")` 必须提供 `keep_version`（要保留的 Worker 版本号），缺失时在第一阶段前返回 `422`；`keep_version` 纳入确认指纹并在二次确认后作为 `POST /ops/workers/drain-old` 请求体发送。

普通单条用例的新建与编辑、执行标注等日常动作不需要确认。

1. **第一阶段（预览）**：不传 `confirm_token` 调用工具，返回受影响对象摘要与一枚 120 秒有效的一次性 `confirm_token`。摘要以 `[项目: 名称 (code)]` 开头，`data.target_project` 标明目标项目；指纹严格绑定用户、**签发本次请求的令牌**、工具、动作、目标项目与参数摘要，**不可跨项目、跨令牌或篡改参数重放**。
2. **第二阶段（确认执行）**：Agent 将摘要展示给用户确认后，使用相同目标项目与参数附带 `confirm_token` 再次调用即可生效。

> 关闭脱敏后，后端仍只在令牌持有 `environment:secret_read` / `model:secret_read` 等权限时才返回明文；这类调用会在审计中标记 `secret_unmasked=true`。

---

## 6. 常见问题排查

| 错误码 / 现象 | 原因 | 处理方式 |
| :--- | :--- | :--- |
| `401 Unauthorized` | 令牌不存在、已过期或已吊销（包括修改密码后名下令牌被统一吊销）；或用户已停用 | 在个人中心「MCP 令牌」重新签发并更新客户端请求头 |
| `401 MCP_PAT_REQUIRED` | 生产环境（或未开启 `MCP_ALLOW_DEV_BYPASS`）下请求未携带用户绑定令牌 | 在连接配置的 `headers` 中补充 `Authorization: Bearer ae_pat_...` |
| `403 MCP_PLATFORM_FORBIDDEN` | 使用 `PROJECT` / `USER` 令牌访问平台治理面 | 个人 PAT 仅允许项目内与本人自服务调用；管理面需超管签发 `GLOBAL`（`ae_adm_`）令牌 |
| `403 MCP_SCOPE_FORBIDDEN` | 令牌缺少当前工具或 action 所需 `scope` | 按 §1.2 检查是否缺少 `notification:read` / `notification:subscribe_self` 等 scope |
| `403 MCP_TOOL_FORBIDDEN` | 调用了 `tools/list` 中不可见（令牌无对应权限 scope）的工具 | 按 §1.2 为令牌补充对应 scope，或改用 `tools/list` 返回的工具 |
| `CONFIRM_REQUIRED`（`status_code=428`） | 高危动作缺少有效 `confirm_token`（未确认、已过期、参数或目标项目发生变化，或由另一枚令牌签发） | 先不带 `confirm_token` 调用获取新的预览与 `confirm_token`，核对文案中的目标项目后在 120 秒内携带相同参数重新调用 |
| `MCP_PROJECT_LOCKED` | 连接已绑定项目（`PROJECT` 令牌，或带 `X-Project-Id` 的 `USER` 令牌）却尝试通过请求头或参数切换到其他项目；或目标项目不在 `USER` 令牌白名单内 | 移除冲突的项目参数，使其与连接绑定项目 / 令牌白名单保持一致；确需操作其他项目请另行签发对应项目的令牌 |
| `400 MCP_PROJECT_REQUIRED` | `USER` / `GLOBAL` 令牌的连接未绑定项目，调用项目级工具（或项目级 MCP Resource）时没有传入 `project_id` / `project_code` 且连接头未绑定（不会回退默认项目） | 在工具参数中传入目标项目（`USER` 须在白名单内），或在连接头配置 `X-Project-Id` / `X-Project-Code`（项目级 Resources 必须使用连接头）；可先调用 `get_my_context` 获取项目清单 |
| `422`（保存矩阵时） | `rows` 引用了不存在或不属于本人的 `channel_id`、`domain_id`、`project_id` | 先用 `list_channels` / `get_my_context` 核对真实 ID 后重试 |
| `WS close 4401 / 4403` | PAT 吊销或缺少 `notification:read` | 检查 PAT 有效期与 scope，勿对 `4401`/`4403` 死循环重试 |
