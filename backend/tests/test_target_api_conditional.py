"""TargetApiAdapter 条件解析链路测试：SSE 流 + 规则对象提取。

直接构造 EnvContext（不依赖数据库），用本地 asyncio 原始 TCP 服务模拟
SSE 被测接口，验证 chat() 全链路的条件解析与命中轨迹落库结构。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter

SSE_BODY_FRAMES = [
    {"type": "text", "context": "上下文1"},
    {"type": "chart", "message": "图表结论A"},
    {"type": "text", "context": "上下文2"},
    {"type": "chart", "payload": {"message": "图表结论B(子层)"}},
    {"type": "text", "context": "上下文3"},
]

EXTRACTORS = {
    "final_answer": {
        "rules": [
            {
                "id": "IF-最后一次chart",
                "path": "$..[?(@.type=='chart')]",
                "occurrence": "last",
                "take": ["$.message", "$..message"],
                "take_parent": ["$.message"],
            },
            {"id": "ELSE-最后一次context", "path": "$..context", "occurrence": "last"},
        ],
        "fallback_content": True,
    },
    "session_id": "$.data.sessionid",
}


async def _start_sse_target() -> tuple[asyncio.AbstractServer, int]:
    """最小 SSE 服务：按帧返回 chart/context 结构，最后发 [DONE]。"""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            # 按 Content-Length 精确读完请求体（客户端等待响应，不能等 EOF）
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            content_length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                key, _, value = line.partition(":")
                if key.strip().lower() == "content-length":
                    content_length = int(value.strip())
            body = rest
            while len(body) < content_length:
                body += await reader.read(content_length - len(body))
            body_lines = ["event: metadata", 'data: {"data": {"sessionid": "sess-1"}}', ""]
            for frame in SSE_BODY_FRAMES:
                body_lines.append(f"data: {json.dumps(frame, ensure_ascii=False)}")
                body_lines.append("")
            body_lines.append("data: [DONE]")
            body_lines.append("")
            payload = ("\n\n".join(body_lines) + "\n\n").encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


def _env(port: int, extractors: dict, is_stream: bool = True) -> EnvContext:
    return EnvContext(
        id=None,
        base_url=f"http://127.0.0.1:{port}",
        health_path="/health",
        api_method="POST",
        api_path="/chat",
        headers_template=None,
        body_template={"query": "{{query}}"},
        is_stream=is_stream,
        extractors=extractors,
        pre_hook=None,
        timeout_seconds=10.0,
        verify_ssl=False,
    )


@pytest.mark.asyncio
async def test_sse_conditional_extraction_picks_last_chart() -> None:
    """流式场景：条件规则命中最后一次 chart 的子层 message，并写入命中轨迹。"""
    server, port = await _start_sse_target()
    adapter = TargetApiAdapter(_env(port, EXTRACTORS))
    try:
        response = await adapter.chat("查一下本月账单")
        assert response.final_answer == "图表结论B(子层)"
        assert response.session_id == "sess-1"
        trace = response.response_payload["extraction"]["final_answer"]
        assert trace["rule"] == "IF-最后一次chart"
        assert trace["take"] == "$..message"
        assert trace["source"] == "frame"
        # 帧序：0=metadata, 1=text, 2=chart, 3=text, 4=chart(payload, 最后一次)
        assert trace["frame_index"] == 4
        # SSE 落库结构保持既有字段不变
        assert response.response_payload["mode"] == "sse"
        assert response.response_payload["frame_count"] == len(SSE_BODY_FRAMES) + 1
        assert response.ttft_ms is not None
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()


@pytest.mark.asyncio
async def test_sse_string_extractors_behavior_unchanged() -> None:
    """字符串 extractor 的流式行为与历史一致：merged 元数据提取 + 聚合文本兜底。"""
    server, port = await _start_sse_target()
    extractors = {"final_answer": "$.data.answer", "session_id": "$.data.sessionid"}
    adapter = TargetApiAdapter(_env(port, extractors))
    try:
        response = await adapter.chat("查一下本月账单")
        # 帧内无 answer 字段 -> 聚合文本兜底（SSE 帧无文本增量，content 为空 -> 空答案）
        assert response.session_id == "sess-1"
        assert response.response_payload["extraction"] is None  # 字符串形态不产生轨迹
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()


@pytest.mark.asyncio
async def test_json_mode_spec_matches_nested_chart() -> None:
    """非流式：规则对象在 JSON body 上求值，嵌套 chart 可命中。"""
    payload = json.dumps(
        {"data": {"contents": [{"type": "chart"}, {"type": "chart", "message": "第二个图表"}]}},
        ensure_ascii=False,
    ).encode("utf-8")

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            content_length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                key, _, value = line.partition(":")
                if key.strip().lower() == "content-length":
                    content_length = int(value.strip())
            body = rest
            while len(body) < content_length:
                body += await reader.read(content_length - len(body))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    extractors = {
        "final_answer": {
            "rules": [
                {
                    "path": "$.data.contents[?(@.type=='chart')]",
                    "occurrence": "last",
                    "take": ["$.message"],
                }
            ]
        }
    }
    adapter = TargetApiAdapter(_env(port, extractors, is_stream=False))
    try:
        response = await adapter.chat("查一下本月账单")
        assert response.final_answer == "第二个图表"
        trace = response.response_payload["extraction"]["final_answer"]
        assert trace["rule_index"] == 0
        assert response.response_payload["mode"] == "json"
        assert response.response_payload["body"]["data"]["contents"]
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()


@pytest.mark.asyncio
async def test_sse_nested_json_over_300_frames_lossless_and_ttft() -> None:
    """流式 >300 帧（500 帧）嵌套 JSON 拼接无损，且 thinking 帧不提前触发 TTFT。"""
    chunk_count = 500

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            content_length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                key, _, value = line.partition(":")
                if key.strip().lower() == "content-length":
                    content_length = int(value.strip())
            body = rest
            while len(body) < content_length:
                body += await reader.read(content_length - len(body))

            lines = [
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
            ]
            writer.write(lines[0])
            # 首帧发 thinking，停顿 60ms 后发 answer，验证 TTFT 跳过非回答帧
            thinking = json.dumps(
                {"data": json.dumps({"event": "thinking", "content": "思考中"}, ensure_ascii=False)},
                ensure_ascii=False,
            )
            writer.write(f"data: {thinking}\n\n".encode())
            await writer.drain()
            await asyncio.sleep(0.06)
            for i in range(chunk_count):
                frame = json.dumps(
                    {"data": json.dumps({"event": "answer", "content": f"<{i}>"}, ensure_ascii=False)},
                    ensure_ascii=False,
                )
                writer.write(f"data: {frame}\n\n".encode())
            writer.write(b"data: [DONE]\n\n")
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    extractors = {
        "final_answer": {
            "parse_json": ["$._frames[*].data", "$.data"],
            "rules": [
                {
                    "id": "nested-answer",
                    "path": "$._frames[*].data",
                    "aggregate": {
                        "modes": [
                            {
                                "when": {"path": "$.event", "in": ["answer", "json"]},
                                "op": "append",
                                "value": ["$.content"],
                            }
                        ],
                        "separator": "",
                    },
                }
            ],
            "fallback_content": False,
        }
    }
    adapter = TargetApiAdapter(_env(port, extractors, is_stream=True))
    try:
        response = await adapter.chat("测试长流")
        expected = "".join(f"<{i}>" for i in range(chunk_count))
        assert response.final_answer == expected
        assert response.ttft_ms is not None and response.ttft_ms >= 50
        trace = response.response_payload["extraction"]["final_answer"]
        assert trace["source"] == "stream"
        assert trace["streamed_frames"] == chunk_count + 1
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()


@pytest.mark.asyncio
async def test_body_template_conditional_and_part_aggregate_end_to_end() -> None:
    """请求体模板条件传参（含整段 Jinja2）+ SSE part_id 快照/增量 + user 回显过滤全链路。"""
    captured_requests: list[dict] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            content_length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                key, _, value = line.partition(":")
                if key.strip().lower() == "content-length":
                    content_length = int(value.strip())
            body = rest
            while len(body) < content_length:
                body += await reader.read(content_length - len(body))
            captured_requests.append(json.loads(body.decode("utf-8")))

            frames = [
                {"payload": {"type": "message.updated", "info": {"id": "m0", "role": "user"}}},
                {"payload": {"type": "message.part.update", "part": {"part_id": "p0", "message_id": "m0", "text": "提问回显"}}},
                {"payload": {"type": "message.part.update", "role": "assistant", "part": {"part_id": "p1", "text": "第一"}}},
                {"payload": {"type": "message.part.update", "role": "assistant", "part": {"part_id": "p1", "text": "第一步"}}},
                {"payload": {"type": "message.part.delta", "part_id": "p1", "delta": "完成"}},
            ]
            chunks = []
            for f in frames:
                chunks.append(f"data: {json.dumps(f, ensure_ascii=False)}")
            chunks.append("data: [DONE]")
            payload = ("\n\n".join(chunks) + "\n\n").encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    env = _env(
        port,
        extractors={
            "final_answer": {
                "rules": [
                    {
                        "id": "part-agg",
                        "path": "$._frames[*]",
                        "aggregate": {
                            "group_by": ["$.payload.part.part_id", "$.payload.part_id"],
                            "exclude": [{"path": "$.payload.role", "equals": "user"}],
                            "correlation": {
                                "id": ["$.payload.info.id", "$.payload.part.message_id"],
                                "role": ["$.payload.info.role"],
                                "exclude_roles": ["user"],
                            },
                            "modes": [
                                {
                                    "when": {"path": "$.payload.type", "equals": "message.part.update"},
                                    "op": "snapshot",
                                    "value": ["$.payload.part.text"],
                                },
                                {
                                    "when": {"path": "$.payload.type", "equals": "message.part.delta"},
                                    "op": "append",
                                    "value": ["$.payload.delta"],
                                },
                            ],
                        },
                    }
                ],
                "fallback_content": False,
            }
        },
        is_stream=True,
    )
    env.body_template = {
        "query": "{{query}}",
        "mode": "{{ var('scene', 'chat') }}",
        "db_id": "{{ when(var('scene') == 'sql', var('db_id')) }}",
        "top_k": "{{ when(var('is_vip'), 20, 5) }}",
    }
    adapter = TargetApiAdapter(env)
    try:
        res1 = await adapter.chat("查库", extra_variables={"scene": "sql", "db_id": "dw1", "is_vip": True})
        assert captured_requests[0] == {"query": "查库", "mode": "sql", "db_id": "dw1", "top_k": 20}
        assert res1.final_answer == "第一步完成"

        res2 = await adapter.chat("闲聊")
        assert captured_requests[1] == {"query": "闲聊", "mode": "chat", "top_k": 5}
        assert res2.final_answer == "第一步完成"
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()
