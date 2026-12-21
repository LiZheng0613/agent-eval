---
doc_id: FEATURE-03
title: 被测 Agent 协议对接、模板提取与外部底座 Trace 回填
status: Accepted
version: 2.1.0
updated: 2026-12-21
scope: Environment / Auth Pipeline / CookieJar / Templating / Extractors / TelemetryProvider SPI / Multi-Turn Debug & Audit Hook
---

# 03 · 被测 Agent 协议对接、模板提取与外部底座 Trace 回填

本文档整合平台 **被测执行环境配置、多步前置鉴权链（`pre_hooks[]`）与执行隔离 `CookieJar`、Jinja2 沙箱模板语法、响应字段条件提取器、以及外部运行底座（`TelemetryProvider`）两阶段 Trace 回填开发规范**。

---

## 1. 被测执行环境与鉴权链路

### 1.1 基础协议与会话模式

| 配置项 | 说明 |
| :--- | :--- |
| **接口协议** | `base_url`、`api_method`、`api_path`、`is_stream`（JSON 非流式 / SSE 流式）、`timeout_seconds`（1–3600s）、`max_concurrency`（1–1000，默认 10）、`verify_ssl` |
| **会话模式（`session_mode`）** | `SERVER_RETURNED`（默认：首轮 `session_id` 渲染为空串，由响应提取器回填供后续轮次使用）；`CLIENT_GENERATED`（执行开始生成 `exec-{execution_id}-xxxxxxxx`，全程各轮一致） |
| **Basic 鉴权** | 自动生成 `Authorization: Basic ...` 作用于前置与主请求（若请求头模板显式指定 `Authorization` 则以模板为准）；密码 Fernet 加密存储 |
| **mTLS 双向证书** | 支持客户端证书 PEM、私钥 PEM、可选私钥口令与自定义 CA PEM；加密落库，运行期写入仅当前进程可读的临时文件，适配器结束后立即销毁 |
| **多轮联调与预览** | `POST /environments/{env_id}/debug-chat`（与同域代理 `POST /domain-debug/{env_id}/debug-chat`）支持可选 `case_id`、`session_id`、`history[]`、`turn`，跨轮沿用会话且不写执行记录；`POST /environments/{env_id}/preview` 支持 `turn >= 2` 自动注入样例历史与模拟 `session_id` 核对续聊报文 |

### 1.2 前置钩子与多步鉴权链（`pre_hook` / `pre_hooks[]`）

执行优先级：**若 `pre_hooks` 为非空数组则按序执行 `pre_hooks[]`，否则回退旧版单步 `pre_hook`**。每次执行完全独立，**绝不跨执行/跨用例共享 Token 或 Cookie**（多 ToC 测试账号混跑零串号）。

`pre_hooks[]` 单步配置字段：

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `step_id` / `name` / `enabled` | string / bool | 步骤标识、展示名与启用开关 |
| `skip_if` | string | Jinja2 沙箱布尔表达式（如 `auth_token is defined and auth_token`），求值为真跳过该步 |
| `method` / `base_url` / `path` | string | 支持独立认证主机 `base_url`（留空复用环境 `base_url`；保存与运行期均经 `net_guard` SSRF 校验）；`GET`/`DELETE` 下 `body` 自动转 query params |
| `headers` / `cookies` / `body` | object / any | 全量支持模板渲染 |
| `forward_cookies_across_hosts` | bool | 默认 `true`：将该步服务端返回的 `Set-Cookie` 同步写入本执行桥接池。桥接严格按 RFC 6265 域匹配：`Domain=.corp.com` 等带 Domain 属性的 Cookie 可带到同域 / 子域；host-only Cookie（无 Domain）只回发原主机。跨主机传递 host-only 票据须显式使用 `extract` 提取后经 `cookies_template` 注入 |
| `extract` | object | 支持简写 `"$.data.token"` 或三元提取 `{"source": "body\|header\|cookie", "expr": "...", "required": true}` |

此外，环境提供 `cookies_template` 字段，可结合 `CookieJar` 与模板变量向主对话请求显式注入 Cookie。

---

## 2. 模板变量与 Jinja2 沙箱表达式语法

适用于 `headers_template`、`body_template`、`cookies_template`、前置钩子 `headers`/`body`/`path` 以及 Prompt 模板，基于 `Jinja2 SandboxedEnvironment`（禁用 `__class__` / `__globals__`、禁用 `eval`、关闭 HTML 自动转义、编译结果按字符串缓存）。

### 2.1 变量优先级与运行时保留变量

合并优先级（高 → 低）：**运行时变量 > 静态多轮轮级 `turn_vars` > 用例 `request_variables` > 前置钩子提取变量（后步覆盖前步） > 环境变量池**。

| 运行时变量 | 说明 |
| :--- | :--- |
| `query` | 本轮用户提问 |
| `session_id` | 当前会话标识（`SERVER_RETURNED` 首轮为空串） |
| `history` / `history_text` | 历史对话的 OpenAI messages 数组 / 纯文本 |
| `turn` | 当前轮次（从 1 开始） |
| `timestamp_iso` | 请求时刻 ISO 8601 时间戳（每轮刷新） |
| `idempotency_key` | 故障接管幂等键 `exec-{execution_id}-r{reclaim_count}-t{turn_index}`（有写副作用 Agent 可配 `"Idempotency-Key": "{{idempotency_key}}"`） |

