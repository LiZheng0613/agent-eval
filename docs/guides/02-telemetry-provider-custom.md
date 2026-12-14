---
doc_id: GUIDE-02
title: 外部运行底座 Trace 回填定制开发指南（TelemetryProvider SPI）
status: Accepted
version: 1.0.0
created: 2026-12-05
updated: 2026-12-05
scope: Telemetry Provider / Declarative HTTP / Python SPI / Trace Enrichment / Plugin Testing
---

# 02 · 外部运行底座 Trace 回填定制开发指南（TelemetryProvider SPI）

> 本文是 [`03 · 被测 Agent 协议对接与外部底座`](../architecture/03-agent-integration-and-telemetry.md)（多步鉴权链、执行隔离 Cookie 与可插拔调用链异步回填）的配套开发手册。平台核心只提供抽象 SPI、注册表、声明式 HTTP 采集器与并发安全合并引擎；任何具体底座（如 GDE）的私有 URL、字段过滤与分页规则都必须以**配置**或**独立插件**形式接入，禁止改动评测主干。

---

## 1. 适用范围与两种接入模式

| 模式 | 适用场景 | 接入成本 | 入口 |
| :--- | :--- | :--- | :--- |
| **模式 A：`GENERIC_HTTP`** | 接口规范稳定，列表/详情都能用 JSONPath 表达 | 零代码，只填 JSON | `TelemetryProvider.collector_config` |
| **模式 B：Python SPI 插件** | 动态分页、多级签名、模糊时间窗 + 摘要交集排序、多段流合并 | 编写独立插件文件 | `backend/agent_eval/services/telemetry/plugins/*.py` |

两种模式共用同一套执行契约：

- 阶段 A（`collect_session_sync`）默认最多等待 `sync_timeout_seconds`（默认 3s），超时立即降级为 `PENDING`，**绝不阻塞主对话与判分 SLA**；
- 阶段 B（`collect_turns_async`）由 cron 退避重试，按 `track_key` 把多套轨道增量合并进 `.json.zst`；
- 所有查询结果、模型思考、节点链只落冷盘 `turns.{idx}.telemetry_tracks`，`turn_trace` 表零新增列；
- 合并前在 `FOR UPDATE` 行锁内校验 `reclaim_count` 与状态围栏，绝不覆盖同步阶段的 `tool_calls` / `generated_sql` / `raw_db_data` / 主回答 / 判分字段。

---

## 2. 模式 A：`GENERIC_HTTP` 声明式配置字段字典

`collector_config` 顶层仅两个可选键：

```json
{
  "sync_session_step": { "...": "阶段 A 实时会话轨道" },
  "async_detail_pipeline": { "...": "阶段 B 异步详情管线" }
}
```

### 2.1 `sync_session_step`

| 字段 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `enabled` | bool | 是 | 是否启用阶段 A |
| `method` / `path` | string | 是 | 请求方法与相对路径（拼接 `TelemetryProvider.base_url`） |
| `query_params` | object | 否 | 支持 `{{session_id}}`、`{{binding.agent_code}}` 等模板 |
| `body` | object | 否 | GET/DELETE 作为 query，其余作为 JSON body |
| `turns_array_path` | JSONPath | 是 | 例如 `$.data.items[*]` |
| `turn_match_by` | string | 否 | `index_or_query`（默认）/ `query` |
| `match_fields` | array | 否 | `turn_match_by=query` 或按查询兜底匹配时的候选字段名，默认 `["userQuery","query","question"]`；底座字段不同时显式覆盖，禁止改代码 |
| `track_key` | string | 是 | 轨道标识，如 `session_sync` |
| `track_label` | string | 是 | 前端展示名 |
| `field_mapping.nodes` | JSONPath | 是 | 节点数组，如 `$.steps[*]` |
| `field_mapping.model_thinking` | JSONPath | 否 | 实时思考摘要 |
| `field_mapping.data_queries_rule` | object | 否 | 从节点中抽取查询记录 |

`data_queries_rule`：

| 字段 | 说明 |
| :--- | :--- |
| `from_nodes_where` | 例如 `$.kind in ['SQL', 'CYPHER']` |
| `statement_path` | 相对节点的语句路径，如 `$.input.query` |
| `result_path` | 相对节点的结果路径，如 `$.output`（含 `columns` / `rows` 时自动转二维表） |

