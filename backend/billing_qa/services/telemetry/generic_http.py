"""声明式通用 HTTP 采集器（模式 A，零代码配置）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

import httpx

from billing_qa.core.net_guard import assert_relative_path
from billing_qa.services.adapter.extractor import extract_value
from billing_qa.services.telemetry.base import (
    DataQueryTrace,
    TelemetryCollectContext,
    TelemetryCollectResult,
    TelemetryStepNode,
    TelemetryTrackPayload,
    TurnTelemetryPatch,
)
from billing_qa.services.telemetry.client import MAX_RESPONSE_BYTES, read_bounded_response
from billing_qa.services.templating.engine import render_structure

_MAX_RESPONSE_BYTES = MAX_RESPONSE_BYTES


class TelemetryProviderError(RuntimeError):
    """插件解析或底座响应异常（由调度器统一收敛为 FAILED / RETRY_LATER）。"""


class GenericHttpTelemetryProvider:
    """通过 JSONPath 声明式映射任意标准观测平台的通用采集器。"""

    provider_type = "GENERIC_HTTP"
    display_name = "通用声明式 HTTP 采集器"
    config_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "sync_session_step": {"type": "object"},
            "async_detail_pipeline": {"type": "object"},
        },
    }

    def __init__(self, config: dict[str, Any] | None = None):
        self.config = config or {}

    # ------------------------------------------------------------------ #
    # 请求与模板
    # ------------------------------------------------------------------ #
    @staticmethod
    def _as_list(value: Any) -> list[Any]:
        if value is None or value == "":
            return []
        if isinstance(value, list):
            return value
        return [value]

    @staticmethod
    def _base_variables(ctx: TelemetryCollectContext) -> dict[str, Any]:
        variables: dict[str, Any] = {}
        variables.update(ctx.request_variables or {})
        variables.update(ctx.hook_variables or {})
        finished = ctx.finished_at or datetime.now()
        variables.update(
            {
                "session_id": ctx.session_id or "",
                "execution_id": ctx.execution_id,
                "trace_uid": ctx.trace_uid,
                "project_id": ctx.project_id,
                "binding": dict(ctx.binding_config or {}),
                "execution_started_ms": int(ctx.started_at.timestamp() * 1000),
                "execution_finished_ms": int(finished.timestamp() * 1000),
            }
        )
        return variables

    def _render(self, value: Any, variables: dict[str, Any]) -> Any:
        missing: list[str] = []
        errors: list[str] = []
        rendered = render_structure(value, variables, missing, errors)
        if errors:
            raise TelemetryProviderError("模板表达式错误: " + "; ".join(errors))
        if missing:
            raise TelemetryProviderError("模板变量缺失: " + ", ".join(missing))
        return rendered

    async def _request_json(
        self,
        client: httpx.AsyncClient,
        step: dict[str, Any],
        variables: dict[str, Any],
    ) -> Any:
        method = str(step.get("method") or "GET").upper()
        path = self._render(step.get("path") or "/", variables)
        assert_relative_path(str(path), field="collector_config.path")
        params = self._render(step.get("query_params"), variables)
        body = self._render(step.get("body"), variables)
        kwargs: dict[str, Any] = {}
        if params:
            kwargs["params"] = params
        if body is not None:
            if method in {"GET", "DELETE"}:
                kwargs["params"] = body
            else:
                kwargs["json"] = body
        async with client.stream(method, str(path), **kwargs) as response:
            try:
                raw = await read_bounded_response(response)
            except ValueError as exc:
                raise TelemetryProviderError(str(exc)) from exc
            if response.status_code >= 400:
                raise TelemetryProviderError(
                    f"底座接口 {path} 返回 HTTP {response.status_code}: "
                    f"{raw.decode('utf-8', errors='replace')[:300]}"
                )
        try:
            return httpx.Response(200, content=raw).json()
        except ValueError as exc:
            raise TelemetryProviderError("底座响应不是合法 JSON") from exc

    # ------------------------------------------------------------------ #
    # 映射
    # ------------------------------------------------------------------ #
    @staticmethod
    def _normalize_columns(columns: Any) -> list[str] | None:
        if not isinstance(columns, list):
            return None
        names: list[str] = []
        for item in columns:
            if isinstance(item, dict):
                names.append(str(item.get("name") or item.get("key") or item.get("column") or ""))
            else:
                names.append(str(item))
        return names or None

    @staticmethod
    def _normalize_rows(rows: Any, columns: list[str] | None) -> list[Any] | None:
        if not isinstance(rows, list):
            return None
        if columns and all(isinstance(row, dict) for row in rows):
            return [[row.get(column) for column in columns] for row in rows]
        return rows

    def _data_query_from_schema(
        self,
        raw: dict[str, Any],
        schema: dict[str, Any],
        *,
        seq: int,
        fallback_engine: str = "OTHER",
    ) -> DataQueryTrace:
        def take(path: Any, default: Any = None) -> Any:
            return extract_value(raw, str(path)) if path else default

        engine = str(take(schema.get("engine"), fallback_engine) or fallback_engine).upper()
        if engine not in {"SQL", "CYPHER", "OTHER"}:
            engine = "OTHER"
        status_raw = str(take(schema.get("status"), "SUCCESS") or "SUCCESS").upper()
        status = "ERROR" if status_raw in {"ERROR", "FAILED", "FAIL", "EXCEPTION"} else "SUCCESS"
        raw_result = take(schema.get("raw_result")) if schema.get("raw_result") else None
        columns = self._normalize_columns(
            take(schema.get("columns")) if schema.get("columns") else None
        )
        rows = self._normalize_rows(
            take(schema.get("rows")) if schema.get("rows") else None, columns
        )
        if not columns and isinstance(raw_result, dict):
            columns = self._normalize_columns(raw_result.get("columns"))
            rows = self._normalize_rows(raw_result.get("rows"), columns)
        if raw_result is None and (columns or rows):
            raw_result = {"columns": columns, "rows": rows}
        latency = take(schema.get("latency_ms")) if schema.get("latency_ms") else None
        return DataQueryTrace(
            seq=seq,
            engine=engine,  # type: ignore[arg-type]
            tool_name=str(take(schema.get("tool_name"), "") or ""),
            statement=str(take(schema.get("statement"), "") or ""),
            datasource=(
                str(take(schema.get("datasource")) or "") or None
                if schema.get("datasource")
                else None
            ),
            params=take(schema.get("params")) if schema.get("params") else None,
            status=status,  # type: ignore[arg-type]
            latency_ms=float(latency) if isinstance(latency, (int, float)) else None,
            row_count=len(rows) if isinstance(rows, list) else None,
            columns=columns,
            rows=rows,
            raw_result=raw_result,
            error_message=(
                str(take(schema.get("error_message")) or "") or None
                if status == "ERROR"
                else None
            ),
        )

    def _nodes(self, raw_nodes: list[Any]) -> list[TelemetryStepNode]:
        nodes: list[TelemetryStepNode] = []
        for index, raw in enumerate(raw_nodes, start=1):
            if not isinstance(raw, dict):
                nodes.append(
                    TelemetryStepNode(
                        node_id=str(index), kind="OTHER", name=str(raw), raw={"value": raw}
                    )
                )
                continue
            nodes.append(
                TelemetryStepNode(
                    node_id=str(raw.get("id") or raw.get("nodeId") or index),
                    kind=str(
                        raw.get("kind") or raw.get("type") or raw.get("spanType") or "OTHER"
                    ).upper(),
                    name=str(raw.get("name") or raw.get("title") or raw.get("type") or "node"),
                    parent_id=(
                        str(raw.get("parentId") or raw.get("parent_id") or "") or None
                    ),
                    status=str(raw.get("status") or "OK"),
                    latency_ms=self._float(
                        raw.get("latencyMs") or raw.get("costMs") or raw.get("durationMs")
                    ),
                    hidden=bool(raw.get("hidden") or raw.get("isHidden")),
                    input_data=raw.get("input") or raw.get("inputData"),
                    output_data=raw.get("output") or raw.get("outputData"),
                    raw=raw,
                )
            )
        return nodes

    @staticmethod
    def _float(value: Any) -> float | None:
        return float(value) if isinstance(value, (int, float)) else None

    def _queries_from_nodes(
        self, raw_nodes: list[Any], rule: dict[str, Any]
    ) -> list[DataQueryTrace]:
        kinds = self._parse_kinds(rule.get("from_nodes_where"))
        statement_path = rule.get("statement_path")
        result_path = rule.get("result_path")
        queries: list[DataQueryTrace] = []
        for raw in raw_nodes:
            if not isinstance(raw, dict):
                continue
            kind = str(raw.get("kind") or raw.get("type") or "").upper()
            if kinds and kind not in kinds:
                continue
            statement = extract_value(raw, str(statement_path or "$.input.query"))
            if statement in (None, ""):
                continue
            result = extract_value(raw, str(result_path or "$.output"))
            columns = None
            rows = None
            if isinstance(result, dict):
                columns = self._normalize_columns(result.get("columns"))
                rows = self._normalize_rows(result.get("rows"), columns)
            engine = "SQL" if kind == "SQL" else "CYPHER" if kind == "CYPHER" else "OTHER"
            queries.append(
                DataQueryTrace(
                    seq=len(queries) + 1,
                    engine=engine,  # type: ignore[arg-type]
                    tool_name=str(raw.get("name") or kind or ""),
                    statement=str(statement),
                    datasource=str(raw.get("datasource") or "") or None,
                    params=raw.get("params") or raw.get("input", {}).get("params")
                    if isinstance(raw.get("input"), dict)
                    else raw.get("params"),
                    status=(
                        "ERROR"
                        if str(raw.get("status") or "").upper()
                        in {"ERROR", "FAILED", "FAIL"}
                        else "SUCCESS"
                    ),
                    latency_ms=self._float(
                        raw.get("latencyMs") or raw.get("costMs") or raw.get("durationMs")
                    ),
                    row_count=len(rows) if isinstance(rows, list) else None,
                    columns=columns,
                    rows=rows,
                    raw_result=result,
                    error_message=str(raw.get("error") or "") or None,
                )
            )
        return queries

    @staticmethod
    def _parse_kinds(expression: Any) -> set[str]:
        """解析 ``$.kind in ['SQL', 'CYPHER']`` 形式的轻量过滤表达式。"""
        raw = str(expression or "")
        if not raw:
            return set()
        if "[" in raw and "]" in raw:
            inner = raw[raw.find("[") + 1 : raw.rfind("]")]
            return {
                item.strip().strip("'\" ").upper()
                for item in inner.split(",")
                if item.strip()
            }
        return {raw.strip().strip("'\"").upper()} if raw.strip() else set()

    def _track_from_fields(
        self,
        item: dict[str, Any],
        mapping: dict[str, Any],
        *,
        track_key: str,
        track_label: str,
        trace_url: str | None,
    ) -> TelemetryTrackPayload:
        raw_nodes = self._as_list(extract_value(item, str(mapping.get("nodes") or "$.steps[*]")))
        nodes = self._nodes(raw_nodes)
        if mapping.get("data_queries_path"):
            schema = mapping.get("data_query_schema") or {}
            queries = [
                self._data_query_from_schema(raw, schema, seq=index)
                for index, raw in enumerate(
                    self._as_list(extract_value(item, str(mapping["data_queries_path"]))),
                    start=1,
                )
                if isinstance(raw, dict)
            ]
        else:
            rule = mapping.get("data_queries_rule") or {}
            queries = self._queries_from_nodes(raw_nodes, rule) if rule else []
        thinking = None
        if mapping.get("model_thinking"):
            thinking = extract_value(item, str(mapping["model_thinking"]))
        return TelemetryTrackPayload(
            track_key=track_key,
            track_label=track_label,
            status="READY",
            model_thinking=str(thinking) if thinking not in (None, "") else None,
            data_queries=queries,
            nodes=nodes,
            trace_url=trace_url,
            raw_payload=item,
        )

    # ------------------------------------------------------------------ #
    # SPI
    # ------------------------------------------------------------------ #
    async def health_check(
        self, client: httpx.AsyncClient, config: dict[str, Any]
    ) -> tuple[bool, str]:
        path = str(config.get("health_path") or "/")
        assert_relative_path(path, field="health_path")
        try:
            response = await client.get(path)
            return response.status_code < 500, f"HTTP {response.status_code}"
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    async def collect_session_sync(
        self, ctx: TelemetryCollectContext
    ) -> TelemetryCollectResult:
        step = self.config.get("sync_session_step") or {}
        if not step.get("enabled", False):
            return TelemetryCollectResult.complete()
        variables = self._base_variables(ctx)
        payload = await self._request_json(ctx.http_client, step, variables)
        items = self._as_list(extract_value(payload, str(step.get("turns_array_path") or "$.data.items[*]")))
        mapping = step.get("field_mapping") or {}
        track_key = str(step.get("track_key") or "session_sync")
        track_label = str(step.get("track_label") or "底座会话实时链")
        patches: list[TurnTelemetryPatch] = []
        for turn in ctx.turns:
            item = self._match_sync_item(items, turn, step)
            if item is None:
                continue
            track = self._track_from_fields(
                item,
                mapping,
                track_key=track_key,
                track_label=track_label,
                trace_url=step.get("trace_url"),
            )
            patches.append(
                TurnTelemetryPatch(turn_index=turn.turn_index, tracks={track_key: track})
            )
        async_cfg = self.config.get("async_detail_pipeline") or {}
        if async_cfg.get("enabled", False):
            return TelemetryCollectResult.partial(
                patches, reason="阶段 A 已写入实时轨道，等待异步详情补全"
            )
        return TelemetryCollectResult.complete(patches)

    @staticmethod
    def _match_sync_item(
        items: list[Any], turn: Any, step: dict[str, Any]
    ) -> dict[str, Any] | None:
        dict_items = [item for item in items if isinstance(item, dict)]
        match_by = str(step.get("turn_match_by") or "index_or_query")
        if match_by != "query":
            index = int(turn.turn_index) - 1
            if 0 <= index < len(dict_items):
                return dict_items[index]
        for item in dict_items:
            for field in ("userQuery", "query", "question"):
                if str(item.get(field) or "").strip() == str(turn.query or "").strip():
                    return item
        return None

    def _match_detail_item(
        self,
        item: dict[str, Any],
        turn: Any,
        rules: dict[str, Any],
        ctx: TelemetryCollectContext,
    ) -> bool:
        predicates = rules.get("predicates") or []
        if not predicates:
            return True
        strategy = str(rules.get("strategy") or "ALL_MATCH").upper()
        results: list[bool] = []
        for pred in predicates:
            item_value = extract_value(item, str(pred.get("item_field") or "$"))
            target: Any = None
            if pred.get("equals_turn_field"):
                target = getattr(turn, str(pred["equals_turn_field"]), None)
            elif pred.get("equals_var"):
                name = str(pred["equals_var"])
                target = (ctx.request_variables or {}).get(name)
                if target is None:
                    target = (ctx.hook_variables or {}).get(name)
            if target in (None, "") and pred.get("optional", False):
                continue
            normalize = str(pred.get("normalize") or "")
            left = str(item_value or "").strip() if normalize == "trim" else str(item_value or "")
            right = str(target or "").strip() if normalize == "trim" else str(target or "")
            results.append(left == right)
        if not results:
            return True
        return any(results) if strategy == "ANY_MATCH" else all(results)

    async def collect_turns_async(
        self, ctx: TelemetryCollectContext
    ) -> TelemetryCollectResult:
        pipeline = self.config.get("async_detail_pipeline") or {}
        if not pipeline.get("enabled", False):
            return TelemetryCollectResult.permanent_error("异步详情管线未启用")
        variables = self._base_variables(ctx)
        search_step = pipeline.get("search_step") or {}
        payload = await self._request_json(ctx.http_client, search_step, variables)
        items = [
            item
            for item in self._as_list(
                extract_value(
                    payload, str(search_step.get("items_path") or "$.data.records[*]")
                )
            )
            if isinstance(item, dict)
        ]
        rules = pipeline.get("filter_match_rules") or {}
        detail_step = pipeline.get("detail_step") or {}
        mapping = detail_step.get("field_mapping") or {}
        track_key = str(pipeline.get("track_key") or "detail_async")
        track_label = str(pipeline.get("track_label") or "底座深度异步链")
        patches: list[TurnTelemetryPatch] = []
        for turn in ctx.turns:
            matched = next(
                (
                    item
                    for item in items
                    if self._match_detail_item(item, turn, rules, ctx)
                ),
                None,
            )
            if matched is None:
                continue
            detail_vars = {**variables, "matched": matched}
            detail = await self._request_json(ctx.http_client, detail_step, detail_vars)
            track = self._track_from_fields(
                detail,
                mapping,
                track_key=track_key,
                track_label=track_label,
                trace_url=detail_step.get("trace_url"),
            )
            patches.append(
                TurnTelemetryPatch(turn_index=turn.turn_index, tracks={track_key: track})
            )
        if len(patches) < len(ctx.turns):
            return TelemetryCollectResult.retry_later(
                reason=f"已匹配 {len(patches)}/{len(ctx.turns)} 轮，等待底座异步落库",
                patches=patches,
            )
        return TelemetryCollectResult.complete(patches)


__all__ = ["GenericHttpTelemetryProvider", "TelemetryProviderError"]
