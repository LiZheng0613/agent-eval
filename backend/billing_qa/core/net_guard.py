"""统一出站 URL / SSRF 防护（P0-04）。

所有由用户可控的外部目标（环境 base_url / api_path / health_path / pre_hook.path、
模型 base_url / OpenCode serve_url、能力数据源 endpoint_url）在真正发起网络请求前
都必须经过本模块校验：

* scheme 仅允许 ``http`` / ``https``，禁止在 URL 中嵌 ``username:password@``；
* 主机名解析出的**所有** A/AAAA 地址都必须通过策略：禁止 loopback / private /
  link-local（含云元数据 ``169.254.169.254``）/ multicast / reserved / unspecified；
* 可通过 ``SSRF_ALLOWLIST_CIDRS`` / ``SSRF_ALLOWLIST_HOSTS`` 显式放行合法内网被测
  环境（开发/测试环境配置，生产默认空 = 全部禁止）；
* 路径类字段（``api_path`` / ``health_path`` / ``pre_hook.path``）只能是相对路径，
  禁止借绝对 URL 覆盖域名；
* 外发 ``httpx.AsyncClient`` 一律 ``follow_redirects=False``，避免重定向绕过校验。

分两级使用：

* :func:`assert_url_syntax`（同步、无 DNS）：保存配置时即时拒绝非法 scheme、
  嵌入凭据以及 IP 字面量 / ``localhost`` 命中禁网段的情况；
* :func:`assert_url_allowed`（异步、含 DNS）：真正发起请求前做完整校验。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import socket
from collections.abc import Iterable
from typing import Any

from billing_qa.core.config import settings
from billing_qa.core.exceptions import ValidationError
from billing_qa.core.logging import get_logger

logger = get_logger(__name__)

ALLOWED_SCHEMES = frozenset({"http", "https"})
#: 相对路径字段不得出现 scheme 或协议相对前缀（`//evil`、`/\evil`）
_ABSOLUTE_PATH_PATTERN = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9+.-]*:)?//|^[/\\]{2}", re.IGNORECASE
)
_SCHEME_PATTERN = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")

#: 除 ``ipaddress`` 内建判断外额外显式禁止的网段（CGNAT / 保留 / 文档 / 基准测试）
_EXTRA_BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("2002::/16"),
)


class SSRFBlockedError(ValidationError):
    """目标地址命中 SSRF 防护策略（422，code=SSRF_BLOCKED）。"""

    def __init__(self, message: str = "目标地址被 SSRF 防护策略拒绝"):
        super().__init__(message)
        self.code = "SSRF_BLOCKED"


def _split_list(raw: str) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def allowlist_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in _split_list(getattr(settings, "ssrf_allowlist_cidrs", "")):
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("SSRF_ALLOWLIST_CIDRS 含非法网段，已忽略: %s", item)
    return networks


def allowlist_hosts() -> set[str]:
    return {item.lower().rstrip(".") for item in _split_list(getattr(settings, "ssrf_allowlist_hosts", ""))}


def _embedded_ipv4(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """提取 IPv4-mapped / 6to4 / NAT64 中嵌入的 IPv4 地址，按同一策略检查。"""
    with contextlib.suppress(ValueError):
        mapped = address.ipv4_mapped or address.sixtofour
        if mapped is not None:
            return mapped
        if address in ipaddress.ip_network("64:ff9b::/96"):
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def is_ip_allowed(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """判断单个 IP 是否通过策略（先看显式放行网段，再看内建禁用集合）。"""
    networks = allowlist_networks()
    if any(address in network for network in networks):
        return True
    if address.is_loopback or address.is_private or address.is_link_local:
        return False
    if address.is_multicast or address.is_reserved or address.is_unspecified:
        return False
    if any(address in network for network in _EXTRA_BLOCKED_NETWORKS):
        return False
    if isinstance(address, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(address)
        if embedded is not None and not is_ip_allowed(embedded):
            return False
    return True


def _parse(url: str, *, field: str = "URL") -> tuple[str, str, int | None]:
    raw = str(url or "").strip()
    if not raw:
        raise SSRFBlockedError(f"{field} 不能为空")
    match = _SCHEME_PATTERN.match(raw)
    if match is None or match.group(1).lower() not in ALLOWED_SCHEMES:
        raise SSRFBlockedError(f"{field} 仅允许 http:// 或 https://")
    scheme = match.group(1).lower()
    rest = raw[len(match.group(0)) :]
    # authority 结束于第一个 / ? #
    cut = len(rest)
    for sep in ("/", "?", "#"):
        index = rest.find(sep)
        if index != -1:
            cut = min(cut, index)
    authority = rest[:cut]
    if "@" in authority:
        raise SSRFBlockedError(f"{field} 不允许在地址中嵌入用户名或密码")
    host = authority
    port: int | None = None
    if host.startswith("["):
        end = host.find("]")
        if end == -1:
            raise SSRFBlockedError(f"{field} 的 IPv6 地址格式错误")
        port_text = host[end + 1 :]
        host = host[1:end]
        if port_text:
            try:
                port = int(port_text.lstrip(":"))
            except ValueError as exc:
                raise SSRFBlockedError(f"{field} 端口不合法") from exc
    else:
        if ":" in host:
            host, _, port_text = host.rpartition(":")
            if port_text:
                try:
                    port = int(port_text)
                except ValueError as exc:
                    raise SSRFBlockedError(f"{field} 端口不合法") from exc
    host = host.strip().rstrip(".")
    if not host:
        raise SSRFBlockedError(f"{field} 缺少主机名")
    if any(ch in host for ch in " \t\r\n"):
        raise SSRFBlockedError(f"{field} 主机名含非法字符")
    return scheme, host, port


def _default_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def _check_ip_literal(host: str, *, field: str) -> bool:
    """主机是 IP 字面量时按策略校验；返回是否为 IP 字面量。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if not is_ip_allowed(address):
        raise SSRFBlockedError(f"{field} 指向被禁止的地址 {host}")
    return True


