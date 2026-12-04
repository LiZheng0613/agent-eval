"""WP-07：认证 / 配置防呆 / WS 票据 / 审计 / 运维权限加固。"""

from __future__ import annotations

import asyncio
import ipaddress
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from billing_qa.api.v1 import auth as auth_api
from billing_qa.api.v1 import ops as ops_api
from billing_qa.api.v1 import ws as ws_api
from billing_qa.core import audit as audit_module
from billing_qa.core.audit import match_mutation_rule
from billing_qa.core.config import Settings, settings
from billing_qa.core.control_store import ControlStore, ControlStoreError, control_store
from billing_qa.core.crypto import (
    CIPHERTEXT_PREFIX,
    DecryptionError,
    decrypt_value,
    encrypt_value,
)
from billing_qa.core.exceptions import AppError
from billing_qa.core.security import hash_password, validate_password_strength
from billing_qa.models.enums import ExecutionStatus  # noqa: F401  (确保模型注册)
from billing_qa.schemas.auth import ChangePasswordRequest, LoginRequest
from billing_qa.schemas.user import UserCreate

_STRONG_SECRET = "u" * 48
_STRONG_PASSWORD = "Str0ng-Passw0rd!"


def _prod_settings(**overrides: Any) -> Settings:
    base = {
        "app_env": "prod",
        "debug": False,
        "secret_key": _STRONG_SECRET,
        "admin_password": _STRONG_PASSWORD,
        "default_project_code": "",
        "mcp_allow_dev_bypass": False,
    }
    base.update(overrides)
    return Settings(**base)


# ---------------------------------------------------------------------- #
# P2-10 生产配置防呆
# ---------------------------------------------------------------------- #
def test_production_rejects_default_secret_key() -> None:
    with pytest.raises(ValueError, match="SECRET_KEY"):
        _prod_settings(secret_key="change-me-to-a-long-random-secret")
    with pytest.raises(ValueError, match="SECRET_KEY"):
        _prod_settings(secret_key="too-short")


def test_production_rejects_default_or_weak_admin_password() -> None:
    with pytest.raises(ValueError, match="ADMIN_PASSWORD"):
        _prod_settings(admin_password="admin123")
    with pytest.raises(ValueError, match="ADMIN_PASSWORD"):
        _prod_settings(admin_password="12345678")
    with pytest.raises(ValueError, match="ADMIN_PASSWORD"):
        _prod_settings(admin_password="password")


def test_production_rejects_debug_true() -> None:
    with pytest.raises(ValueError, match="DEBUG"):
        _prod_settings(debug=True)


def test_production_accepts_hardened_config_and_dev_is_unaffected() -> None:
    hardened = _prod_settings()
    assert hardened.is_production
    assert Settings().debug is True  # 开发默认值不受影响


# ---------------------------------------------------------------------- #
# P3-01 密文前缀
# ---------------------------------------------------------------------- #
def test_ciphertext_has_prefix_and_roundtrips() -> None:
    token = encrypt_value("s3cret-value")
    assert token is not None and token.startswith(CIPHERTEXT_PREFIX)
    assert decrypt_value(token) == "s3cret-value"


def test_prefixed_ciphertext_with_wrong_key_raises() -> None:
    token = encrypt_value("hello") or ""
    tampered = CIPHERTEXT_PREFIX + token[len(CIPHERTEXT_PREFIX) :][:-4] + "AAAA"
    with pytest.raises(DecryptionError):
        decrypt_value(tampered)


def test_legacy_values_still_decrypt_or_pass_through() -> None:
    # 历史无前缀明文 / 手工数据原样返回
    assert decrypt_value("plain-legacy") == "plain-legacy"
    assert decrypt_value(None) is None and decrypt_value("") == ""


# ---------------------------------------------------------------------- #
# P2-13 密码策略
# ---------------------------------------------------------------------- #
def test_user_create_rejects_short_and_overlong_passwords() -> None:
    with pytest.raises(ValidationError):
        UserCreate(username="alice", display_name="Alice", password="1")
    with pytest.raises(ValidationError):
        # 25 个汉字 = 75 字节 > 72
        UserCreate(username="alice", display_name="Alice", password="密" * 25)
    ok = UserCreate(username="alice", display_name="Alice", password="Valid#Pass1")
    assert ok.password == "Valid#Pass1"


def test_change_password_request_enforces_policy() -> None:
    with pytest.raises(ValidationError):
        ChangePasswordRequest(old_password="whatever", new_password="short")
    ok = ChangePasswordRequest(old_password="whatever", new_password="NewStr0ng!Pass")
    assert ok.new_password == "NewStr0ng!Pass"


