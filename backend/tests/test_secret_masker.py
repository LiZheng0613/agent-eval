"""P1-05 / P2-12：统一凭据脱敏器与环境 / 模型响应脱敏。"""

from __future__ import annotations

from datetime import datetime

import pytest

from billing_qa.api.v1.serializers import env_to_out, model_to_out
from billing_qa.core.crypto import encrypt_value
from billing_qa.core.secret_masker import (
    MASK,
    is_placeholder,
    is_sensitive_key,
    mask_mapping,
    mask_nested,
    mask_pre_hook,
    mask_url_credentials,
    merge_placeholders,
)
from billing_qa.models.environment import Environment
from billing_qa.models.model_config import ModelConfig


@pytest.mark.parametrize(
    "key",
    [
        "Authorization",
        "authorization",
        "Proxy-Authorization",
        "Cookie",
        "Set-Cookie",
        "X-API-Key",
        "api-key",
        "apiKey",
        "API_KEY",
        "token",
        "access_token",
        "secret",
        "password",
        "credential",
        "private_key",
        "clientSecret",
        "auth",
        "x-auth",
        "auth_code",
        "authCode",
        "jwt",
        "sid",
        "sessionId",
        "bearer",
        "access",
        "accessCode",
        "x-token",
    ],
)
def test_sensitive_keys_are_detected(key: str) -> None:
    assert is_sensitive_key(key) is True


@pytest.mark.parametrize(
    "key",
    [
        "Content-Type",
        "Accept",
        "X-Request-Id",
        "tenant",
        "notes",
        # P1-05 / P2-22：以下业务/遥测字段绝不能被敏感词边界误杀
        "statement",
        "trace_id",
        "span_id",
        "node_id",
        "query_id",
        "user_query",
        "columns",
        "rows",
        "auth_type",
        "session_sync",
        "accessibility",
        "cache_status",
        "author",
        "access_type",
    ],
)
def test_non_sensitive_keys_are_not_masked(key: str) -> None:
    assert is_sensitive_key(key) is False


def test_mask_mapping_keeps_template_references_and_plain_values() -> None:
    masked = mask_mapping(
        {
            "Authorization": "Bearer abc123",
            "X-Token": "{{ auth_token }}",
            "X-Api-Key": "",
            "Cookie": None,
            "Content-Type": "application/json",
            "X-Tenant": "demo",
        }
    )
    assert masked == {
        "Authorization": MASK,
        "X-Token": "{{ auth_token }}",
        "X-Api-Key": "",
        "Cookie": None,
        "Content-Type": "application/json",
        "X-Tenant": "demo",
    }


def test_mask_nested_handles_lists_and_depth() -> None:
    masked = mask_nested(
        {
            "headers": {"Authorization": "Bearer x", "Accept": "json"},
            "items": [{"api_key": "k", "name": "n"}, "plain"],
            "nested": {"deep": {"password": "p"}},
        }
    )
    assert masked["headers"]["Authorization"] == MASK
    assert masked["headers"]["Accept"] == "json"
    assert masked["items"][0] == {"api_key": MASK, "name": "n"}
    assert masked["items"][1] == "plain"
    assert masked["nested"]["deep"]["password"] == MASK


def test_mask_pre_hook_covers_headers_and_body() -> None:
    masked = mask_pre_hook(
        {
            "enabled": True,
            "path": "/api/auth/token",
            "headers": {"X-API-Key": "secret-key", "Accept": "application/json"},
            "body": {"username": "u", "password": "pw", "nested": {"token": "t"}},
        }
    )
    assert masked["headers"]["X-API-Key"] == MASK
    assert masked["headers"]["Accept"] == "application/json"
    assert masked["body"]["password"] == MASK
    assert masked["body"]["username"] == "u"
    assert masked["body"]["nested"]["token"] == MASK


def test_merge_placeholders_keeps_existing_values() -> None:
    existing = {"Authorization": "Bearer real", "X-Other": "keep", "body": {"password": "pw", "n": 1}}
    incoming = {"Authorization": MASK, "X-Other": "changed", "body": {"password": "***", "n": 2}}
    merged = merge_placeholders(incoming, existing)
    assert merged["Authorization"] == "Bearer real"
    assert merged["X-Other"] == "changed"
    assert merged["body"]["password"] == "pw"
    assert merged["body"]["n"] == 2
    assert is_placeholder(MASK) is True
    assert is_placeholder(" *** ") is True
    # 库中无原值时保留占位符（由后续校验处理）
    assert merge_placeholders({"Authorization": MASK}, None)["Authorization"] == MASK