### 2.2 `async_detail_pipeline`

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `enabled` | bool | 是否启用阶段 B |
| `track_key` / `track_label` | string | 异步轨道标识（如 `detail_async`） |
| `search_step` | object | 列表查询：`method` / `path` / `body` / `items_path` |
| `filter_match_rules.strategy` | string | `ALL_MATCH` / `ANY_MATCH` |
| `filter_match_rules.predicates[]` | array | `item_field` + `equals_turn_field` 或 `equals_var`，可带 `normalize: trim` / `optional: true` |
| `detail_step` | object | 详情拉取：`method` / `path` / `query_params` / `field_mapping` |
| `detail_step.field_mapping.data_queries_path` | JSONPath | 查询数组，如 `$.data.dbExecutions[*]` |
| `detail_step.field_mapping.data_query_schema` | object | 把数组元素映射为 `engine` / `statement` / `params` / `status` / `latency_ms` / `columns` / `rows` / `raw_result` / `error_message` |

> 列表查询自身的时间窗请直接在 `search_step.body` 用 `{{execution_started_ms}}` / `{{execution_finished_ms}}` 模板声明（如示例中的 `startTime` / `endTime`）。实现层不读取已废弃的 `fallback_time_window_ms`，请勿再配置该字段。

### 2.3 典型 GDE 类「列表过滤 → 详情补全」配置示例

```json
{
  "sync_session_step": {
    "enabled": true,
    "method": "GET",
    "path": "/api/session/list",
    "query_params": { "sessionId": "{{session_id}}" },
    "turns_array_path": "$.data.items[*]",
    "track_key": "session_sync",
    "track_label": "底座会话实时链",
    "field_mapping": {
      "model_thinking": "$.thinking",
      "nodes": "$.steps[*]",
      "data_queries_rule": {
        "from_nodes_where": "$.kind in ['SQL', 'CYPHER']",
        "statement_path": "$.input.query",
        "result_path": "$.output"
      }
    }
  },
  "async_detail_pipeline": {
    "enabled": true,
    "track_key": "detail_async",
    "track_label": "底座深度异步链",
    "search_step": {
      "method": "POST",
      "path": "/api/trace/query-list",
      "body": {
        "agentCode": "{{binding.agent_code}}",
        "startTime": "{{execution_started_ms - 5000}}",
        "endTime": "{{execution_finished_ms + 30000}}"
      },
      "items_path": "$.data.records[*]"
    },
    "filter_match_rules": {
      "strategy": "ALL_MATCH",
      "predicates": [
        { "item_field": "$.userQuery", "equals_turn_field": "query", "normalize": "trim" },
        { "item_field": "$.userId", "equals_var": "userid", "optional": true }
      ]
    },
    "detail_step": {
      "method": "GET",
      "path": "/api/trace/detail",
      "query_params": { "traceId": "{{matched.traceId}}" },
      "field_mapping": {
        "model_thinking": "$.data.reasoningContent",
        "nodes": "$.data.spans[*]",
        "data_queries_path": "$.data.dbExecutions[*]",
        "data_query_schema": {
          "engine": "$.engine",
          "tool_name": "$.toolName",
          "statement": "$.script",
          "params": "$.params",
          "status": "$.status",
          "latency_ms": "$.costMs",
          "columns": "$.result.columns",
          "rows": "$.result.rows",
          "raw_result": "$.result"
        }
      }
    }
  }
}
```

**调优建议**：

1. `sync_timeout_seconds` 保持 2~3s；任何可疑慢接口都不要放到阶段 A。
2. 列表接口必须能按 `execution_started_ms` / `execution_finished_ms` 限定时间窗，避免全量扫描。
3. 只要详情存在异步延迟，就应让阶段 A 返回 `partial`，由阶段 B 继续补全。
4. `track_key` 在同一 Provider 内保持稳定；前端按实际轨道动态渲染，不需要改代码。

---

## 3. 模式 B：Python SPI 插件模板

### 3.1 目录与注册

在 `backend/agent_eval/services/telemetry/plugins/` 下新建独立文件（例如 `gde_custom.py`），使用注册表装饰器：