- 整值占位符（如 `"{{history}}"`）保留原始对象/数组/数字类型；混合文本与表达式输出字符串；
- **严格模式**：缺失变量（未定义或 `null`）保留原文并报 `ERROR(BUSINESS)` 不重试；使用 `| default('x')` 或 `is defined` 时视为可选不报错；「报文预览」接口将缺失与语法错误输出到 `warnings` 不中断。

### 2.2 内置与平台扩展过滤器 / 全局函数

- **Jinja2 常用过滤器**：`trim`、`upper`、`lower`、`capitalize`、`title`、`replace(old, new)`、`truncate(n)`、`length`、`int`、`float`、`round`、`first`、`last`、`join(sep)`、`sort`、`unique`、`tojson`、`urlencode`；表达式内字符串拼接用 `~`（过滤器优先级高于 `~`，建议加括号 `('A ' ~ 'B C') | replace(' ', '')`）。
- **平台扩展过滤器**：`md5`、`sha256`、`base64` / `base64_encode`、`base64_decode`、`url_encode`（含 `/` 编码）、`url_decode`。
- **全局函数**：`now(fmt='%Y-%m-%d %H:%M:%S')`、`uuid()`（随机 UUID4）。
- **代码扩展能力包**（`backend/agent_eval/services/templating/`）：提供 `render_structure`、`render_text`、`render_prompt`、`find_variables`、`register_filter`、`register_global`、`available_filters`、`available_globals`。

---

## 3. 响应字段提取器（`extractors`）

支持对 `final_answer`、`session_id`、`intent`、`generated_sql`、`api_params`、`raw_db_data`、`tool_calls` 等任意白盒字段配置**字符串 JSONPath** 或 **条件规则对象（`{"rules": [...]}`）**，可字段级混用，流式（SSE）与非流式（JSON）语义一致。

### 3.1 条件规则求值语法

提取文档在 SSE 下为 `{"_frames": [第1帧, ...], "_content": "聚合文本", ...合并元数据}`（`_frames` 最多保留 300 帧：前 10 + 最新 290，排在最前故 `$..` 保持帧到达序）；非流式下 `_frames=[]`。

- **规格级字段**：`rules`（必填，if/elif/else 按序取首个非空产出）、`fallback_content`（默认 `true`，全未命中回退 SSE 聚合文本）、`legacy_fallback`（默认 `false`，是否再走内置兜底路径）。
- **规则级字段**：
  - `id`：规则标识（写入 Trace `extraction` 节点便于排障）；
  - `path`（必填）：`jsonpath-ng` 扩展语法（支持 `[?(@.type=='chart')]`、`$..`、`&&`/`||`）；
  - `occurrence`：`first`（默认） / `last` / 整数下标（取最后一个匹配统一用 `"occurrence": "last"`，不要用 `[-1]`）；
  - `take`：命中节点上的相对路径数组（必须以 `$` 开头，如 `["$.message", "$..message"]`）；
  - `take_join`：跨层级宽容拼接 `{"fields": ["$.message", "$.payload.detail", "parent::$.remark"], "separator": "\n"}`（跳过空字段，非字符串序列化为 JSON）；
  - `take_parent`：命中节点最近对象祖先上的相对路径数组（在 `take` / `take_join` 之后尝试）；
  - 不配 `take*` 时直取匹配值本身。

```json
{
  "final_answer": {
    "rules": [
      {
        "id": "IF-last-chart",
        "path": "$..[?(@.type=='chart')]",
        "occurrence": "last",
        "take": ["$.message", "$..message"],
        "take_parent": ["$.message"]
      },
      { "id": "ELSE-last-context", "path": "$..context", "occurrence": "last" }
    ],
    "fallback_content": true
  },
  "session_id": "$.data.sessionid"
}
```

- **校验与容错**：条件规则在保存环境时做严格 422 校验（指明 `extractors.<field>.rules[i]`）；运行期非法表达式按未命中降级不中断批量任务；命中详情写入原始报文 `extraction` 节点。

---

## 4. 外部运行底座（`TelemetryProvider`）与两阶段 Trace 回填

平台核心提供 L2 共享资源 `telemetry_provider`、抽象 SPI、声明式 HTTP 采集器与并发安全合并引擎，支持在不改动主干的前提下把外部 Agent 底座的 **模型思考（`model_thinking`）、隐藏工具调用节点（`nodes`）、SQL/Cypher 查询与结果表（`data_queries`）** 按多轨道增量合并写入冷盘 `.json.zst` 的 `turns.{idx}.telemetry_tracks`（`turn_trace` 表零新增列）。

### 4.1 两阶段采集与状态流转

