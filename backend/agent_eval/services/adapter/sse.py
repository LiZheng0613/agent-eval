"""SSE（text/event-stream）解析器：精确计时首字延迟（TTFT）并聚合文本。"""

from __future__ import annotations

import codecs
import copy
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from agent_eval.core.logging import get_logger
from agent_eval.services.adapter.extraction import build_sse_collectors

logger = get_logger(__name__)
MAX_FRAMES = 300
# 超长流式响应时保留头部元数据帧（如首帧 session_id/intent/sql）+ 最新尾部帧
_HEAD_KEEP_FRAMES = 10


@dataclass
class SseResult:
    content: str = ""
    ttft_ms: float | None = None
    frames: list[Any] = field(default_factory=list)
    merged_metadata: dict[str, Any] = field(default_factory=dict)
    raw_lines: list[str] = field(default_factory=list)
    # P1-10：超限截断标记（单行超长 / 元数据超限），供诊断与告警
    line_truncated: bool = False
    metadata_truncated: bool = False
    # R2-A24 / A28：畸形或截断的 JSON-like SSE 帧计数；由 chat() 转可重试错误
    malformed_frames: int = 0
    total_frames: int = 0
    pre_aggregated: dict[tuple[str, int], tuple[Any, dict[str, Any] | None]] = field(
        default_factory=dict
    )


# P1-10：merged_metadata 深合并硬限制（防止异常上游打爆 Worker 内存或触发 RecursionError）
MAX_METADATA_DEPTH = 16
MAX_METADATA_KEYS = 500
MAX_METADATA_BYTES = 256 * 1024


@dataclass
class _MetadataBudget:
    keys: int = 0
    bytes: int = 0
    truncated: bool = False


def _deep_merge(
    base: dict[str, Any],
    other: dict[str, Any],
    budget: _MetadataBudget | None = None,
    depth: int = 0,
) -> None:
    """深拷贝合并元数据字典，避免原地修改历史 frames 中的嵌套 dict。

    带硬限制：最大嵌套深度、总键数与估算字节数；超限时截断并标记 ``budget.truncated``，
    由调用方记录 ``metadata_truncated`` 而非无限膨胀。
    """
    if budget is None:
        budget = _MetadataBudget()
    if depth > MAX_METADATA_DEPTH:
        budget.truncated = True
        return
    for key, value in other.items():
        if budget.keys >= MAX_METADATA_KEYS or budget.bytes >= MAX_METADATA_BYTES:
            budget.truncated = True
            return
        budget.keys += 1
        if isinstance(value, dict):
            if not isinstance(base.get(key), dict):
                base[key] = {}
            _deep_merge(base[key], value, budget, depth + 1)
            if budget.truncated:
                return
            continue
        size = _estimate_size(value)
        budget.bytes += size
        if budget.bytes > MAX_METADATA_BYTES:
            budget.truncated = True
            value = _shrink(value, budget.bytes - MAX_METADATA_BYTES)
        base[key] = copy.deepcopy(value)


def _estimate_size(value: Any, depth: int = 0) -> int:
    """粗略估算值的内存占用（字符数），深度 / 元素数量采样封顶以免估算本身变重。"""
    if depth > 8:
        return 8
    if isinstance(value, dict):
        return 8 + sum(_estimate_size(item, depth + 1) for item in list(value.values())[:64])
    if isinstance(value, list):
        return 8 + sum(_estimate_size(item, depth + 1) for item in value[:64])
    if isinstance(value, str):
        return len(value)
    return 8