> **自动发现**：`plugins/__init__.py` 在注册表初始化时用 `pkgutil.iter_modules` 自动导入本目录下所有非下划线开头的模块。只需「新建文件 + `@register_telemetry_provider`」即可生效，**不需要**修改 `registry.py` 或任何工厂代码。导入失败的插件会记录日志但不影响进程启动。

```python
from agent_eval.services.telemetry.base import (
    TelemetryCollectContext,
    TelemetryCollectResult,
    TelemetryTrackPayload,
    TurnTelemetryPatch,
)
from agent_eval.services.telemetry.registry import register_telemetry_provider


@register_telemetry_provider
class GdeCustomProvider:
    provider_type = "gde_custom"
    display_name = "GDE 内部观测回填插件"
    config_schema = {
        "type": "object",
        "properties": {
            "agent_code": {"type": "string"},
            "page_size": {"type": "integer", "default": 50},
        },
    }

    def __init__(self, config: dict | None = None):
        self.config = config or {}

    async def health_check(self, client, config):
        response = await client.get("/api/health")
        return response.status_code < 500, f"HTTP {response.status_code}"

    async def collect_session_sync(self, ctx: TelemetryCollectContext):
        # 阶段 A：实时 /session/list 一次性拿会话级轻轨迹，独立写 session_sync 轨道
        if not ctx.session_id:
            return TelemetryCollectResult.retry_later("尚无 session_id，交由异步处理")
        response = await ctx.http_client.get(
            "/api/session/list", params={"sessionId": ctx.session_id}
        )
        patches = parse_session_list_to_patches(response.json(), ctx.turns)
        # 若环境开启异步详情补全，返回 partial 交由阶段 B 继续拉思考 / SQL/Cypher / 隐藏工具
        return TelemetryCollectResult.partial(patches, reason="等待异步 trace-detail")

    async def collect_turns_async(self, ctx: TelemetryCollectContext):
        # 阶段 B：列表查询 → 条件过滤 → 详情补全
        candidates = await query_gde_trace_list(ctx.http_client, ctx)
        matched = match_candidates_to_turns(candidates, ctx.turns, ctx.request_variables)
        if len(matched) < len(ctx.turns):
            partial_patches = await fetch_details_batch(ctx.http_client, matched)
            return TelemetryCollectResult.retry_later(
                reason=f"已匹配 {len(matched)}/{len(ctx.turns)} 轮，等待底座异步落库",
                patches=partial_patches,
            )
        full_patches = await fetch_details_batch(ctx.http_client, matched)
        return TelemetryCollectResult.complete(full_patches)
```

### 3.2 数据 DTO 契约

插件只返回纯数据 DTO，禁止写 `TurnTrace`、禁止手写 SQL：

- `TurnTelemetryPatch(turn_index, tracks={track_key: TelemetryTrackPayload}, extra=...)`
- `TelemetryTrackPayload(track_key, track_label, status, model_thinking, data_queries, nodes, trace_url, raw_payload)`
- `DataQueryTrace(seq, engine, tool_name, statement, datasource, params, status, latency_ms, row_count, columns, rows, raw_result, error_message)`
- `TelemetryStepNode(node_id, kind, name, parent_id, status, latency_ms, hidden, input_data, output_data, raw)`

### 3.3 安全与工程硬规范（必读）

1. **禁止自建 `httpx.AsyncClient`**：必须使用 `ctx.http_client`。平台已注入底座 mTLS / Bearer / Basic / Header，强制 `follow_redirects=False`、SSRF 白名单、超时与响应字节上限。
2. **禁止手写 SQL 或直接写 `TurnTrace` / 数据库**：所有落库由平台在行锁 + RLS + `redact_secrets` 下统一完成。
3. **必须做局部成功容错**：5 轮里只查到 3 轮时，用 `retry_later(patches=已匹配)` 返回，禁止抛异常拖死整条 Trace。
4. **禁止在插件里读环境变量中的用户 Token/Cookie**：需要底座鉴权时使用 Provider 自己的 `auth_config`。
5. **禁止跨执行缓存**：插件无状态，每次调用只处理传入的 `ctx`。

---

## 4. 基于录制样本的 0 外部依赖单测

`TelemetryProviderContractTest` 提供统一断言工具；把真实响应录制为 JSON 样本即可离线回归：