def assert_url_syntax(url: str, *, field: str = "URL") -> None:
    """同步快速校验：scheme / 嵌入凭据 / IP 字面量 / localhost 命中禁网段。"""
    scheme, host, _port = _parse(url, field=field)
    del scheme
    if _check_ip_literal(host, field=field):
        return
    lowered = host.lower()
    if lowered in allowlist_hosts():
        return
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise SSRFBlockedError(f"{field} 不允许指向 localhost")


async def assert_url_allowed(url: str, *, field: str = "URL") -> None:
    """完整校验（含 DNS 解析）：所有解析出的 IP 都必须通过策略，解析失败按拒绝处理。"""
    scheme, host, port = _parse(url, field=field)
    if _check_ip_literal(host, field=field):
        return
    lowered = host.lower()
    if lowered in allowlist_hosts():
        return
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise SSRFBlockedError(f"{field} 不允许指向 localhost")
    target_port = _default_port(scheme, port)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host,
            target_port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except (TimeoutError, OSError) as exc:
        raise SSRFBlockedError(f"{field} 主机 {host} 无法解析") from exc
    addresses: list[str] = []
    for _family, _type, _proto, _canonical, sockaddr in infos:
        address_text = str(sockaddr[0]).split("%", 1)[0]
        try:
            address = ipaddress.ip_address(address_text)
        except ValueError:
            continue
        addresses.append(str(address))
        if not is_ip_allowed(address):
            logger.warning(
                "SSRF 防护拦截: host=%s resolved=%s field=%s", host, address, field
            )
            raise SSRFBlockedError(
                f"{field} 主机 {host} 解析到被禁止的地址 {address}"
            )
    if not addresses:
        raise SSRFBlockedError(f"{field} 主机 {host} 未解析到可用地址")


def assert_relative_path(value: str | None, *, field: str) -> str | None:
    """路径类字段只能是相对路径：禁止 ``http://`` / ``https://`` / ``//`` 等覆盖域名。"""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return raw
    if _ABSOLUTE_PATH_PATTERN.match(raw) or "://" in raw.split("?", 1)[0].split("#", 1)[0]:
        raise SSRFBlockedError(
            f"{field} 只能是相对路径（禁止以 http://、https:// 或 // 开头的绝对 URL）"
        )
    return raw


def join_environment_url(base_url: str, path: str | None, *, field: str = "api_path") -> str:
    """统一的环境 URL 拼接：先强制相对路径，再拼接到 base_url 之上。"""
    assert_relative_path(path, field=field)
    raw = str(path or "")
    if raw and not raw.startswith("/"):
        raw = "/" + raw
    return f"{str(base_url or '').rstrip('/')}{raw}"


def safe_client_kwargs(**overrides: Any) -> dict[str, Any]:
    """构造外发 httpx 客户端的公共安全参数（禁止自动跟随重定向）。"""
    kwargs: dict[str, Any] = {"follow_redirects": False}
    kwargs.update(overrides)
    kwargs["follow_redirects"] = False
    return kwargs


__all__: Iterable[str] = (
    "ALLOWED_SCHEMES",
    "SSRFBlockedError",
    "allowlist_hosts",
    "allowlist_networks",
    "assert_relative_path",
    "assert_url_allowed",
    "assert_url_syntax",
    "is_ip_allowed",
    "join_environment_url",
    "safe_client_kwargs",
)
