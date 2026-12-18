"""JSONPath 白盒响应提取器：字符串表达式 + 条件规则两种形态。

- 字符串值（如 ``"$.data.answer"``）：走 :func:`extract_value`，行为与历史版本一致；
- 条件规则对象（含 ``rules`` 键，见 ``extraction.py``）：按序求值规则，
  首个产出非空值的规则生效，即 if / elif / else 语义。

提取入参既支持原始 payload（兼容旧调用），也支持
:class:`~agent_eval.services.adapter.extraction.ExtractionContext`
（流式场景携带有序 SSE 帧与聚合文本）。
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from jsonpath_ng.exceptions import JsonPathParserError

from agent_eval.core.logging import get_logger
from agent_eval.services.adapter.extraction import (
    ExtractionContext,
    _is_streamable_aggregate_path,
    compile_jsonpath,
    document_weight,
    evaluate_spec,
    is_extraction_spec,
)

logger = get_logger(__name__)

#: 报文超过该字节数时，JSONPath 提取卸载到线程池执行，避免同步递归求值阻塞事件循环（R2 FINAL-23）
EXTRACT_OFFLOAD_THRESHOLD_BYTES = 32 * 1024
#: 超过该字节数的报文跳过 JSONPath 提取（尤其 ``$..`` 全局递归），直接回退聚合文本，防止秒级 CPU 卡死
EXTRACT_MAX_DOCUMENT_BYTES = 2 * 1024 * 1024

DEFAULT_EXTRACTORS: dict[str, str] = {
    "final_answer": "$.data.answer",
    "session_id": "$.data.session_id",
    "intent": "$.data.intent",
    "generated_sql": "$.data.generated_sql",
    "api_params": "$.data.api_params",
    "raw_db_data": "$.data.raw_db_data",
    "tool_calls": "$.data.tool_calls",
}

FALLBACK_ANSWER_PATHS: tuple[str, ...] = (
    "$.data.answer",
    "$.answer",
    "$.data.content",
    "$.content",
    "$.data.text",
    "$.text",
    "$.result",
    "$.data.result",
)


def extract_value(payload: Any, expression: str, occurrence: Any = "first") -> Any:
    """执行单条 JSONPath；无匹配或语法错误返回 None。

    ``occurrence`` 为 ``first``（默认，历史行为）时：单命中返回标量，
    多命中返回列表；``last`` 返回最后一个命中；整数下标返回指定命中。
    """
    if payload is None or not expression:
        return None
    try:
        matches = compile_jsonpath(expression, extended=True).find(payload)
    except (JsonPathParserError, Exception) as exc:
        logger.warning("JSONPath 解析失败 %s: %s", expression, exc)
        return None
    if not matches:
        return None
    values = [match.value for match in matches]
    if occurrence == "last":
        return values[-1]
    if occurrence not in (None, "first"):
        try:
            index = int(occurrence)
        except (TypeError, ValueError):
            index = None
        if index is not None:
            return values[index] if 0 <= index < len(values) else None
    return values[0] if len(values) == 1 else values


def _as_context(payload: Any) -> ExtractionContext:
    """兼容旧调用：非 ExtractionContext 入参包装为上下文。"""
    if isinstance(payload, ExtractionContext):
        return payload
    return ExtractionContext(payload=payload)


def _extract_field(
    context: ExtractionContext, expression: Any, *, field_name: str | None = None
) -> tuple[Any, dict[str, Any] | None]:
    """按单个 extractor 值（字符串或条件规则）求值。"""
    if is_extraction_spec(expression):
        return evaluate_spec(context, expression, field_name=field_name)
    doc = context.document()
    return extract_value(doc, str(expression)), None


def extract_all(payload: Any, mapping: dict[str, Any] | None) -> dict[str, Any]:
    """按映射抽取白盒字段，未命中的键为 None（兼容旧签名）。"""
    fields, _traces = extract_all_traced(payload, mapping)
    return fields


def extract_all_traced(
    payload: Any, mapping: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """按映射抽取白盒字段，并返回条件规则的命中轨迹（供 Trace 排查）。"""
    mapping = mapping or DEFAULT_EXTRACTORS
    context = _as_context(payload)
    fields: dict[str, Any] = {}
    traces: dict[str, Any] = {}
    for field, expression in mapping.items():
        value, trace = _extract_field(context, expression, field_name=field)
        fields[field] = value
        if trace is not None:
            traces[field] = trace
    return fields, traces


def _has_value(value: Any) -> bool:
    """判断提取结果是否包含实际模型返回值（排除 None、纯空白、空容器及全空列表）。"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return bool(value)
    if isinstance(value, list):
        return any(_has_value(item) for item in value)
    return True