def test_login_request_accepts_long_input_but_hash_rejects_over_72_bytes() -> None:
    assert LoginRequest(username="a", password="x" * 100).password
    with pytest.raises(ValueError):
        hash_password("密" * 25)
    with pytest.raises(ValueError):
        validate_password_strength("a" * 73)
    assert validate_password_strength("okpassword") == "okpassword"


# ---------------------------------------------------------------------- #
# P2-14 登录限流与可信代理
# ---------------------------------------------------------------------- #
@pytest.fixture
def limiter(monkeypatch: pytest.MonkeyPatch) -> ControlStore:
    store = ControlStore()  # 独立实例，使用进程内降级，避免污染全局 Redis 计数
    monkeypatch.setattr(settings, "login_ip_rate_limit", 3)
    monkeypatch.setattr(settings, "login_ip_window_seconds", 60)
    monkeypatch.setattr(settings, "login_ip_user_failures", 2)
    monkeypatch.setattr(settings, "login_ip_user_window_seconds", 600)
    return store


async def test_login_rate_limit_ignores_successful_attempts(limiter: ControlStore) -> None:
    """M-03：成功/前置检查不计数，连续 25 次成功登录不应触发 429。"""
    for _ in range(25):
        allowed, scope = await limiter.login_attempt_allowed("10.0.0.9", "victim")
        assert allowed and scope is None


async def test_login_rate_limit_blocks_spraying_ip(limiter: ControlStore) -> None:
    """M-03：只有失败登录累加 IP 计数，超过阈值后前置检查拒绝。"""
    for _ in range(3):
        await limiter.record_login_failure("10.0.0.9", "victim")
    allowed, scope = await limiter.login_attempt_allowed("10.0.0.9", "victim")
    assert allowed is False and scope == "ip"


async def test_login_failure_counter_blocks_ip_user_pair(limiter: ControlStore) -> None:
    await limiter.record_login_failure("10.0.0.9", "bob")
    await limiter.record_login_failure("10.0.0.9", "bob")
    allowed, scope = await limiter.login_attempt_allowed("10.0.0.9", "bob")
    assert allowed is False and scope == "ip_user"
    # 同 IP 其他账号不受单账号失败计数影响（避免恶意锁号扩散）
    allowed_other, _ = await limiter.login_attempt_allowed("10.0.0.9", "carol")
    assert allowed_other is True
    # 登录成功后清零
    await limiter.clear_login_failures("10.0.0.9", "bob")
    allowed_after, _ = await limiter.login_attempt_allowed("10.0.0.9", "bob")
    assert allowed_after is True


def _request(client_host: str, headers: dict[str, str] | None = None) -> Any:
    return SimpleNamespace(
        client=SimpleNamespace(host=client_host),
        headers=headers or {},
    )


def test_client_ip_ignores_forwarded_headers_without_trusted_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", "")
    request = _request("127.0.0.1", {"x-forwarded-for": "8.8.8.8"})
    assert auth_api.resolve_client_ip(request) == "127.0.0.1"


def test_client_ip_trusts_forwarded_headers_from_trusted_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", "10.0.0.0/8,127.0.0.1")
    request = _request("127.0.0.1", {"x-forwarded-for": "8.8.8.8, 10.0.0.1"})
    assert auth_api.resolve_client_ip(request) == "8.8.8.8"
    # 客户端伪造最左首跳时，从右往左取第一个非可信 IP
    request = _request("127.0.0.1", {"x-forwarded-for": "1.2.3.4, 5.6.7.8"})
    assert auth_api.resolve_client_ip(request) == "5.6.7.8"
    request = _request("10.0.0.1", {"x-real-ip": "9.9.9.9"})
    assert auth_api.resolve_client_ip(request) == "9.9.9.9"
    # 非可信对端仍用直连地址
    request = _request("8.8.8.8", {"x-forwarded-for": "1.1.1.1"})
    assert auth_api.resolve_client_ip(request) == "8.8.8.8"


