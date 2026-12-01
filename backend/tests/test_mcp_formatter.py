"""MCP 格式化层单元测试：脱敏、截断、Trace 裁剪与结构化返回。"""

from __future__ import annotations

import json

from mcp.types import ResourceLink

from billing_qa.mcp.formatter import (
    MASK_VALUE,
    as_call_result,
    bounded_payload,
    compact_trace,
    mask_payload,
    pagination,
    slice_utf8,
    truncate_utf8,
    unexpected_error,
)
from billing_qa.mcp.schemas import (
    McpErrorDetail,
    McpResourceRef,
    McpToolResult,
)


def test_mask_payload_masks_secrets_but_keeps_counts():
    payload = {
        "api_key": "sk-secret",
        "serve_password": "p@ss",
        "headers_template": {
            "Authorization": "Bearer abc",
            "X-API-Key": "sk-secret-123",
            "X-Auth-Token": "tok-456",
            "Proxy-Authorization": "Basic xyz",
            "api-key": "k-789",
            "X-Tenant": "t1",
        },
        "basic_auth": {"username": "u", "password": "pw", "password_set": True},
        "mtls": {
            "client_key_pem": "-----BEGIN KEY-----",
            "client_cert_pem": "cert",
        },
        "max_tokens": 2048,
        "simulator_tokens": 12,
        "token_type": "bearer",
        "api_key_masked": "******",
        "variables": [
            {"key": "A", "value_plain": "plain", "value_masked": "******"},
        ],
    }
    masked = mask_payload(payload)
    assert masked["api_key"] == MASK_VALUE
    assert masked["serve_password"] == MASK_VALUE
    assert masked["headers_template"]["Authorization"] == MASK_VALUE
    assert masked["headers_template"]["X-API-Key"] == MASK_VALUE
    assert masked["headers_template"]["X-Auth-Token"] == MASK_VALUE
    assert masked["headers_template"]["Proxy-Authorization"] == MASK_VALUE
    assert masked["headers_template"]["api-key"] == MASK_VALUE
    assert masked["headers_template"]["X-Tenant"] == "t1"
    assert masked["basic_auth"]["password"] == MASK_VALUE
    assert masked["basic_auth"]["password_set"] is True
    assert masked["mtls"]["client_key_pem"] == MASK_VALUE
    assert masked["mtls"]["client_cert_pem"] == "cert"
    # 统计类 token 字段不能被误伤
    assert masked["max_tokens"] == 2048
    assert masked["simulator_tokens"] == 12
    assert masked["token_type"] == "bearer"
    assert masked["api_key_masked"] == "******"
    assert masked["variables"][0]["value_plain"] == MASK_VALUE


def test_mask_payload_disabled_returns_original():
    payload = {"api_key": "sk-secret"}
    assert mask_payload(payload, mask=False)["api_key"] == "sk-secret"


def test_truncate_utf8_is_utf8_safe():
    text = "中文" * 100
    truncated, flag = truncate_utf8(text, 11)
    assert flag is True
    assert len(truncated.encode("utf-8")) <= 11
    # 截断后的文本必须能正常编码解码（没有半个字符）
    truncated.encode("utf-8").decode("utf-8")
    kept, flag2 = truncate_utf8("abc", 16)
    assert kept == "abc" and flag2 is False


def test_slice_utf8_offset_and_tail():
    text = "abcdefghij"
    fragment, more = slice_utf8(text, 2, 4)
    assert fragment == "cdef"
    assert more is True
    fragment, more = slice_utf8(text, 8, 100)
    assert fragment == "ij"
    assert more is False


def test_compact_trace_drops_raw_fields_unless_requested():
    detail = {
        "id": 1,
        "case_snapshot": {"big": "x"},
        "raw_request_response": [{"big": "y"}],
        "turns": [
            {
                "turn_index": 1,
                "query": "hi",
                "request_payload": {"raw": 1},
                "response_raw": "raw",
                "raw_db_data": {"rows": 1},
            }
        ],
        "judges": [{"model_name": "j", "judge_prompt": "prompt", "raw_response": {}}],
    }
    compacted = compact_trace(detail)
    assert "raw_request_response" not in compacted
    assert "case_snapshot" not in compacted
    assert "request_payload" not in compacted["turns"][0]
    assert "response_raw" not in compacted["turns"][0]
    assert "query" in compacted["turns"][0]
    assert "judge_prompt" not in compacted["judges"][0]

    full = compact_trace(
        detail, include_snapshot=True, include_judge_prompts=True
    )
    assert "case_snapshot" in full
    assert "judge_prompt" in full["judges"][0]


def test_bounded_payload_falls_back_to_excerpt():
    data = {"items": ["x" * 1000 for _ in range(10)]}
    bounded, truncated = bounded_payload(data, 100)
    assert truncated is True
    assert "excerpt" in bounded
    small, truncated2 = bounded_payload({"a": 1}, 1024)
    assert truncated2 is False and small == {"a": 1}


def test_pagination_has_more():
    page = pagination(1, 20, 45)
    assert page.has_more is True and page.total == 45
    assert pagination(3, 20, 45).has_more is False


def test_as_call_result_contains_structured_and_resource_link():
    result = McpToolResult(
        summary="ok",
        data={"a": 1},
        resource_links=[McpResourceRef(uri="billing-qa://tasks/1", name="任务 1")],
    )
    call_result = as_call_result(result)
    assert call_result.structuredContent == {
        "ok": True,
        "summary": "ok",
        "data": {"a": 1},
        "truncated": False,
        "resource_links": [
            {"uri": "billing-qa://tasks/1", "name": "任务 1", "mime_type": "application/json"}
        ],
        "hints": [],
    }
    assert call_result.isError is False
    assert any(isinstance(block, ResourceLink) for block in call_result.content)
    assert json.loads(call_result.content[0].text)["summary"] == "ok"


def test_as_call_result_marks_business_error():
    result = McpToolResult(
        ok=False,
        summary="失败",
        error=McpErrorDetail(
            code="NOT_FOUND", status_code=404, message="不存在", hint=None
        ),
    )
    call_result = as_call_result(result)
    assert call_result.isError is True
    assert call_result.structuredContent["error"]["code"] == "NOT_FOUND"


def test_unexpected_error_does_not_leak_internal_text() -> None:
    secret_message = "SELECT * FROM sys_user WHERE password='leak'"
    result = unexpected_error(RuntimeError(secret_message), summary="执行失败")
    assert result.ok is False
    assert result.error is not None
    assert result.error.code == "INTERNAL_ERROR"
    assert "RuntimeError" in result.error.message
    assert "SELECT" not in result.error.message
    assert "leak" not in result.error.message
    assert secret_message not in result.model_dump_json()
