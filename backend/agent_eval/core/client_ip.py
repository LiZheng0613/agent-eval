"""客户端 IP 解析（P2-14 / M-03）：自助注册与邀请码兑换的 IP 限流共用。"""

from __future__ import annotations

import ipaddress

from fastapi import Request

from agent_eval.core.config import settings


def resolve_client_ip(request: Request) -> str | None:
    """解析客户端 IP（P2-14 / M-03）。

    仅当直连对端属于 ``TRUSTED_PROXY_CIDRS`` 时才信任 ``X-Forwarded-For`` 或
    ``X-Real-IP``；否则一律使用直连地址，防止伪造反代头绕过 IP 限流。

    XFF 链路从右往左扫描，取第一个**不在可信代理网段内**的合法 IP：
    最右侧是离服务端最近、由可信代理写入的地址，最左侧可被客户端任意伪造。
    """
    direct = request.client.host if request.client else None
    trusted = [
        item.strip()
        for item in (settings.trusted_proxy_cidrs or "").split(",")
        if item.strip()
    ]
    if not trusted or not direct:
        return direct
    try:
        address = ipaddress.ip_address(direct)
    except ValueError:
        return direct
    trusted_networks = [
        ipaddress.ip_network(cidr, strict=False) for cidr in trusted
    ]
    if not any(address in network for network in trusted_networks):
        return direct
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        for candidate in reversed(forwarded.split(",")):
            token = candidate.strip()
            if not token:
                continue
            try:
                candidate_ip = ipaddress.ip_address(token)
            except ValueError:
                continue
            if any(candidate_ip in network for network in trusted_networks):
                continue
            return str(candidate_ip)
    real_ip = request.headers.get("x-real-ip", "").strip()
    return real_ip or direct
