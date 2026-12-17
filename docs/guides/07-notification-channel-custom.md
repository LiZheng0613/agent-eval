---
doc_id: GUIDE-07
title: 外部通知通道与订阅规则定制开发指南（Notification SPI）
status: Accepted
version: 1.0.0
created: 2026-12-06
updated: 2026-12-06
scope: Notifications / Generic Webhook / Python SPI / Event Catalog / Subscription Conditions / Security
---

# 07 · 外部通知通道与订阅规则定制开发指南（Notification SPI）

> 本文是 [`06 · 可插拔通知订阅中心与 MCP 架构`](../architecture/06-notifications-and-mcp-integration.md)（可插拔通知订阅矩阵、默认 WebSocket 推送与移动端 MCP 闭环）的配套开发手册。平台核心只内置标准 WebSocket 实时广播（`WS /api/v1/ws/notifications`）、站内收件箱与 **`GENERIC_WEBHOOK`**；内网私有 IM 机器人、内部小助手网关、特定项目过滤规则或专属事件类型均应通过本文档规定的 **配置** 或 **独立 SPI 插件** 接入，严禁把特定业务线私有协议硬编码进平台核心调度器。

---

## 1. 接入模式总览

| 扩展场景 | 接入模式 | 适用范围 | 扩展点位 |
| :--- | :--- | :--- | :--- |
| **标准 HTTP 推送 / IM 机器人 Webhook** | 模式 A：`GENERIC_WEBHOOK`（零代码） | 目标服务接收 HTTP POST/PUT JSON（含常见内部小助手网关、Webhook 转发器） | 个人中心新建通道或 `POST /api/v1/notifications/channels` |
| **私有协议 / 多步鉴权 / 互动卡片** | 模式 B：Python 通道 SPI 插件 | 需自定义签名、OAuth 换票、内网私有 SDK/协议或双向回调卡片组装 | `backend/agent_eval/services/notifications/channels/plugins/*.py` |
| **外部小助手直连长连接** | 模式 C：WebSocket + MCP 原生接入 | 手机端/内网小助手无需暴露公网 Webhook URL，直接连平台收包并操控 | `WS /api/v1/ws/notifications` + `POST /mcp` |
| **新增业务消息类型** | 模式 D：事件目录注册 | 业务模块或定制包需要向个人中心订阅矩阵新增可勾选的事件行 | `register_notification_event(...)` |
| **定制项目级过滤阈值** | 模式 E：条件规则 SPI 插件 | 除内置 `pass_rate_below` / `min_fail_count` 外需新增自定义筛选规则 | `register_condition(...)` |

---

## 2. 模式 A：`GENERIC_WEBHOOK` 声明式配置字典

### 2.1 配置字段说明（`NotificationChannel.config_json`）

| 字段 | 类型 | 必填 | 脱敏/加密 | 说明 |
| :--- | :--- | :---: | :---: | :--- |
| `url` | string | 是 | 查询串敏感参数加密 + 回显掩码 | 目标 HTTP/HTTPS 地址；保存、更新、测试与发送前均过 [`net_guard.py`](../../backend/agent_eval/core/net_guard.py) `assert_url_syntax` + `assert_url_allowed`（保存阶段即做 DNS 级 SSRF 校验）。含 `access_token` / `key` 等敏感 query 参数时整条 URL Fernet 加密存 `url_encrypted`，回显掩码，发送时递归解密还原 |
| `method` | `"POST"` \| `"PUT"` | 否 | 否 | 默认 `"POST"` |
| `headers` | object | 否 | 敏感头键名加密 | 请求头字典（如 `Content-Type`、`X-Custom-Header`）；`Authorization` / `X-Api-Key` / `X-Auth-Token` 等敏感键名自动存为 `*_encrypted`，回显 `***` |
| `signing_secret` | string | 否 | 是（Fernet） | 可选 HMAC-SHA256 签名密钥；配置后自动注入 `X-AgentEval-Timestamp` 与 `X-AgentEval-Signature: sha256=...` |
| `bearer_token` | string | 否 | 是（Fernet） | 可选 Bearer 令牌；自动注入 `Authorization: Bearer ...` |
| `body_template` | string \| object | 否 | 否 | 留空发送标准信封 JSON；填写时经 [`services/templating/engine.py`](../../backend/agent_eval/services/templating/engine.py) Jinja2 沙箱渲染 |
| `timeout_seconds` | float | 否 | 否 | 单次请求超时（1~15 秒，默认 5.0 秒） |