# ---------------------------------------------------------------------- #
# P2-11 WS 一次性票据
# ---------------------------------------------------------------------- #
async def test_ws_ticket_is_single_use_and_bound() -> None:
    store = ControlStore()
    ticket = await store.issue_ws_ticket("jwt-value", ttl_seconds=60)
    assert ticket and "jwt-value" not in ticket
    monkeypatched = ws_api.control_store
    try:
        ws_api.control_store = store  # type: ignore[assignment]
        assert await ws_api._resolve_ws_token(None, ticket) == "jwt-value"
        # 消费即失效：二次复用失败，且不回退到 query token（避免降级绕过）
        assert await ws_api._resolve_ws_token("query-token", ticket) is None
        assert await ws_api._resolve_ws_token("query-token", "forged-ticket") is None
        # 过渡期：未提供票据时仍兼容 query token
        assert await ws_api._resolve_ws_token("query-token", None) == "query-token"
    finally:
        ws_api.control_store = monkeypatched  # type: ignore[assignment]


async def test_ws_ticket_expiry() -> None:
    store = ControlStore()
    ticket = await store.issue_ws_ticket("jwt", ttl_seconds=5)
    store._local_ws_tickets[ticket] = ("jwt", 0.0)  # 过期
    assert await store.consume_ws_ticket(ticket) is None


async def test_ws_ticket_endpoint_issues_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    issued: list[str] = []

    async def fake_issue(token: str, ttl_seconds: int = 60) -> str:
        issued.append(token)
        return "ticket-xyz"

    monkeypatch.setattr(control_store, "issue_ws_ticket", fake_issue)
    response = await auth_api.ws_ticket(
        SimpleNamespace(headers={"authorization": "Bearer abc.def.ghi"}),
        user=SimpleNamespace(id=7),  # type: ignore[arg-type]
    )
    assert response == {"ticket": "ticket-xyz", "expires_in": 60, "user_id": 7}
    assert issued == ["abc.def.ghi"]
    with pytest.raises(AppError) as captured:
        await auth_api.ws_ticket(SimpleNamespace(headers={}), user=SimpleNamespace(id=7))  # type: ignore[arg-type]
    assert captured.value.status_code == 401


# ---------------------------------------------------------------------- #
# P2-09 JTI 吊销表 fail-closed
# ---------------------------------------------------------------------- #
async def test_is_jti_revoked_fails_closed_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BrokenRedis:
        async def exists(self, *args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("redis down")

    store = ControlStore()
    store._redis = _BrokenRedis()  # type: ignore[assignment]
    store._connected = True
    monkeypatch.setattr(settings, "app_env", "prod")
    with pytest.raises(ControlStoreError):
        await store.is_jti_revoked("jti-1")
    monkeypatch.setattr(settings, "app_env", "dev")
    assert await store.is_jti_revoked("jti-1") is False


async def test_security_maps_control_store_error_to_503(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.core import security as security_module

    async def broken(jti: str) -> bool:
        raise ControlStoreError("down")

    monkeypatch.setattr(security_module.control_store, "is_jti_revoked", broken)
    with pytest.raises(AppError) as captured:
        await security_module._resolve_token_user(
            SimpleNamespace(), {"sub": "1", "jti": "abc", "exp": "9999999999"}
        )
    assert captured.value.status_code == 503
    assert captured.value.code == "AUTH_STORE_UNAVAILABLE"


# ---------------------------------------------------------------------- #
# P2-15 声明式写操作审计规则
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/tasks", ("task", "-", "task.create")),
        ("POST", "/tasks/12/start", ("task", "12", "task.start")),
        ("POST", "/tasks/12/abort", ("task", "12", "task.abort")),
        ("POST", "/tasks/12/cases/3/retry", ("task", "12", "task.retry_case")),
        ("PUT", "/tasks/12/runtime-config", ("task", "12", "task.update_runtime_config")),
        ("POST", "/environments", ("environment", "-", "environment.create")),
        ("PUT", "/environments/5", ("environment", "5", "environment.write")),
        ("POST", "/environments/5/archive", ("environment", "5", "environment.archive")),
        ("POST", "/workspaces/projects", ("project", "-", "project.create")),
        ("POST", "/workspaces/projects/3/members", ("project_member", "3", "project.member_add")),
        ("DELETE", "/workspaces/projects/3/tokens/9", ("project_token", "3", "project.token_revoke")),
    ],
)
def test_mutation_rules_map_write_endpoints(method: str, path: str, expected: tuple[str, str, str]) -> None:
    assert match_mutation_rule(method, path) == expected


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/tasks"),
        ("POST", "/environments/5/health-check"),
        ("POST", "/environments/5/debug-chat"),
        ("POST", "/tasks/12/export"),
        ("GET", "/workspaces/my"),
    ],
)
def test_read_only_endpoints_are_not_audited(method: str, path: str) -> None:
    assert match_mutation_rule(method, path) is None