```python
import httpx

from agent_eval.db.base import now
from agent_eval.services.telemetry.base import (
    TelemetryCollectContext,
    TelemetryProviderContractTest,
    TurnInputSnapshot,
)


# recorded_transport 由使用方自行实现：返回 httpx.MockTransport，
# 按请求 path/params 从 recorded_case 中取录制 JSON 应答即可。
def recorded_transport(recorded_case: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        payload = recorded_case.get(request.url.path) or {}
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


class TestGdeCustomProvider(TelemetryProviderContractTest):
    provider_factory = GdeCustomProvider
    recorded_case = {
        "/api/session/list": {...},
        "/api/trace/query-list": {...},
        "/api/trace/detail": {...},
    }

    async def test_detail_track_has_thinking_and_queries(self, tmp_path):
        provider = self.provider_factory({})
        ctx = TelemetryCollectContext(
            execution_id=1,
            trace_uid="trace",
            project_id=1,
            session_id="sess",
            started_at=now(),
            finished_at=now(),
            hook_variables={"conversation_id": "conv"},
            request_variables={"userid": "u1"},
            binding_config={"agent_code": "bill-qa"},
            provider_config={},
            turns=(
                TurnInputSnapshot(
                    turn_index=1,
                    query="本月账单",
                    final_answer="100 元",
                    session_id="sess",
                    started_at=now(),
                    finished_at=now(),
                ),
            ),
            http_client=httpx.AsyncClient(transport=recorded_transport(self.recorded_case)),
        )
        result = await provider.collect_turns_async(ctx)
        track = self.assert_track(result.patches[0], "detail_async")
        assert track.model_thinking
        for query in track.data_queries:
            self.assert_data_query_fields(query)
```

建议至少覆盖：

- 阶段 A 成功 / 超时降级；
- 列表为空、部分匹配、全量匹配三种状态；
- 单轮多次 SQL + Cypher 与 `columns/rows`；
- 畸形 JSON、超时、5xx 等故障注入（断言 `retry_later` / `permanent_error`，不抛出到调度循环）。

---

## 5. 排查路径

1. Trace 页头状态胶囊：`PENDING` → `PARTIAL` → `ENRICHED` / `FAILED`。
2. 「重拉调用链」按钮在 `PENDING` / `PARTIAL` / `FAILED` / `ENRICHED` 均可见：`PENDING`/`PARTIAL` 会同时轻量自动刷新；`FAILED` 手工重拉会把 `telemetry_attempts` 重置为 0，重新走完整退避序列；`ENRICHED` 也可再次重拉。冷却默认 10s（由 `control_store` 固定窗口限流，多实例一致）。
3. **批量任务级重拉**（`POST /tasks/{task_id}/telemetry/refresh`，任务详情页「重拉调用链」按钮）：底座因网络 / 阻塞延迟一两个小时才上报调用链、阶段 B 有限退避已收敛（`ENRICHED` / `FAILED`）时使用。一次把批次内所有已结束执行（不论此前 `NONE` / `ENRICHED` / `FAILED` / `PARTIAL`）重置为 `PENDING`、`telemetry_attempts=0`，由阶段 B 按 `track_key` 整轨覆盖旧数据；`QUEUED` / `RUNNING` 的在途执行跳过并在返回中计数。仅同步轨道的底座需先写冷盘 `pending_sync_fallback` 标记（逐文件 I/O），由后台协程分批完成，接口立即返回 `background=true`。冷却同样 10s（按 `项目:任务` 限流）。
4. `execution_record.telemetry_attempts` 查看重试次数；`.json.zst` 根键 `telemetry.last_error` 查看错因。
5. 抽屉「执行」Tab 顶部轨道切换器可对照同步调用链与外部多轨，确认是否互不覆盖。

---

## 6. 相关文档

- 架构基准：[`03 · 被测 Agent 协议对接与外部底座`](../architecture/03-agent-integration-and-telemetry.md)
- 模板表达式语法：[`04 · 模板变量与 Jinja2 表达式语法指南`](04-template-expression-syntax.md)
- Trace 数据契约：[`06 · 用例执行详情与对话轮次 Trace 数据契约`](06-case-trace-data-contract.md)
- Agent 接入与前置接口：[`01 · Agent 真实报文对接配置指南`](01-agent-integration.md)