#### 内网 / 私网目标放行

平台提供 SSRF 出网防护，可拦截 loopback / private（`10.x`、`172.16/12`、`192.168/16`）/
link-local / 保留网段目标，避免 Webhook 被用于 SSRF。该防护由总开关
`SSRF_GUARD_ENABLED` 控制，**默认 `false`（关闭）**，因此默认即可直接配置 `7.x` /
`10.x` 内网接收渠道；如需恢复拦截，可启用总开关或按最小范围放行：

- **总开关（默认关闭）**：`SSRF_GUARD_ENABLED=true` 恢复全部网段拦截；总开关影响
  平台**所有**出站目标（环境底座、LLM、遥测、Webhook），关闭期间仅保留 http/https、
  禁止 URL 嵌入凭据、禁止跟随重定向；
- **最小范围放行（开启总开关时使用）**：`SSRF_ALLOWLIST_CIDRS=10.20.0.0/16`（配合
  `SSRF_ALLOWLIST_HOSTS=gateway.internal.example`），只放行指定网段 / 主机名。

开关为进程启动时读取，修改后需重启后端进程生效。

### 2.2 模板可用上下文变量

渲染 `body_template` 与 `headers` 时可直接使用以下变量：

- `event.event_uid`、`event.event_type`、`event.category`、`event.level`
- `event.title`、`event.message`、`event.created_at`
- `event.project_id`、`event.project_code`、`event.domain_id`、`event.stage`
- `event.resource_type`、`event.resource_id`、`event.actor_username`
- `event.payload`（任务通过率、失败数等脱敏指标字典）
- `agent_hint`（含 `project_id`、`project_code`、`suggested_tools`、`suggested_prompt`）
- `recipient.user_id`、`recipient.username`、`recipient.display_name`

### 2.3 配置模板示例（仅作声明式参考，核心仓不硬编码）

标准小助手网关默认 JSON 信封（留空 `body_template` 时直接发出）：

```json
{
  "schema_version": 1,
  "event_uid": "evt_01hf...",
  "event_type": "task.failed",
  "level": "error",
  "title": "批量回归任务失败",
  "message": "[ask-bill-qa] 夜间回归 #142 完成，通过率 88.0%（失败 6 / 50）",
  "project": { "id": 12, "code": "agent-eval", "stage": "QA" },
  "agent_hint": {
    "project_id": 12,
    "project_code": "ask-bill-qa",
    "resource_type": "batch_task",
    "resource_id": "142",
    "suggested_tools": ["get_task_failures", "get_execution_trace", "control_task"],
    "suggested_prompt": "triage_notification_alert"
  }
}
```

如果内网某个自定义机器人网关只认特定文本字段，直接在界面配置 `body_template` 即可（无需改代码）：

```json
{
  "msgtype": "markdown",
  "markdown": {
    "content": "**{{ event.title }}**\n> 项目：{{ event.project_code or '平台' }}\n> {{ event.message }}\n> 提示助手：可用 project_id={{ agent_hint.project_id }} 调用 {{ agent_hint.suggested_tools | join(', ') }}"
  }
}
```

---

## 3. 模式 B：Python 通道 SPI 插件模板（内网深度定制）

### 3.1 目录与自动发现机制

1. **仓库内放置**：在 `backend/agent_eval/services/notifications/channels/plugins/` 下新建独立文件（例如 `internal_assistant.py`）。`plugins/__init__.py` 启动时自动通过 `pkgutil.iter_modules` 导入非下划线模块；
2. **外部包挂载（免改镜像）**：也可将定制包挂入容器并设置环境变量 `NOTIFICATION_PLUGIN_MODULES=my_corp_plugins.assistant_channel,my_corp_plugins.custom_events`，注册表初始化时会自动导入。

### 3.2 插件代码模板