async def test_record_mutation_audit_writes_row(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _Session:
        def add(self, row: Any) -> None:
            captured.update(
                action=row.action,
                resource=row.resource,
                resource_id=row.resource_id,
                actor_id=row.actor_id,
                actor_username=row.actor_username,
                success=row.success,
                project_id=row.project_id,
            )

        async def commit(self) -> None:
            captured["committed"] = True

    class _Ctx:
        async def __aenter__(self) -> "_Session":
            return _Session()

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(audit_module, "open_bypass_session", lambda: _Ctx())
    await audit_module.record_mutation_audit(
        actor_id=42,
        actor_username="alice",
        project_id=3,
        resource="environment",
        resource_id="5",
        action="environment.archive",
        method="POST",
        path="/environments/5/archive",
        status_code=200,
    )
    assert captured == {
        "action": "environment.archive",
        "resource": "environment",
        "resource_id": "5",
        "actor_id": 42,
        "actor_username": "alice",
        "success": True,
        "project_id": 3,
        "committed": True,
    }


# ---------------------------------------------------------------------- #
# P3-06 运维权限码 / P3-07 健康与文档
# ---------------------------------------------------------------------- #
def test_ops_permission_helper_honours_permission_codes() -> None:
    """ARCH-001 §5.2：平台运维接口改用 require_platform_permission（仅看 platform_permissions，PAT 恒拒绝）。"""
    from billing_qa.core.authz import has_platform_permission
    from billing_qa.core.context import CurrentUser

    admin = CurrentUser(
        id=1, username="admin", display_name="admin", roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(), platform_permissions=frozenset({"ops:workers:read", "ops:workers:drain"}),
        is_admin=True, is_pat=False,
    )
    assert has_platform_permission(admin, "ops:workers:read") is True
    auditor = CurrentUser(
        id=2, username="auditor", display_name="auditor", roles=frozenset({"PLATFORM_AUDITOR"}),
        permissions=frozenset({"ops:workers:read", "ops:platform:read"}),
        platform_permissions=frozenset({"ops:workers:read", "ops:platform:read"}),
        is_admin=False, is_pat=False,
    )
    assert has_platform_permission(auditor, "ops:workers:read") is True
    assert has_platform_permission(auditor, "ops:workers:drain") is False
    # 项目成员即便在项目上下文拿到 maintenance:* 权限，也不在 platform_permissions 中，恒拒绝
    project_member = CurrentUser(
        id=3, username="pm", display_name="pm", roles=frozenset({"PLATFORM_MEMBER"}),
        permissions=frozenset({"maintenance:read", "maintenance:write", "ops:platform:read"}),
        platform_permissions=frozenset(),
        is_admin=False, is_pat=False,
    )
    assert has_platform_permission(project_member, "ops:platform:read") is False
    # PROJECT / USER 令牌恒拒绝；超管全局令牌按 scopes 收敛后的平台权限放行
    pat = CurrentUser(
        id=4, username="pat", display_name="pat", roles=frozenset(), permissions=frozenset({"ops:workers:read"}),
        platform_permissions=frozenset({"ops:workers:read"}), is_admin=False, is_pat=True,
    )
    assert has_platform_permission(pat, "ops:workers:read") is False
    adm = CurrentUser(
        id=5, username="adm", display_name="adm", roles=frozenset({"SYSTEM_ADMIN"}), permissions=frozenset(),
        platform_permissions=frozenset({"ops:workers:read"}), is_admin=True, is_pat=True,
        is_global_admin_token=True, token_scopes=frozenset({"ops:workers:read"}),
    )
    assert has_platform_permission(adm, "ops:workers:read") is True
    assert has_platform_permission(adm, "ops:cleanup") is False


async def test_public_health_hides_component_details(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.main import app, health

    body = await health()
    # R2 FINAL-11：仅新增 redis_mode 观测字段（redis / fallback），仍不暴露任何组件细节
    assert set(body) == {"status", "redis_mode"}
    assert body["status"] in {"ok", "degraded"}
    assert body["redis_mode"] in {"redis", "fallback"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/health")
        assert response.status_code == 200
        assert set(response.json()) == {"status", "redis_mode"}
        monkeypatch.setattr("billing_qa.main._docs_enabled", False)
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/redoc")).status_code == 404


def test_production_docs_disabled_unless_explicitly_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa import main as main_module

    assert main_module.docs_urls_enabled() is True  # 当前测试进程为开发环境
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "api_docs_enabled", False)
    assert main_module.docs_urls_enabled() is False
    monkeypatch.setattr(settings, "api_docs_enabled", True)
    assert main_module.docs_urls_enabled() is True
