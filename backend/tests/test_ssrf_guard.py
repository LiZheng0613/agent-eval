"""P0-04：统一出站 URL / SSRF 防护单元测试。

SSRF 专项测试显式清空测试基座的回环放行（conftest 仅为本地 mock server 设置），
验证拦截真实生效；放行场景单独验证配置项 ``SSRF_ALLOWLIST_CIDRS`` / ``SSRF_ALLOWLIST_HOSTS``。
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any

import pytest

from agent_eval.core.config import settings
from agent_eval.core.exceptions import AppError
from agent_eval.core.net_guard import (
    SSRFBlockedError,
    assert_relative_path,
    assert_url_allowed,
    assert_url_syntax,
    is_ip_allowed,
    join_environment_url,
    resolve_pinned_target,
)
from agent_eval.schemas.environment import EnvironmentCreate, EnvironmentUpdate, PreHookConfig
from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter
from agent_eval.services.capability.executors.cypher_tool import CypherToolExecutor
from agent_eval.services.capability.factory import build_executor


@pytest.fixture
def no_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """显式关闭测试基座的回环放行：必须验证拦截生效。"""
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "")


def _fake_getaddrinfo(monkeypatch: pytest.MonkeyPatch, addresses: list[str]) -> None:
    async def fake_getaddrinfo(host, port, *args: Any, **kwargs: Any):
        family = socket.AF_INET6 if ":" in addresses[0] else socket.AF_INET
        return [
            (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))
            for address in addresses
        ]

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)


# ---------------------------------------------------------------------- #
# IP 策略
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "::",
        "fe80::1",
        "fd00::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
    ],
)
def test_private_and_special_ranges_are_blocked(address: str, no_allowlist: None) -> None:
    assert is_ip_allowed(ipaddress.ip_address(address)) is False


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2606:4700::1111"])
def test_public_addresses_are_allowed(address: str, no_allowlist: None) -> None:
    assert is_ip_allowed(ipaddress.ip_address(address)) is True


def test_allowlist_cidr_overrides_private_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "10.0.0.0/8, 127.0.0.0/8")
    assert is_ip_allowed(ipaddress.ip_address("10.0.0.1")) is True
    assert is_ip_allowed(ipaddress.ip_address("127.0.0.1")) is True
    # 未放行的其他私网段仍然拦截
    assert is_ip_allowed(ipaddress.ip_address("192.168.1.1")) is False
    assert is_ip_allowed(ipaddress.ip_address("169.254.169.254")) is False


def test_guard_switch_default_is_off() -> None:
    """产品默认关闭 SSRF 总开关（SSRF_GUARD_ENABLED=false）。"""
    from agent_eval.core.config import Settings

    assert Settings.model_fields["ssrf_guard_enabled"].default is False


def test_guard_switch_off_allows_private_loopback_and_special(monkeypatch: pytest.MonkeyPatch) -> None:
    """SSRF_GUARD_ENABLED=false：完全关闭网段拦截（含 7.x / 10.x / 元数据 / 回环）。"""
    monkeypatch.setattr(settings, "ssrf_guard_enabled", False)
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "")
    for address in ("7.1.2.3", "10.1.2.3", "192.168.1.1", "127.0.0.1", "169.254.169.254", "fd00::1"):
        assert is_ip_allowed(ipaddress.ip_address(address)) is True
    # 语法层不再拦截 IP 字面量与 localhost
    assert_url_syntax("http://10.1.2.3:8080/hooks", field="url")
    assert_url_syntax("http://7.1.2.3/webhook", field="url")
    assert_url_syntax("http://localhost:8001/v1", field="url")
    # scheme 与嵌入凭据等 URL 语法约束仍然保留（httpx 本身也不接受这类目标）
    with pytest.raises(SSRFBlockedError):
        assert_url_syntax("ftp://10.1.2.3/x", field="url")
    with pytest.raises(SSRFBlockedError):
        assert_url_syntax("http://user:pw@10.1.2.3/", field="url")


@pytest.mark.asyncio
async def test_guard_switch_off_skips_dns_check_and_pinning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ssrf_guard_enabled", False)
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "")
    _fake_getaddrinfo(monkeypatch, ["10.1.2.3"])
    await assert_url_allowed("http://channel.internal.example/hooks")
    target = await resolve_pinned_target("http://channel.internal.example/hooks")
    # 总开关关闭时直通解析：不固定 IP，由 httpx 自行解析（含内网 DNS / 多地址场景）
    assert target.allowlisted is True
    assert target.pinned_ip == ""
    assert target.addresses == ()


# ---------------------------------------------------------------------- #
# URL 完整校验
# ---------------------------------------------------------------------- #
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1",
        "http://127.0.0.1:8002/api/chat",
        "http://localhost/health",
        "http://[::1]/",
        "http://10.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "ftp://8.8.8.8/x",
        "file:///etc/passwd",
        "http://user:pass@8.8.8.8/",
        "http://8.8.8.8:notaport/",
    ],
)
async def test_blocked_targets(url: str, no_allowlist: None) -> None:
    with pytest.raises(SSRFBlockedError):
        await assert_url_allowed(url)


@pytest.mark.asyncio
async def test_dns_resolution_to_private_ip_is_blocked(no_allowlist: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_getaddrinfo(monkeypatch, ["10.1.2.3"])

    with pytest.raises(SSRFBlockedError) as captured:
        await assert_url_allowed("http://internal.example.com/")
    assert "10.1.2.3" in str(captured.value)


@pytest.mark.asyncio
async def test_dns_mixed_public_and_private_answer_is_blocked(no_allowlist: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """任一解析结果命中私网即拒绝，防止攻击者混入公网记录绕过。"""
    _fake_getaddrinfo(monkeypatch, ["8.8.8.8", "192.168.0.5"])

    with pytest.raises(SSRFBlockedError):
        await assert_url_allowed("http://mixed.example.com/")


@pytest.mark.asyncio
async def test_dns_failure_is_fail_closed(no_allowlist: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*args: Any, **kwargs: Any):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", failing)
    with pytest.raises(SSRFBlockedError):
        await assert_url_allowed("http://does-not-exist.invalid/")


@pytest.mark.asyncio
async def test_allowlist_host_and_cidr_allow_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "127.0.0.0/8,::1/128")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "localhost")
    await assert_url_allowed("http://127.0.0.1:8002/api/chat")
    await assert_url_allowed("http://localhost:8001/v1")
    await assert_url_allowed("http://[::1]:8002")
    # 放行仅限配置的网段 / 主机：其他私网与元数据地址仍然拦截
    with pytest.raises(SSRFBlockedError):
        await assert_url_allowed("http://10.0.0.1/")
    with pytest.raises(SSRFBlockedError):
        await assert_url_allowed("http://169.254.169.254/latest/meta-data/")


@pytest.mark.asyncio
async def test_syntax_check_rejects_ip_literal_and_userinfo_without_dns(no_allowlist: None) -> None:
    for bad in ("http://127.0.0.1", "http://[::1]", "http://localhost", "http://10.0.0.1", "http://169.254.169.254"):
        with pytest.raises(SSRFBlockedError):
            assert_url_syntax(bad, field="base_url")
    with pytest.raises(SSRFBlockedError):
        assert_url_syntax("http://user:pw@8.8.8.8/", field="base_url")
    with pytest.raises(SSRFBlockedError):
        assert_url_syntax("javascript:alert(1)", field="base_url")
    # 主机名形式的地址不做 DNS，留到真正发请求前校验
    assert_url_syntax("http://internal.example.com/", field="base_url")
    assert isinstance(SSRFBlockedError("x"), AppError)
    assert SSRFBlockedError("x").code == "SSRF_BLOCKED"
    assert SSRFBlockedError("x").status_code == 422


# ---------------------------------------------------------------------- #
# 路径字段只能是相对路径
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("path", ["http://evil.example/x", "https://evil.example", "//evil.example/x", "/\\evil.example"])
def test_absolute_path_fields_are_rejected(path: str) -> None:
    with pytest.raises(SSRFBlockedError):
        assert_relative_path(path, field="api_path")


def test_relative_path_fields_are_accepted() -> None:
    assert assert_relative_path("/api/chat", field="api_path") == "/api/chat"
    assert assert_relative_path("api/chat", field="api_path") == "api/chat"
    assert assert_relative_path(None, field="api_path") is None


def test_join_url_never_lets_path_override_host() -> None:
    assert join_environment_url("http://host", "/api/chat") == "http://host/api/chat"
    assert join_environment_url("http://host/", "api/chat") == "http://host/api/chat"
    with pytest.raises(SSRFBlockedError):
        join_environment_url("http://host", "http://169.254.169.254/latest")


# ---------------------------------------------------------------------- #
# 接入点：环境 Schema / TargetApiAdapter / 能力数据源
# ---------------------------------------------------------------------- #
def test_environment_schema_rejects_private_base_url_and_absolute_paths(no_allowlist: None) -> None:
    base = {"code": "E", "name": "n"}
    with pytest.raises(SSRFBlockedError):
        EnvironmentCreate(**base, base_url="http://169.254.169.254")
    with pytest.raises(SSRFBlockedError):
        EnvironmentUpdate(base_url="http://127.0.0.1:8002")
    with pytest.raises(SSRFBlockedError):
        EnvironmentCreate(**base, base_url="http://8.8.8.8", api_path="http://169.254.169.254/")
    with pytest.raises(SSRFBlockedError):
        EnvironmentCreate(**base, base_url="http://8.8.8.8", health_path="//evil.example/health")
    with pytest.raises(SSRFBlockedError):
        EnvironmentCreate(**base, base_url="http://8.8.8.8", pre_hook={"enabled": True, "path": "https://evil.example/token"})
    with pytest.raises(SSRFBlockedError):
        PreHookConfig(path="//evil.example/token")


def test_environment_schema_accepts_allowlisted_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "127.0.0.0/8")
    created = EnvironmentCreate(code="E", name="n", base_url="http://127.0.0.1:8002", api_path="/chat")
    assert created.base_url == "http://127.0.0.1:8002"


def _ctx(base_url: str = "http://8.8.8.8", **overrides: Any) -> EnvContext:
    base = {
        "id": 1,
        "base_url": base_url,
        "health_path": "/health",
        "api_method": "POST",
        "api_path": "/api/chat",
        "headers_template": None,
        "body_template": None,
        "is_stream": False,
        "extractors": None,
        "pre_hook": None,
        "timeout_seconds": 10.0,
        "verify_ssl": True,
    }
    base.update(overrides)
    return EnvContext(**base)


def test_target_adapter_rejects_private_target_on_construction(no_allowlist: None) -> None:
    with pytest.raises(SSRFBlockedError):
        TargetApiAdapter(_ctx("http://169.254.169.254"))
    with pytest.raises(SSRFBlockedError):
        TargetApiAdapter(_ctx("http://127.0.0.1:8002"))
    with pytest.raises(SSRFBlockedError):
        TargetApiAdapter(_ctx(api_path="http://169.254.169.254/latest"))
    with pytest.raises(SSRFBlockedError):
        TargetApiAdapter(_ctx(pre_hook={"enabled": True, "path": "http://169.254.169.254/"}))


def test_target_adapter_chat_url_uses_relative_path_only() -> None:
    adapter = TargetApiAdapter(_ctx(api_path="chat"))
    assert adapter.env.chat_url == "http://8.8.8.8/chat"
    assert adapter._join_url("/health", field="health_path") == "http://8.8.8.8/health"


@pytest.mark.asyncio
async def test_target_adapter_dns_check_blocks_private_resolution(no_allowlist: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_getaddrinfo(monkeypatch, ["192.168.1.10"])

    adapter = TargetApiAdapter(_ctx("http://target.example.com"))
    with pytest.raises(SSRFBlockedError):
        await adapter.ensure_target_allowed()
    # 校验失败不得缓存放行结果
    assert adapter._target_checked is False


@pytest.mark.asyncio
async def test_target_adapter_health_check_blocked_before_network(no_allowlist: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """主机名解析到回环且未放行时 health_check 直接抛出 422，而不是被兜底成「探活失败」。"""
    _fake_getaddrinfo(monkeypatch, ["127.0.0.1"])
    adapter = TargetApiAdapter(_ctx("http://target.example.com"))
    with pytest.raises(SSRFBlockedError):
        await adapter.health_check()


def test_target_adapter_client_never_follows_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(
        "agent_eval.services.adapter.target_api.httpx.AsyncClient", FakeAsyncClient
    )
    adapter = TargetApiAdapter(_ctx("http://8.8.8.8"))
    adapter._client()
    assert captured["follow_redirects"] is False


@pytest.mark.asyncio
async def test_cypher_tool_executor_blocks_private_endpoint(no_allowlist: None) -> None:
    executor = CypherToolExecutor("http://127.0.0.1:8003", timeout_seconds=1)
    with pytest.raises(SSRFBlockedError):
        await executor.health()


def test_build_executor_rejects_private_endpoint(no_allowlist: None) -> None:
    with pytest.raises(SSRFBlockedError):
        build_executor({"kind": "CYPHER_TOOL", "endpoint_url": "http://169.254.169.254", "timeout_seconds": 5})
    with pytest.raises(SSRFBlockedError):
        build_executor({"kind": "CYPHER_TOOL", "endpoint_url": "http://user:pw@8.8.8.8", "timeout_seconds": 5})
    # 占位符渲染后的最终地址同样受控
    with pytest.raises(SSRFBlockedError):
        build_executor(
            {"kind": "CYPHER_TOOL", "endpoint_url": "http://{{HOST}}:8003", "timeout_seconds": 5},
            env_vars={"HOST": "10.0.0.5"},
        )


def test_build_executor_accepts_allowlisted_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "127.0.0.0/8")
    executor = build_executor({"kind": "CYPHER_TOOL", "endpoint_url": "http://127.0.0.1:8003", "timeout_seconds": 5})
    assert isinstance(executor, CypherToolExecutor)