```python
from typing import Any

from agent_eval.services.notifications.channels.base import (
    ChannelSendContext,
    ChannelSendResult,
)
from agent_eval.services.notifications.channels.registry import register_notification_channel


@register_notification_channel
class InternalAssistantChannel:
    """示例：内网专属小助手网关通道插件。"""

    channel_type = "internal_assistant"
    display_name = "内网小助手网关"
    config_schema: dict[str, Any] = {
        "type": "object",
        "required": ["gateway_url", "bot_id", "app_secret"],
        "properties": {
            "gateway_url": {"type": "string", "title": "网关地址", "format": "uri"},
            "bot_id": {"type": "string", "title": "小助手 Bot ID"},
            "app_secret": {"type": "string", "title": "网关密钥", "x-secret": True},
            "target_user_key": {"type": "string", "title": "接收人标识（默认取用户名）"},
        },
    }

    def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
        # 在此处校验必填字段；敏感字段标记 x-secret 后由平台自动加密为 *_encrypted
        return dict(config)

    async def send(self, ctx: ChannelSendContext) -> ChannelSendResult:
        gateway_url = str(ctx.config["gateway_url"]).rstrip("/")
        target_user = ctx.config.get("target_user_key") or ctx.recipient_username
        body = {
            "bot_id": ctx.config["bot_id"],
            "to_user": target_user,
            "title": ctx.event.title,
            "summary": ctx.event.message,
            "level": ctx.event.level,
            "agent_context": ctx.agent_hint,  # 直接透传给小助手供后续 MCP 操控
        }
        resp = await ctx.http_client.post(
            gateway_url,
            json=body,
            headers={"X-Bot-Secret": str(ctx.config["app_secret"])},
        )
        if 200 <= resp.status_code < 300:
            return ChannelSendResult(ok=True, http_status=resp.status_code)
        return ChannelSendResult(
            ok=False,
            http_status=resp.status_code,
            error_message=f"HTTP {resp.status_code}",
            retryable=resp.status_code >= 500 or resp.status_code == 429,
        )
```

> [!NOTE]
> `config_schema` 中标注 `"x-secret": true` 或命中 [`secret_masker.py`](../../backend/agent_eval/core/secret_masker.py) 敏感词典的字段，前端个人中心会自动渲染为密文输入框并在回显时显示 `***`，后端自动用 `core/crypto.py` Fernet 加密存储；仅在 `send(ctx)` 投递前由框架统一解密注入 `ctx.config`。

---

## 4. 模式 C：扩展自定义事件与订阅条件规则

### 4.1 注册自定义事件类型（个人中心勾选矩阵自动出现）

```python
from agent_eval.services.notifications.catalog import (
    NotificationEventDef,
    register_notification_event,
)

register_notification_event(
    NotificationEventDef(
        event_type="billing.sla_breach",
        category="QUALITY",
        display_name="计费 SLA 响应超时告警",
        description="当关键口径用例 P95 超过项目 SLA 阈值时触发",
        required_permission="task:read",
        scope="PROJECT",
        default_level="warning",
        suggested_tools=("get_task_progress", "compare_environments"),
        suggested_prompt="triage_notification_alert",
    )
)
```

### 4.2 注册自定义订阅条件规则

```python
from agent_eval.services.notifications.conditions import register_condition


@register_condition
class MinP95MsCondition:
    condition_key = "min_p95_ms"
    display_name = "P95 时延高于 (ms)"
    value_schema = {"type": "number", "minimum": 0}

    def matches(self, event, threshold) -> bool:
        p95 = (event.payload or {}).get("p95_ms")
        return p95 is not None and float(p95) >= float(threshold)
```

---

## 5. 模式 D：外部小助手「WebSocket 收包 + MCP 操控」集成规范

对于部署在个人设备/内网边缘、**没有固定公网 Webhook 回调地址**的小助手进程，推荐直接走平台默认提供的双长连接/HTTP 组合：

1. **订阅收消息**：用个人多项目令牌（`USER` `ae_pat_*`，需声明项目白名单并含 `notification:read`）连接 `WS /api/v1/ws/notifications`（Header 携带 `Authorization: Bearer ae_pat_...`，断线重连可带 `?since_id=<last_delivery_id>` 补推）；
2. **解析上下文**：收到 `notification.created` 帧后读取 `data.agent_hint` 中的 `project_id`、`resource_type`、`resource_id` 与 `suggested_tools`；
3. **调 MCP 闭环操控**：携带同一枚 `ae_pat_*` 调用 `POST /mcp`：
   - 查询当前权限与项目清单：`get_my_context`；
   - 按 `agent_hint.project_id` 在**令牌白名单范围内**处理目标项目的诊断或审批，例如 `get_task_failures(task_id=..., project_id=..., compact=True)` 或 `manage_approvals(action="get", approval_id=...)`；如果小助手只负责单个项目，建议改用 `PROJECT` 单项目令牌并在连接头固定 `X-Project-Id`，这样不会误操作其他项目。未绑定连接项目的多项目令牌调用项目级工具时必须显式传入 `project_id`，通知收件箱类工具除外；
   - 遇到高危或审批操作（如 `manage_approvals(action="approve")`、`control_task(action="abort")`），先展示首阶段返回的预览（含目标项目）给手机端用户，用户确认后再携带 120 秒有效的 `confirm_token` 提交执行；
