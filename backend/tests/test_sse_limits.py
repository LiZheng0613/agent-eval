"""P1-10：SSE 单行超长与 merged_metadata 深合并硬限制。"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from agent_eval.services.adapter.sse import (
    MAX_METADATA_DEPTH,
    MAX_METADATA_KEYS,
    MAX_SSE_LINE_BYTES,
    consume_sse,
)

pytestmark = pytest.mark.asyncio


class _FakeResponse:
    encoding = "utf-8"

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.consumed = 0

    async def aiter_bytes(self):  # type: ignore[override]
        for chunk in self._chunks:
            self.consumed += len(chunk)
            yield chunk


async def test_oversized_single_line_is_truncated_without_oom() -> None:
    """R2-D09 决策 B：非 JSON-like 纯文本超长单行保留前 256KB 前缀，标记 line_truncated。"""
    chunk = b"data: " + b"x" * (64 * 1024)
    chunks = [chunk] * 48  # 约 3MB 无换行单行
    chunks.append(b"\n\n")
    response = _FakeResponse(chunks)
    started = time.perf_counter()
    result = await consume_sse(response, started)
    assert time.perf_counter() - started < 5
    assert result.line_truncated is True
    assert result.raw_lines and len(result.raw_lines[0]) <= MAX_SSE_LINE_BYTES
    assert len(result.content) <= MAX_SSE_LINE_BYTES
    # 超长行之后仍能正常收尾
    assert result.content.endswith("x")


async def test_oversized_json_like_frame_is_dropped_and_marked_malformed() -> None:
    """R2-A28 / R2-D09 决策 B：超长 JSON-like data 帧丢弃并标记 malformed，不污染后续帧。"""
    oversized = b'data: {"choices":[{"delta":{"content":"' + b"x" * (MAX_SSE_LINE_BYTES + 2048)
    following = (
        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
    )
    result = await consume_sse(
        _FakeResponse([oversized + b"\n", following]), time.perf_counter()
    )
    assert result.line_truncated is True
    assert result.malformed_frames >= 1
    assert result.content == "ok"
    assert '{"choices"' not in result.content


async def test_many_unique_keys_are_bounded() -> None:
    """万级唯一 key：merged_metadata 总键数封顶并标记 metadata_truncated。"""
    frames = [
        b"data: "
        + json.dumps({f"k{i}_{j}": "v" * 32 for j in range(50)}).encode()
        + b"\n\n"
        for i in range(200)
    ]
    result = await consume_sse(_FakeResponse(frames), time.perf_counter())
    assert result.metadata_truncated is True
    assert len(result.merged_metadata) <= MAX_METADATA_KEYS
    assert len(result.frames) == 200


async def test_deeply_nested_metadata_does_not_recurse_forever() -> None:
    """50 层深嵌套：合并深度封顶，不触发 RecursionError。"""
    nested: dict[str, Any] = {"leaf": "x"}
    for _ in range(50):
        nested = {"child": nested}
    frames = [b"data: " + json.dumps(nested).encode() + b"\n\n"] * 20
    result = await consume_sse(_FakeResponse(frames), time.perf_counter())
    assert result.metadata_truncated is True

    depth = 0
    node: Any = result.merged_metadata
    while isinstance(node, dict) and "child" in node:
        depth += 1
        node = node["child"]
    assert depth <= MAX_METADATA_DEPTH + 1


async def test_normal_sse_stream_still_parses_across_chunk_boundaries() -> None:
    """常规 SSE（CRLF、多字节字符跨 chunk、注释心跳）解析不受影响。"""
    payload = json.dumps(
        {"choices": [{"delta": {"content": "账单金额 100 元"}}], "meta": {"session_id": "s1"}},
        ensure_ascii=False,
    ).encode("utf-8")
    line = b"data: " + payload + b"\r\n"
    # 在多字节字符中间切开 chunk
    cut = line.index("账".encode()) + 1
    chunks = [b": ping\n\n", line[:cut], line[cut:], b"\r\n", b"data: [DONE]\n\n"]
    result = await consume_sse(_FakeResponse(chunks), time.perf_counter())
    assert result.line_truncated is False
    assert result.metadata_truncated is False
    assert result.content == "账单金额 100 元"
    assert result.merged_metadata["meta"] == {"session_id": "s1"}
    assert result.ttft_ms is not None


async def test_truncated_line_resets_decoder_before_next_line() -> None:
    """n-01：超长行在半个中文字符处截断后，下一行的首字符不得被残留字节污染。"""
    prefix = b"data: "
    # 保留的前 MAX 字节以「账」的首字节结尾，多出的 1 字节触发整行丢弃
    oversized = (
        prefix
        + b"x" * (MAX_SSE_LINE_BYTES - len(prefix) - 1)
        + "账".encode()[:1]
        + b"x"
    )
    following = (
        b"data: "
        + json.dumps(
            {"choices": [{"delta": {"content": "下一行正常"}}]}, ensure_ascii=False
        ).encode("utf-8")
        + b"\n\n"
    )
    result = await consume_sse(_FakeResponse([oversized + b"\n", following]), time.perf_counter())
    assert result.line_truncated is True
    assert "下一行正常" in result.content


async def test_string_leaf_is_truncated_when_byte_budget_exceeded() -> None:
    frames = [
        b"data: " + json.dumps({"blob": "y" * 200_000, "i": i}).encode() + b"\n\n"
        for i in range(5)
    ]
    result = await consume_sse(_FakeResponse(frames), time.perf_counter())
    assert result.metadata_truncated is True
    assert len(result.merged_metadata["blob"]) < 200_000