def _shrink(value: Any, excess: int) -> Any:
    if isinstance(value, str):
        return value[: max(0, len(value) - excess)]
    if isinstance(value, list):
        keep = max(0, len(value) - max(1, excess // 8))
        return value[:keep]
    return value


def _extract_delta_text(payload: Any) -> str | None:
    """从单个数据帧中提取增量文本。"""
    if isinstance(payload, str):
        return payload or None
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            for holder in ("delta", "message"):
                node = first.get(holder)
                if isinstance(node, dict):
                    content = node.get("content")
                    if isinstance(content, str) and content:
                        return content
            if isinstance(first.get("text"), str) and first["text"]:
                return first["text"]
    # 部分 Agent 系统直接把增量放在 data.content / data.text
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("delta", "content", "text"):
            value = data.get(key)
            if isinstance(value, str) and value and not payload.get("type"):
                return value
    return None


def _merge_frame(
    result: SseResult,
    payload: Any,
    *,
    head_frames: list[Any] | None = None,
    tail_frames: deque[Any] | None = None,
    budget: _MetadataBudget | None = None,
) -> None:
    if not isinstance(payload, dict):
        return
    if head_frames is not None and tail_frames is not None:
        if len(head_frames) < _HEAD_KEEP_FRAMES:
            head_frames.append(payload)
        else:
            tail_frames.append(payload)
    else:
        result.frames.append(payload)
        if len(result.frames) > MAX_FRAMES:
            result.frames = result.frames[:_HEAD_KEEP_FRAMES] + result.frames[
                -(MAX_FRAMES - _HEAD_KEEP_FRAMES) :
            ]
    _deep_merge(result.merged_metadata, payload, budget)


_MAX_CONTENT_CHARS = 2_000_000
_MAX_EVENT_BUFFER_CHARS = 4_000_000
# P1-10：单行最大字节数（防止无换行的百 MB 响应在 aiter_lines 中直接 OOM）
MAX_SSE_LINE_BYTES = 256 * 1024


async def consume_sse(
    response: Any,
    started_at: float,
    *,
    extractors: dict[str, Any] | None = None,
) -> SseResult:
    """消费 httpx 流式响应（分块读取 + 缓冲切行，单行字节封顶）。

    started_at 为发起请求的 time.perf_counter()，用于计算 TTFT。
    传入 ``extractors`` 时同步对流式 ``aggregate`` 规则做逐帧无损增量计算。
    """
    result = SseResult()
    data_buffer: list[str] = []
    data_buffer_chars = 0
    content_chars = 0
    total_frames = 0
    event_name: str | None = None
    content_parts: list[str] = []
    head_frames: list[Any] = []
    tail_frames: deque[Any] = deque(maxlen=MAX_FRAMES - _HEAD_KEEP_FRAMES)
    raw_lines_buf: deque[str] = deque(maxlen=MAX_FRAMES)
    budget = _MetadataBudget()
    collectors = build_sse_collectors(extractors)
    # D-01：按 SSE event 类型独立追踪结构化 JSON 模式，避免 JSON metadata/status
    # 帧污染后续 message 纯文本帧；同一 event 内仍保留严格 malformed 检测。
    saw_json_events: set[str] = set()

    def append_content(text: str) -> None:
        nonlocal content_chars
        if content_chars >= _MAX_CONTENT_CHARS:
            return
        remaining = _MAX_CONTENT_CHARS - content_chars
        piece = text[:remaining] if len(text) > remaining else text
        content_chars += len(piece)
        _append_content(result, content_parts, piece, started_at)

    def dispatch() -> None:
        nonlocal data_buffer, data_buffer_chars, event_name, total_frames
        if not data_buffer:
            event_name = None
            return
        buffered_lines = data_buffer
        raw_joined = "\n".join(buffered_lines)
        data_buffer = []
        data_buffer_chars = 0
        current_event = event_name
        event_name = None
        event_key = (current_event or "message").strip().lower() or "message"
        trimmed = raw_joined.strip()
        if not trimmed or trimmed == "[DONE]":
            return
        payloads: list[Any] = []
        parsed_structured_json = False
        raw_recorded = False
        try:
            decoded = json.loads(trimmed)
            if isinstance(decoded, list) and decoded and all(
                isinstance(item, dict) for item in decoded
            ):
                # D-05：结构化 JSON 数组帧按元素展开，统一走 dict 帧管道，禁止 str(list) repr。
                payloads = list(decoded)
                parsed_structured_json = True
            else:
                payloads = [decoded]
            # 只有真正的结构化 JSON 帧（dict 或非空 dict 列表）才将当前 event 切入 JSON 严格模式；
            # 纯文本流中偶然出现的标量（"100"/true/null）或 Markdown 引用（"[1]"/"[]"）
            # 不得把后续纯文本帧误判为 malformed JSON。
            if isinstance(decoded, dict):
                parsed_structured_json = True
        except (json.JSONDecodeError, ValueError, RecursionError, MemoryError) as exc:
            # SR-10：仅当当前 event 已解析过结构化 JSON、帧确实呈 JSON 语法特征、或
            # 出现超大整数 / 深嵌套异常时计 malformed；纯文本 Markdown 帧回退普通文本。
            json_syntax_error = isinstance(exc, (RecursionError, MemoryError)) or (
                isinstance(exc, ValueError)
                and not isinstance(exc, json.JSONDecodeError)
            )
            if (
                event_key in saw_json_events
                or _looks_like_json_frame(trimmed)
                or json_syntax_error
            ):
                # R2-A24 / R3-A10：同一事件多条 data 行容错——逐行解析合法 JSON；
                # 任一行是畸形的 JSON-like 帧则整事件标记 malformed，不污染答案。
                if len(buffered_lines) > 1:
                    malformed_any = False
                    for item in buffered_lines:
                        piece = item.strip()
                        if not piece or piece == "[DONE]":
                            continue
                        try:
                            piece_payload = json.loads(piece)
                            if isinstance(piece_payload, list) and piece_payload and all(
                                isinstance(elem, dict) for elem in piece_payload
                            ):
                                payloads.extend(piece_payload)
                                parsed_structured_json = True
                            else:
                                payloads.append(piece_payload)
                                if isinstance(piece_payload, dict):
                                    parsed_structured_json = True
                        except (json.JSONDecodeError, ValueError, RecursionError, MemoryError):
                            malformed_any = True
                    if malformed_any or not payloads:
                        result.malformed_frames += 1
                        raw_lines_buf.append(trimmed)
                        raw_recorded = True
                        if not payloads:
                            return
                else:
                    result.malformed_frames += 1
                    raw_lines_buf.append(trimmed)
                    raw_recorded = True
                    return
            else:
                # 纯文本流保留前导/内部空格，避免 token 拼接丢失词间空白
                payloads = [raw_joined]
        if parsed_structured_json:
            saw_json_events.add(event_key)
        if not raw_recorded:
            raw_lines_buf.append(trimmed)
        for payload in payloads:
            if not isinstance(payload, dict):
                if payload is None or payload == []:
                    text = ""
                elif isinstance(payload, str):
                    text = payload
                else:
                    text = str(payload)
                if text and current_event not in {"metadata", "meta"}:
                    append_content(text)
                continue
            total_frames += 1
            _merge_frame(
                result, payload, head_frames=head_frames, tail_frames=tail_frames, budget=budget
            )
            delta = _extract_delta_text(payload)
            if delta and current_event not in {"metadata", "meta"}:
                append_content(delta)
            if collectors and current_event not in {"metadata", "meta"}:
                for collector in collectors:
                    emitted = collector.feed_frame(payload)
                    if (
                        emitted
                        and collector.field_name == "final_answer"
                        and result.ttft_ms is None
                    ):
                        result.ttft_ms = round((time.perf_counter() - started_at) * 1000, 2)

    def handle_line(line: str) -> None:
        nonlocal event_name, data_buffer, data_buffer_chars
        if line == "":
            dispatch()
            return
        if line.startswith(":"):
            # 心跳/注释行
            return
        if line.startswith("data:"):
            # WHATWG SSE 规范：仅剥离冒号后的至多一个空格，保留正文前导空白
            value = line[6:] if line.startswith("data: ") else line[5:]
            if data_buffer_chars < _MAX_EVENT_BUFFER_CHARS:
                data_buffer.append(value)
                data_buffer_chars += len(value)
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith(("id:", "retry:")):
            return
        else:
            # 容错：部分服务端直接返回裸 NDJSON 行（无空行分隔）
            stripped_line = line.strip()
            if data_buffer and stripped_line.startswith("{"):
                dispatch()
            if data_buffer_chars < _MAX_EVENT_BUFFER_CHARS:
                data_buffer.append(stripped_line)
                data_buffer_chars += len(stripped_line)
            if stripped_line.startswith("{") and stripped_line.endswith("}"):
                dispatch()

    encoding = getattr(response, "encoding", None) or "utf-8"
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    line_buffer = bytearray()
    line_dropped = False  # 当前行已超过上限：剩余字节直接丢弃直到换行

    def flush_line(*, final: bool = False) -> None:
        nonlocal line_dropped
        raw = bytes(line_buffer)
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        was_dropped = line_dropped
        line = decoder.decode(raw, final=final)
        line_buffer.clear()
        if was_dropped:
            result.line_truncated = True
            line_dropped = False
            # R3 n-01：截断行可能停在半个 UTF-8 序列上，复位解码器避免残留字节污染下一行
            decoder.reset()
            # R2-A28 / R2-D09 决策 B：JSON-like 帧丢弃并标记 malformed；纯文本保留截断前缀兼容
            payload_text = _truncated_line_payload(line)
            if payload_text is None:
                return
            if (
                _looks_like_json_frame(payload_text)
                or ((event_name or "message").strip().lower() or "message")
                in saw_json_events
            ):
                result.malformed_frames += 1
                return
        handle_line(line)

    def append_segment(segment: bytes) -> None:
        nonlocal line_dropped
        if not segment or line_dropped:
            return
        room = MAX_SSE_LINE_BYTES - len(line_buffer)
        if room > 0:
            line_buffer.extend(segment[:room])
        if len(segment) > room:
            line_dropped = True

    encoder_skip_lf = False
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        data = bytes(chunk)
        if encoder_skip_lf:
            if data.startswith(b"\n"):
                data = data[1:]
            encoder_skip_lf = False
            if not data:
                continue
        pos = 0
        size = len(data)
        while pos < size:
            cr = data.find(b"\r", pos)
            lf = data.find(b"\n", pos)
            if cr == -1 and lf == -1:
                append_segment(data[pos:])
                break
            if cr != -1 and (lf == -1 or cr <= lf):
                idx = cr
                is_cr = True
            else:
                idx = lf
                is_cr = False
            append_segment(data[pos:idx])
            flush_line()
            if is_cr:
                if idx + 1 < size:
                    pos = idx + 2 if data[idx + 1] == 0x0A else idx + 1
                else:
                    # CR 位于 chunk 末尾：可能下个 chunk 以 LF 组成 CRLF
                    encoder_skip_lf = True
                    pos = idx + 1
            else:
                pos = idx + 1
    if line_buffer or line_dropped:
        flush_line(final=True)
    dispatch()
    result.frames = [*head_frames, *tail_frames]
    result.raw_lines = list(raw_lines_buf)
    result.content = "".join(content_parts).strip()
    result.metadata_truncated = budget.truncated
    result.total_frames = total_frames
    for collector in collectors:
        val, trace = collector.build_result()
        if val not in (None, ""):
            result.pre_aggregated[(collector.field_name, collector.rule_index)] = (
                val,
                trace,
            )
    return result


_JSON_OBJECT_FRAME_RE = re.compile(r'^\s*\{\s*"')
_JSON_ARRAY_FRAME_RE = re.compile(r'^\s*\[\s*[\{"\[]')


def _looks_like_json_frame(text: str) -> bool:
    """SR-10：仅把明确呈 JSON 结构开头的文本视为 JSON 帧（纯文本 Markdown 不算）。"""
    stripped = (text or "").strip()
    if not stripped:
        return False
    return bool(
        _JSON_OBJECT_FRAME_RE.match(stripped)
        or _JSON_ARRAY_FRAME_RE.match(stripped)
    )


def _is_json_like_text(text: str) -> bool:
    stripped = (text or "").strip()
    return stripped.startswith(("{", "["))


def _truncated_line_payload(line: str) -> str | None:
    """超长行截断后的正文片段；控制字段返回 None 表示不适合按纯文本兼容保留。"""
    if line.startswith("data:"):
        return line[6:] if line.startswith("data: ") else line[5:]
    if line.startswith(("event:", "id:", "retry:", ":")):
        return None
    return line.strip()


def _append_content(result: SseResult, parts: list[str], text: str, started_at: float) -> None:
    if result.ttft_ms is None and text.strip():
        result.ttft_ms = round((time.perf_counter() - started_at) * 1000, 2)
    parts.append(text)