4. **回执消红点**：处理完成后通过 WS 上行 `{"type": "ack", "delivery_id": ...}` 或 MCP `manage_notifications(action="mark_read")` 同步已读状态。

> 只读通知令牌（仅 `notification:read`）同样可见并执行 `manage_notifications` 的 `inbox` / `mark_read` / `mark_all_read` / `catalog` / `get_preferences` / `list_channels` / `get_matrix`；写动作（`update_preferences` / `upsert_matrix` / `test_channel` 等）需额外持有 `notification:subscribe_self`，由 MCP 工具入口与后端双重校验。

---

## 6. 安全与工程红线（定制开发者必读）

1. **禁止自建 `httpx.AsyncClient`**：所有外部请求必须使用 `ctx.http_client`，确保出站域名受 [`net_guard.py`](../../backend/agent_eval/core/net_guard.py) SSRF 白名单监管、禁用重定向（`follow_redirects=False`）并限制超时与响应体上限。
2. **禁止在插件内直连数据库或绕过 RBAC**：插件只负责接收已经过平台 `matcher.py` 验权的 `ChannelSendContext` 并发送消息；不得在插件内跨用户查询或广播。
3. **禁止在外部推送体中夹带敏感原文**：不要把 `TurnTrace` 原始请求/响应、环境登录密码/Cookie 或用例完整账单数据塞进通知体，一律只推脱敏指标摘要与 ID，引导 Agent 通过受控的 `/mcp` 拉取。
4. **必须保留脱敏占位符语义**：修改通道配置时若收到 `"***"`，由框架自动保留原有密文，自定义 `validate_config` 不得把 `"***"` 当作真实密钥覆盖或判空。`PATCH /notifications/channels/{id}` 中与当前脱敏回显完全一致的 URL 保留原值；含 `***` 但试图局部修改主机的 URL 会明确返回 `422`（需重新输入完整 URL 或保持原值不变）；字典配置（如 `headers`）提交中缺失的 key 真实删除，值为 `"***"` 的 key 保留原密文，新增 / 修改的非 `"***"` 值正常覆盖。

---

## 7. 零外部依赖插件单测模板

```python
import httpx
import pytest

from agent_eval.services.notifications.channels.base import (
    ChannelSendContext,
    NotificationEventSnapshot,
)


@pytest.mark.asyncio
async def test_internal_assistant_channel_send():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = request.content.decode("utf-8")
        return httpx.Response(200, json={"ok": True})

    channel = InternalAssistantChannel()
    ctx = ChannelSendContext(
        event=NotificationEventSnapshot(
            event_uid="evt_test_1",
            event_type="task.failed",
            category="TASK",
            level="error",
            title="回归任务失败",
            message="项目 ask-bill-qa 任务 #142 失败 6 条",
            project_id=12,
            project_code="ask-bill-qa",
            domain_id=3,
            stage="QA",
            resource_type="batch_task",
            resource_id="142",
            actor_username="qa_runner",
            payload={"pass_rate": 88.0, "failed_count": 6},
        ),
        agent_hint={
            "project_id": 12,
            "project_code": "ask-bill-qa",
            "suggested_tools": ["get_task_failures"],
        },
        recipient_user_id=7,
        recipient_username="alice",
        channel_id=1,
        channel_name="我的小助手",
        config={
            "gateway_url": "https://assistant.corp.local/hook",
            "bot_id": "bot_1",
            "app_secret": "sec_123",
        },
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    res = await channel.send(ctx)
    assert res.ok is True
    assert captured["headers"]["x-bot-secret"] == "sec_123"
    assert "agent_context" in captured["body"]
```

---

## 8. 相关文档

- 架构基准：[`06 · 可插拔通知订阅中心与 MCP 架构`](../architecture/06-notifications-and-mcp-integration.md)
- MCP 协议与令牌：[`06 · 可插拔通知订阅中心与 MCP 架构`](../architecture/06-notifications-and-mcp-integration.md)、[`01 · 权限体系、多租户隔离与安全架构`](../architecture/01-rbac-multi-tenant-and-security.md)
- 模板沙箱语法：[`04 · 模板变量与 Jinja2 表达式语法指南`](04-template-expression-syntax.md)
- Telemetry 底座插件范式参考：[`02 · 外部运行底座 Trace 回填定制指南`](02-telemetry-provider-custom.md)
