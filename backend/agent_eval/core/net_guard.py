"""统一出站 URL / SSRF 防护（P0-04）。

所有由用户可控的外部目标（环境 base_url / api_path / health_path / pre_hook.path、
模型 base_url / OpenCode serve_url、能力数据源 endpoint_url）在真正发起网络请求前
都必须经过本模块校验：

* scheme 仅允许 ``http`` / ``https``，禁止在 URL 中嵌 ``username:password@``；
* 主机名解析出的**所有** A/AAAA 地址都必须通过策略：禁止 loopback / private /
  link-local（含云元数据 ``169.254.169.254``）/ multicast / reserved / unspecified；
* 可通过 ``SSRF_ALLOWLIST_CIDRS`` / ``SSRF_ALLOWLIST_HOSTS`` 显式放行合法内网被测
  环境（开发/测试环境配置，生产默认空 = 全部禁止）；
* ``SSRF_GUARD_ENABLED`` 是全局总开关：``false``（默认）完全关闭 loopback / private /
  link-local / reserved 拦截；``true`` 恢复全部网段校验（生产环境建议显式开启）。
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
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from agent_eval.core.config import settings
from agent_eval.core.exceptions import ValidationError
from agent_eval.core.logging import get_logger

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


def guard_enabled() -> bool:
    """SSRF 防护总开关（``SSRF_GUARD_ENABLED``）。

    ``False``（默认）= 完全关闭 loopback / private / link-local / reserved 地址拦截
    （仍保留 scheme / 嵌入凭据等 URL 语法校验）；
    ``True`` = 按策略拦截上述地址，生产环境建议显式开启。
    """
    return bool(getattr(settings, "ssrf_guard_enabled", False))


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
    """判断单个 IP 是否通过策略（先看总开关，再看显式放行网段，最后看内建禁用集合）。"""
    if not guard_enabled():
        return True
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
    if not guard_enabled():
        return
    if _check_ip_literal(host, field=field):
        return
    lowered = host.lower()
    if lowered in allowlist_hosts():
        return
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise SSRFBlockedError(f"{field} 不允许指向 localhost")


#: 已校验 IP 的固定缓存时长（秒）：缓存期内同一 (scheme, host, port) 复用已校验 IP 建连，
#: 不再二次 DNS；缓存过期后必须重新校验。固定 IP 本身不受重绑定影响。
PIN_TTL_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class PinnedTarget:
    """通过 SSRF 校验的出站目标：原始 scheme/host/port 与实际用于 TCP 连接的固定 IP。"""

    url: str
    scheme: str
    host: str
    port: int
    addresses: tuple[str, ...]
    pinned_ip: str
    allowlisted: bool = False


async def resolve_pinned_target(url: str, *, field: str = "URL") -> PinnedTarget:
    """完整校验（含 DNS 解析）并返回可用于固定 IP 建连的目标描述。

    所有解析出的 IP 都必须通过策略，解析失败按拒绝处理；返回的 ``pinned_ip``
    是已通过校验的地址，调用方应把它固定用于实际 TCP 连接，避免校验与建连
    之间 DNS 重绑定（TOCTOU）。``SSRF_ALLOWLIST_HOSTS`` 命中的主机保持直通（不固定 IP）。
    """
    scheme, host, port = _parse(url, field=field)
    target_port = _default_port(scheme, port)
    lowered = host.lower()
    if not guard_enabled():
        # 总开关关闭：不做 DNS 级拦截，也不固定 IP（allowlisted=True 表示直通解析）。
        return PinnedTarget(
            url=url, scheme=scheme, host=lowered, port=target_port,
            addresses=(), pinned_ip="", allowlisted=True,
        )
    if _check_ip_literal(host, field=field):
        return PinnedTarget(
            url=url, scheme=scheme, host=lowered, port=target_port,
            addresses=(lowered,), pinned_ip=lowered,
        )
    if lowered in allowlist_hosts():
        return PinnedTarget(
            url=url, scheme=scheme, host=lowered, port=target_port,
            addresses=(), pinned_ip="", allowlisted=True,
        )
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise SSRFBlockedError(f"{field} 不允许指向 localhost")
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
    return PinnedTarget(
        url=url, scheme=scheme, host=lowered, port=target_port,
        addresses=tuple(addresses), pinned_ip=addresses[0],
    )


async def assert_url_allowed(url: str, *, field: str = "URL") -> None:
    """完整校验（含 DNS 解析）：所有解析出的 IP 都必须通过策略，解析失败按拒绝处理。"""
    await resolve_pinned_target(url, field=field)


def url_origin(url: str, *, field: str = "URL") -> tuple[str, str, int]:
    """规范化 origin：(scheme, 小写主机, 显式或默认端口)。"""
    scheme, host, port = _parse(url, field=field)
    return scheme, host.lower(), _default_port(scheme, port)


def same_origin(left: str, right: str) -> bool:
    """两个 URL 是否同源（scheme + host + 规范化端口一致）；任一非法按不同源处理。"""
    try:
        return url_origin(left) == url_origin(right)
    except SSRFBlockedError:
        return False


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


class PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """把已校验 IP 固定用于 TCP 连接的 HTTP 传输（AUDIT-010 DNS IP Pinning）。

    请求 URL 的主机被替换为 ``pinned_ip``，同时保留原始 ``Host`` 头，并通过
    httpcore 的 ``sni_hostname`` 扩展让 TLS 仍以原始主机名做 SNI / 证书校验。
    传输只允许访问其绑定的主机，其他主机一律拒绝（fail-closed）。
    """

    def __init__(self, target: PinnedTarget, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._target = target

    @property
    def target(self) -> PinnedTarget:
        return self._target

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host.lower() != self._target.host:
            raise SSRFBlockedError(
                f"URL 主机 {request.url.host} 不在已校验目标 {self._target.host} 范围内"
            )
        if not self._target.pinned_ip or self._target.allowlisted:
            return await super().handle_async_request(request)
        headers = request.headers
        headers.setdefault("Host", request.url.netloc.decode("ascii"))
        pinned_url = request.url.copy_with(host=self._target.pinned_ip)
        extensions = dict(request.extensions)
        if pinned_url.scheme == "https":
            extensions["sni_hostname"] = self._target.host
        pinned_request = httpx.Request(
            request.method,
            pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return await super().handle_async_request(pinned_request)


class GuardedAsyncTransport(httpx.AsyncBaseTransport):
    """SSRF 守卫传输：每次请求前（按 origin 在 :data:`PIN_TTL_SECONDS` 内缓存）完整校验目标，
    并把已校验 IP 固定用于实际 TCP 连接。

    * 作为 ``httpx.AsyncClient`` 的 ``transport`` 接入，可用于一个客户端访问多个目标
      （如 Webhook 分发器共享客户端），每个 origin 独立缓存与连接池；
    * 调用方显式传入自定义 ``transport=``（测试 MockTransport）时不会被覆盖；
    * ``trust_env=False``：忽略 ``HTTP(S)_PROXY`` 等环境变量，防止代理解析绕过本地校验。
    """

    def __init__(
        self,
        *,
        verify: Any = True,
        cert: Any = None,
        limits: httpx.Limits | None = None,
        http1: bool = True,
        http2: bool = False,
    ) -> None:
        self._kwargs: dict[str, Any] = {
            "verify": verify,
            "cert": cert,
            "limits": limits or httpx.Limits(),
            "http1": http1,
            "http2": http2,
            "trust_env": False,
        }
        self._transports: dict[tuple[str, str, int, str], httpx.AsyncBaseTransport] = {}
        self._cache: dict[tuple[str, str, int], tuple[float, PinnedTarget]] = {}

    async def _resolve(self, request: httpx.Request) -> PinnedTarget:
        url = request.url
        default_port = 443 if url.scheme == "https" else 80
        key = (url.scheme, url.host.lower(), int(url.port or default_port))
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and now - cached[0] <= PIN_TTL_SECONDS:
            return cached[1]
        target = await resolve_pinned_target(str(url), field="URL")
        self._cache[key] = (now, target)
        return target

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        target = await self._resolve(request)
        key = (target.scheme, target.host, target.port, target.pinned_ip)
        transport = self._transports.get(key)
        if transport is None:
            if target.pinned_ip and not target.allowlisted:
                transport = PinnedAsyncHTTPTransport(target, **self._kwargs)
            else:
                transport = httpx.AsyncHTTPTransport(**self._kwargs)
            self._transports[key] = transport
        return await transport.handle_async_request(request)

    def clear_cache(self) -> None:
        """清空已校验目标缓存（下一次请求必须重新做 DNS 校验）。"""
        self._cache.clear()

    async def aclose(self) -> None:
        transports, self._transports = list(self._transports.values()), {}
        for transport in transports:
            await transport.aclose()


def safe_client_kwargs(**overrides: Any) -> dict[str, Any]:
    """构造外发 httpx 客户端的公共安全参数。

    * ``follow_redirects=False``：禁止自动跟随重定向；
    * ``trust_env=False``（AUDIT-010）：忽略 ``HTTP(S)_PROXY`` 等环境变量，防止经代理解析
      绕过本地 SSRF 校验；
    * 未显式传入 ``transport=`` 时默认接入 :class:`GuardedAsyncTransport`，把已校验 IP 固定
      用于实际 TCP 连接（DNS IP Pinning）；调用方显式传入的自定义 transport（如测试
      MockTransport）保持不变。``verify`` / ``cert`` / ``limits`` 会同步透传给内置传输，
      随后从客户端参数中移除——``httpx.AsyncClient`` 在显式传入 ``transport=`` 时会忽略
      这些参数（mTLS 的 ``verify`` 上下文与 500 连接上限会被静默丢弃），统一由传输层持有。
    """
    kwargs: dict[str, Any] = {"follow_redirects": False, "trust_env": False}
    kwargs.update(overrides)
    kwargs["follow_redirects"] = False
    kwargs["trust_env"] = False
    if kwargs.get("transport") is None:
        kwargs.pop("transport", None)
        kwargs["transport"] = GuardedAsyncTransport(
            verify=kwargs.get("verify", True),
            cert=kwargs.get("cert"),
            limits=kwargs.get("limits") or httpx.Limits(),
        )
    # 传输层已持有 verify / cert / limits：客户端再传不会生效，还会掩盖真实配置。
    kwargs.pop("verify", None)
    kwargs.pop("cert", None)
    kwargs.pop("limits", None)
    return kwargs


def safe_request_kwargs(**overrides: Any) -> dict[str, Any]:
    """构造外发 ``client.request(...)`` 的请求级安全参数（禁止自动跟随重定向）。

    与 :func:`safe_client_kwargs`（客户端构造参数，含 ``transport`` / ``trust_env``）区分：
    ``transport`` / ``trust_env`` 只能在构造 ``httpx.AsyncClient`` 时传入。
    """
    kwargs: dict[str, Any] = {"follow_redirects": False}
    kwargs.update(overrides)
    kwargs["follow_redirects"] = False
    return kwargs


__all__: Iterable[str] = (
    "ALLOWED_SCHEMES",
    "PIN_TTL_SECONDS",
    "GuardedAsyncTransport",
    "PinnedAsyncHTTPTransport",
    "PinnedTarget",
    "SSRFBlockedError",
    "allowlist_hosts",
    "allowlist_networks",
    "assert_relative_path",
    "assert_url_allowed",
    "assert_url_syntax",
    "guard_enabled",
    "is_ip_allowed",
    "join_environment_url",
    "resolve_pinned_target",
    "safe_client_kwargs",
    "safe_request_kwargs",
    "same_origin",
    "url_origin",
)