def extract_final_answer(payload: Any, mapping: dict[str, Any] | None = None) -> str | None:
    """优先用配置的 final_answer 表达式/规则，再走兜底路径。

    - 字符串表达式：表达式 -> FALLBACK_ANSWER_PATHS -> 流式聚合文本；
    - 条件规则：规则链 -> （legacy_fallback 时 FALLBACK_ANSWER_PATHS）
      -> （fallback_content 时聚合文本，默认开）。
    """
    mapping = mapping or DEFAULT_EXTRACTORS
    context = _as_context(payload)
    spec = mapping.get("final_answer")
    if is_extraction_spec(spec):
        value, _trace = evaluate_spec(context, spec, field_name="final_answer")
        if _has_value(value):
            return _as_text(value)
        if spec.get("legacy_fallback"):
            for path in FALLBACK_ANSWER_PATHS:
                value = extract_value(context.document(), path)
                if _has_value(value):
                    return _as_text(value)
        if spec.get("fallback_content", True) and _has_value(context.content):
            return _as_text(context.content)
        return None
    doc = context.document()
    expr = spec
    if expr:
        value = extract_value(doc, str(expr))
        if _has_value(value):
            return _as_text(value)
    for path in FALLBACK_ANSWER_PATHS:
        value = extract_value(doc, path)
        if _has_value(value):
            return _as_text(value)
    # 流式聚合文本兜底（历史行为由调用方兜底，这里统一收口，语义一致）
    if _has_value(context.content):
        return _as_text(context.content)
    return None


async def extract_response(
    payload: Any, mapping: dict[str, Any] | None
) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    """异步调用路径的统一提取入口（R2 FINAL-23 / R3 M-07）。

    * 报文超过 ``EXTRACT_MAX_DOCUMENT_BYTES``：拒绝递归/通配符等高风险 JSONPath
      （``..``、``[*]`` 等），但对 ``$.data.answer``、``$.choices[0].message.content``
      这类确定性单字段路径仍正常提取；被策略拒绝的表达式在 trace 中显式标记
      ``EXTRACT_DOCUMENT_TOO_LARGE``，而不是静默返回 ``None`` 或拿整段原文凑数；
    * 报文超过 ``EXTRACT_OFFLOAD_THRESHOLD_BYTES``：提取卸载到线程池，不阻塞事件循环；
    * 其余同步执行。返回 ``(final_answer, extracted, extraction_trace)``。
    """
    context = _as_context(payload)
    weight = document_weight(context)
    if weight > EXTRACT_MAX_DOCUMENT_BYTES:
        return _extract_large_response(context, mapping, weight)
    if weight >= EXTRACT_OFFLOAD_THRESHOLD_BYTES:
        final_answer, (extracted, extraction_trace) = await asyncio.gather(
            asyncio.to_thread(extract_final_answer, context, mapping),
            asyncio.to_thread(extract_all_traced, context, mapping),
        )
        return final_answer, extracted, extraction_trace
    final_answer = extract_final_answer(context, mapping)
    extracted, extraction_trace = extract_all_traced(context, mapping)
    return final_answer, extracted, extraction_trace


#: 超大报文下被拒绝的高风险 JSONPath 标记（写入 extraction_trace，供 Trace 排查）
LARGE_EXTRACT_ERROR = "EXTRACT_DOCUMENT_TOO_LARGE"
#: 简单确定性路径：``$.field`` / ``$.field[0].sub`` / ``$['field']``，不含递归与通配符
_SIMPLE_PATH_TOKEN = re.compile(
    r"\.([A-Za-z_][A-Za-z0-9_-]*)|\[(\d+)\]|\[\s*['\"]([^'\"]+)['\"]\s*\]"
)


def _simple_path_tokens(expression: str) -> list[str | int] | None:
    """把简单路径拆成 token；含递归/通配符/过滤等复杂语法时返回 ``None``。"""
    if not expression.startswith("$"):
        return None
    tokens: list[str | int] = []
    pos = 1
    for match in _SIMPLE_PATH_TOKEN.finditer(expression, pos):
        if match.start() != pos:
            return None
        name, index, quoted = match.groups()
        if index is not None:
            tokens.append(int(index))
        elif name is not None:
            tokens.append(name)
        else:
            tokens.append(quoted)
        pos = match.end()
    if pos != len(expression):
        return None
    return tokens


def _walk_simple_path(payload: Any, expression: str) -> tuple[bool, Any]:
    """轻量走简单路径，返回 ``(是否受支持, 值)``；不受支持的复杂表达式返回 ``(False, None)``。"""
    tokens = _simple_path_tokens(expression)
    if tokens is None:
        return False, None
    current = payload
    for token in tokens:
        if isinstance(token, int):
            if not isinstance(current, list) or token >= len(current):
                return True, None
            current = current[token]
        else:
            if not isinstance(current, dict) or token not in current:
                return True, None
            current = current[token]
    return True, current


def _large_rejected(expression: Any) -> dict[str, Any]:
    return {
        "error": LARGE_EXTRACT_ERROR,
        "expression": str(expression)[:200],
        "reason": "超大报文（>EXTRACT_MAX_DOCUMENT_BYTES）拒绝递归/通配符等高风险 JSONPath",
    }


