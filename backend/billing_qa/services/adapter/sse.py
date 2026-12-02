"""SSE（text/event-stream）解析器：精确计时首字延迟（TTFT）并聚合文本。"""

from __future__ import annotations

import copy
import json
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from billing_qa.core.logging import get_logger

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


def _deep_merge(base: dict[str, Any], other: dict[str, Any]) -> None:
    """深拷贝合并元数据字典，避免原地修改历史 frames 中的嵌套 dict。"""
    for key, value in other.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)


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
    # 部分问账系统直接把增量放在 data.content / data.text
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
    _deep_merge(result.merged_metadata, payload)


_MAX_CONTENT_CHARS = 2_000_000
_MAX_EVENT_BUFFER_CHARS = 4_000_000


async def consume_sse(response: Any, started_at: float) -> SseResult:
    """消费 httpx 流式响应。

    started_at 为发起请求的 time.perf_counter()，用于计算 TTFT。
    """
    result = SseResult()
    data_buffer: list[str] = []
    data_buffer_chars = 0
    content_chars = 0
    event_name: str | None = None
    content_parts: list[str] = []
    head_frames: list[Any] = []
    tail_frames: deque[Any] = deque(maxlen=MAX_FRAMES - _HEAD_KEEP_FRAMES)
    raw_lines_buf: deque[str] = deque(maxlen=MAX_FRAMES)

    def append_content(text: str) -> None:
        nonlocal content_chars
        if content_chars >= _MAX_CONTENT_CHARS:
            return
        remaining = _MAX_CONTENT_CHARS - content_chars
        piece = text[:remaining] if len(text) > remaining else text
        content_chars += len(piece)
        _append_content(result, content_parts, piece, started_at)

    def dispatch() -> None:
        nonlocal data_buffer, data_buffer_chars, event_name
        if not data_buffer:
            event_name = None
            return
        raw_joined = "\n".join(data_buffer)
        data_buffer = []
        data_buffer_chars = 0
        current_event = event_name
        event_name = None
        trimmed = raw_joined.strip()
        if not trimmed or trimmed == "[DONE]":
            return
        payload: Any
        try:
            payload = json.loads(trimmed)
        except json.JSONDecodeError:
            # 纯文本流保留前导/内部空格，避免 token 拼接丢失词间空白
            payload = raw_joined
        if not isinstance(payload, dict):
            text = payload if isinstance(payload, str) else str(payload)
            if text and current_event not in {"metadata", "meta"}:
                append_content(text)
            raw_lines_buf.append(trimmed)
            return
        raw_lines_buf.append(trimmed)
        _merge_frame(result, payload, head_frames=head_frames, tail_frames=tail_frames)
        delta = _extract_delta_text(payload)
        if delta and current_event not in {"metadata", "meta"}:
            append_content(delta)

    async for line in response.aiter_lines():
        if line == "":
            dispatch()
            continue
        if line.startswith(":"):
            # 心跳/注释行
            continue
        if line.startswith("data:"):
            # WHATWG SSE 规范：仅剥离冒号后的至多一个空格，保留正文前导空白
            value = line[6:] if line.startswith("data: ") else line[5:]
            if data_buffer_chars < _MAX_EVENT_BUFFER_CHARS:
                data_buffer.append(value)
                data_buffer_chars += len(value)
        elif line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith(("id:", "retry:")):
            continue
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
    dispatch()
    result.frames = [*head_frames, *tail_frames]
    result.raw_lines = list(raw_lines_buf)
    result.content = "".join(content_parts).strip()
    return result


def _append_content(result: SseResult, parts: list[str], text: str, started_at: float) -> None:
    if result.ttft_ms is None and text.strip():
        result.ttft_ms = round((time.perf_counter() - started_at) * 1000, 2)
    parts.append(text)