1. **阶段 A（同步采集 `collect_session_sync`）**：主对话结束后尝试拉取会话级实时轨迹，受 `sync_timeout_seconds`（默认 3s）硬限制，超时或 Provider 并发槽位满立即降级为 `PENDING`，**绝不阻塞主对话与判分 SLA**。若底座仅配置了同步轨道而无异步管线，会在冷盘标记 `pending_sync_fallback=True` 交由阶段 B 补拉。
2. **阶段 B（异步回填 `collect_turns_async`）**：由 `cron` 周期调度（`TELEMETRY_BACKFILL_CONCURRENCY` 默认 8，可按部署规格通过环境变量调整），按 `async_retry_delays`（默认 `[5, 15, 45, 120]` 秒）退避重试，支持受控 Provider 槽位限流（槽位满顺延不消耗重试次数）；合并落盘前在 `FOR UPDATE` 行锁内校验 `reclaim_count` 围栏，且绝不覆写同步主回答与判分字段。
3. **四态展示**：`NONE` / `PENDING` / `PARTIAL` / `ENRICHED` / `FAILED`；前端 `TelemetryTrackPanel` 按 `track_key` 动态渲染多轨道与 SQL/Cypher 结果二维表，支持手工重拉（`POST /executions/{id}/telemetry/refresh` 或 MCP `refresh_execution_telemetry`）。
4. **冷盘回填后置轨迹审计钩子（`ARCH-011`）**：当阶段 B 收敛至 `ENRICHED` 时，`scheduler.py::_commit_result` 自动触发纯函数审计器 `services/telemetry/trajectory_audit.py`，消费冷盘 `turns.*.telemetry_tracks.*.nodes[]` 产出多轮风险标（`STALE_CACHE_SUSPECT` / `NULL_OR_ERROR_HALLUCINATION` / `REDUNDANT_NODE_CALL` / `LUCKY_PASS`）与白盒根因，追加写至 `ExecutionRecord.trajectory_flags`、`diagnostics.telemetry_audit` 与 `TurnTrace.checkpoint_result.telemetry_audit`；**严格不覆写 `pass_flag`、`total_score`、`status`**（详见 [`09-multi-turn-evaluation-and-audit.md`](09-multi-turn-evaluation-and-audit.md)）。

### 4.2 模式 A：`GENERIC_HTTP` 声明式配置字典（零代码）

`TelemetryProvider.collector_config` 包含两个可选顶层键：

- **`sync_session_step`**：`enabled`、`method`、`path`、`query_params`（支持 `{{session_id}}` / `{{binding.*}}`）、`body`、`turns_array_path`（如 `$.data.items[*]`）、`turn_match_by`（`index_or_query` \| `query`）、`match_fields`（默认 `["userQuery","query","question"]`）、`track_key`、`track_label`、`field_mapping`（`nodes`、`model_thinking`、`data_queries_rule.{from_nodes_where, statement_path, result_path}`）。
- **`async_detail_pipeline`**：`enabled`、`track_key`、`track_label`、`search_step`（`method` / `path` / `body` 支持 `{{execution_started_ms}}` 与 `{{execution_finished_ms}}` / `items_path`）、`filter_match_rules`（`strategy: ALL_MATCH|ANY_MATCH` + `predicates[{item_field, equals_turn_field|equals_var, normalize, optional}]`）、`detail_step`（`method` / `path` / `query_params` 支持 `{{matched.*}}` / `field_mapping.{model_thinking, nodes, data_queries_path, data_query_schema}`）。

### 4.3 模式 B：Python SPI 插件扩展（`services/telemetry/plugins/*.py`）

针对动态分页、复杂签名、模糊时间窗交集匹配等场景，在 `backend/agent_eval/services/telemetry/plugins/` 下新建模块并用 `@register_telemetry_provider` 装饰（`pkgutil.iter_modules` 自动发现，无需修改注册表）：

```python
from agent_eval.services.telemetry.base import (
    TelemetryCollectContext, TelemetryCollectResult,
)
from agent_eval.services.telemetry.registry import register_telemetry_provider

@register_telemetry_provider
class CustomTelemetryProvider:
    provider_type = "custom_provider"
    display_name = "自定义观测底座"
    config_schema = {"type": "object", "properties": {"agent_code": {"type": "string"}}}

    async def health_check(self, client, config) -> tuple[bool, str]: ...
    async def collect_session_sync(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult: ...
    async def collect_turns_async(self, ctx: TelemetryCollectContext) -> TelemetryCollectResult: ...
```

**SPI 开发硬规范**：
1. **严禁自建 `httpx.AsyncClient`**：必须使用 `ctx.http_client`（已由框架注入 mTLS/Bearer/Basic 鉴权、`follow_redirects=False`、SSRF 白名单、超时与响应体上限）；
2. **严禁直接写数据库或 `TurnTrace`**：仅返回标准纯数据 DTO（`TurnTelemetryPatch` / `TelemetryTrackPayload` / `DataQueryTrace` / `TelemetryStepNode`）；
3. **局部成功容错**：多轮仅命中部分轮次时返回 `TelemetryCollectResult.retry_later(reason=..., patches=已匹配)`；
4. **插件无状态、零外部依赖单测**：结合 `httpx.MockTransport` 录制样本即可离线完成回归测试。