def _extract_large_spec(
    context: ExtractionContext,
    spec: Any,
    field_name: str | None,
) -> tuple[Any, dict[str, Any] | None, bool]:
    """超大报文下求值条件规则规格，返回 ``(值, 轨迹, 是否被策略拒绝)``。

    R2-A25：已由流式收集器无损聚合完成的 ``pre_aggregated`` 结果优先返回；
    仅当规则确实需要全量 JSONPath / 模板求值时拒绝（``rejected=True``）。
    """
    if not isinstance(spec, dict):
        return None, None, True
    rules = spec.get("rules")
    if isinstance(rules, list):
        for position, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            if isinstance(rule.get("template"), str):
                return None, None, True
            if isinstance(rule.get("aggregate"), dict):
                path = rule.get("path")
                if not isinstance(path, str) or not path.strip():
                    return None, None, True
                if not _is_streamable_aggregate_path(path):
                    return None, None, True
                try:
                    compile_jsonpath(path, extended=True)
                except Exception:
                    return None, None, True
                if field_name is not None:
                    hit = context.pre_aggregated.get((field_name, position))
                    if hit is not None and _has_value(hit[0]):
                        return hit[0], hit[1], False
                    if not context.streaming:
                        # R3-A11：非流式大报文没有流式收集器，aggregate 规则无法求值，
                        # 必须显式拒绝并写 EXTRACT_DOCUMENT_TOO_LARGE 错误 Trace。
                        return None, None, True
                elif not context.streaming:
                    return None, None, True
                # 流式收集器存在但该聚合规则最终为空：继续下一条规则（无需回退全量求值）
                continue
            # 普通 JSONPath 规则需要扫描全量文档，超大报文下拒绝
            return None, None, True
        # 规则全部为安全的流式聚合且均未产出值时，仍可能配置了整段模板兜底
        template = spec.get("template")
        if isinstance(template, str) and template.strip():
            return None, None, True
        if not context.streaming:
            return None, None, True
        return None, None, False
    template = spec.get("template")
    if isinstance(template, str) and template.strip():
        return None, None, True
    return None, None, True


def _extract_large_response(
    context: ExtractionContext, mapping: dict[str, Any] | None, weight: int
) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    """超大报文提取：仅放行确定性单字段路径与已完成的流式聚合结果。"""
    mapping = mapping or DEFAULT_EXTRACTORS
    logger.warning(
        "响应报文过大（约 %d 字节），仅执行确定性简单路径/已完成流式聚合提取，拒绝全量 JSONPath max=%d",
        weight,
        EXTRACT_MAX_DOCUMENT_BYTES,
    )
    payload = context.payload
    fields: dict[str, Any] = {}
    traces: dict[str, Any] = {}
    for field, expression in mapping.items():
        if is_extraction_spec(expression):
            value, trace, rejected = _extract_large_spec(context, expression, field)
            if rejected:
                fields[field] = None
                traces[field] = _large_rejected("<rules>")
            else:
                fields[field] = value
                if trace is not None:
                    traces[field] = trace
            continue
        supported, value = _walk_simple_path(payload, str(expression))
        if not supported:
            fields[field] = None
            traces[field] = _large_rejected(expression)
        else:
            fields[field] = value

    spec = mapping.get("final_answer")
    final_answer: str | None = None
    rejected_answer = False
    if is_extraction_spec(spec):
        value, trace, rejected = _extract_large_spec(context, spec, "final_answer")
        if rejected:
            traces.setdefault("final_answer", _large_rejected("<rules>"))
            rejected_answer = True
        else:
            if trace is not None:
                traces.setdefault("final_answer", trace)
            if _has_value(value):
                final_answer = _as_text(value)
            else:
                if isinstance(spec, dict) and bool(spec.get("legacy_fallback", False)):
                    for path in FALLBACK_ANSWER_PATHS:
                        supported, candidate = _walk_simple_path(payload, path)
                        if supported and _has_value(candidate):
                            final_answer = _as_text(candidate)
                            break
                if (
                    final_answer is None
                    and isinstance(spec, dict)
                    and spec.get("fallback_content", True)
                    and _has_value(context.content)
                ):
                    final_answer = _as_text(context.content)
    elif spec:
        supported, value = _walk_simple_path(payload, str(spec))
        if not supported:
            # 配置的表达式被拒绝时不得再走兜底路径“猜”一个答案，显式标记错误
            traces.setdefault("final_answer", _large_rejected(spec))
            rejected_answer = True
        elif _has_value(value):
            final_answer = _as_text(value)
    # SR-11：is_extraction_spec 分支已按 legacy_fallback / fallback_content 显式处理
    # 兜底；禁止再穿透到无条件 FALLBACK_ANSWER_PATHS / context.content 回退。
    if not is_extraction_spec(spec):
        if final_answer is None and not rejected_answer:
            for path in FALLBACK_ANSWER_PATHS:
                supported, value = _walk_simple_path(payload, path)
                if supported and _has_value(value):
                    final_answer = _as_text(value)
                    break
        if final_answer is None and not rejected_answer and _has_value(context.content):
            # 简单路径确无命中时仍可回退聚合文本；表达式被策略拒绝时不再用原文凑数
            final_answer = _as_text(context.content)
    return final_answer, fields, traces


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)