def _environment() -> Environment:
    stamp = datetime.now()
    return Environment(
        id=42,
        code="ENV-MASK",
        name="脱敏环境",
        base_url="http://8.8.8.8",
        health_path="/health",
        api_method="POST",
        api_path="/api/chat",
        headers_template={
            "Authorization": "Bearer plain-secret",
            "X-API-Key": "plain-api-key",
            "X-Tenant": "{{ tenant_id }}",
            "Content-Type": "application/json",
        },
        pre_hook={
            "enabled": True,
            "method": "POST",
            "path": "/api/auth/token",
            "headers": {"X-API-Key": "hook-secret", "Accept": "application/json"},
            "body": {"username": "demo", "password": "hook-password"},
            "extract": {"auth_token": "$.data.token"},
        },
        is_stream=False,
        session_mode="SERVER_RETURNED",
        timeout_seconds=30,
        verify_ssl=True,
        is_active=True,
        created_at=stamp,
        updated_at=stamp,
    )


def test_env_to_out_masks_credentials_without_secret_read() -> None:
    hidden = env_to_out(_environment(), reveal=False)
    assert hidden.headers_template["Authorization"] == MASK
    assert hidden.headers_template["X-API-Key"] == MASK
    assert hidden.headers_template["X-Tenant"] == "{{ tenant_id }}"
    assert hidden.headers_template["Content-Type"] == "application/json"
    assert hidden.pre_hook["headers"]["X-API-Key"] == MASK
    assert hidden.pre_hook["headers"]["Accept"] == "application/json"
    assert hidden.pre_hook["body"]["password"] == MASK
    assert hidden.pre_hook["body"]["username"] == "demo"
    assert hidden.pre_hook["extract"] == {"auth_token": "$.data.token"}


def test_env_to_out_reveals_credentials_with_secret_read() -> None:
    shown = env_to_out(_environment(), reveal=True)
    assert shown.headers_template["Authorization"] == "Bearer plain-secret"
    assert shown.pre_hook["body"]["password"] == "hook-password"


def test_model_to_out_masks_extra_params_without_secret_read() -> None:
    stamp = datetime.now()
    model = ModelConfig(
        id=7,
        code="JUDGE-MASK",
        name="judge",
        role="JUDGE",
        provider="openai-compatible",
        connection_type="OPENAI_COMPATIBLE",
        base_url="http://8.8.8.8/v1",
        api_key_encrypted=encrypt_value("sk-real"),
        model_name="m",
        temperature=0.0,
        max_tokens=10,
        timeout_seconds=10,
        rpm_limit=0,
        max_retries=0,
        response_format_json=True,
        is_active=True,
        created_at=stamp,
        updated_at=stamp,
        extra_params={
            "api_key": "extra-key",
            "headers": {"Authorization": "Bearer extra"},
            "temperature": 0.3,
            "note": "keep",
        },
    )
    hidden = model_to_out(model, reveal=False)
    assert hidden.extra_params["api_key"] == MASK
    assert hidden.extra_params["headers"]["Authorization"] == MASK
    assert hidden.extra_params["temperature"] == 0.3
    assert hidden.extra_params["note"] == "keep"
    assert hidden.api_key is None
    shown = model_to_out(model, reveal=True)
    assert shown.extra_params["api_key"] == "extra-key"
    assert shown.api_key == "sk-real"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("redis://:s3cr3t-pass@redis:6379/0", "redis://:***@redis:6379/0"),
        ("rediss://default:p@ss@redis.corp.local:6379/1", "rediss://default:***@redis.corp.local:6379/1"),
        ("postgresql+asyncpg://billingqa:topsecret@10.0.0.5:5432/batch_test", "postgresql+asyncpg://billingqa:***@10.0.0.5:5432/batch_test"),
        ("redis://:pw@[::1]:6379/0", "redis://:***@[::1]:6379/0"),
        ("redis://redis:6379/0", "redis://redis:6379/0"),
        ("https://api.example.com/v1?token=abc123&page=2", "https://api.example.com/v1?token=%2A%2A%2A&page=2"),
        ("", ""),
        (None, ""),
    ],
)
def test_mask_url_credentials(raw: str | None, expected: str) -> None:
    masked = mask_url_credentials(raw)
    assert masked == expected
    if raw and "s3cr3t-pass" in raw:
        assert "s3cr3t-pass" not in masked


@pytest.mark.asyncio
async def test_control_store_connect_logs_masked_redis_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from billing_qa.core.config import settings
    from billing_qa.core.control_store import ControlStore

    secret = "SuperSecretRedisPwd999"

    class _FakeRedis:
        async def ping(self) -> bool:
            return True

        async def aclose(self) -> None:
            return None

    store = ControlStore()
    monkeypatch.setattr(settings, "redis_url", f"redis://:{secret}@redis:6379/0")
    monkeypatch.setattr(store, "_new_client", lambda: _FakeRedis())

    with caplog.at_level("INFO", logger="billing_qa.core.control_store"):
        await store.connect()
        await store.close()

    joined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert secret not in joined
    assert "redis://:***@redis:6379/0" in joined
