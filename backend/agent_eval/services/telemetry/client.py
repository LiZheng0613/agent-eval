"""平台托管的 Telemetry 出站客户端（SSRF / 超时 / 鉴权 / 响应上限）。"""

from __future__ import annotations

import contextlib
import os
import shutil
import ssl
import tempfile
from collections.abc import AsyncIterator
from typing import Any

import httpx

from agent_eval.core.config import settings
from agent_eval.core.crypto import decrypt_value
from agent_eval.core.net_guard import (
    assert_url_allowed,
    assert_url_syntax,
    safe_client_kwargs,
)

#: 单次底座响应上限（与主适配器同口径，防止恶意/异常载荷拖垮 Worker/Cron）
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
_DEFAULT_TIMEOUT = 15.0


class TelemetryConfigError(RuntimeError):
    """P2-8：底座客户端静态配置错误（证书/密钥不可用），属于永久性失败。"""


_PEM_FIELDS = {"client_cert", "client_key", "ca_cert", "client_cert_pem", "client_key_pem", "ca_cert_pem"}


def decode_auth_config(auth_config: dict[str, Any] | None) -> dict[str, Any]:
    """解密存储层 ``*_encrypted`` 字段，还原插件可用的鉴权字典。"""
    if not isinstance(auth_config, dict):
        return {}

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            decoded: dict[str, Any] = {}
            for key, value in node.items():
                if key.endswith("_encrypted") and isinstance(value, str):
                    decoded[key[: -len("_encrypted")]] = decrypt_value(value) or ""
                else:
                    decoded[key] = _walk(value)
            return decoded
        if isinstance(node, list):
            return [_walk(item) for item in node]
        return node

    return _walk(auth_config)


def _auth_headers(auth: dict[str, Any]) -> tuple[dict[str, str], httpx.Auth | None]:
    headers: dict[str, str] = {}
    explicit = auth.get("headers")
    if isinstance(explicit, dict):
        headers.update({str(key): str(value) for key, value in explicit.items()})
    auth_type = str(auth.get("type") or "").lower()
    token = auth.get("token") or auth.get("bearer_token") or auth.get("access_token")
    if token and auth_type in {"", "bearer", "token"}:
        headers.setdefault("Authorization", f"Bearer {token}")
    basic = None
    username = auth.get("username")
    password = auth.get("password")
    if username and (auth_type in {"", "basic"}):
        basic = httpx.BasicAuth(str(username), str(password or ""))
    return headers, basic


def _write_secret(path: str, content: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


@contextlib.asynccontextmanager
async def managed_client(
    *,
    base_url: str,
    auth_config: dict[str, Any] | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT,
    verify_ssl: bool = True,
) -> AsyncIterator[httpx.AsyncClient]:
    """创建受监管的 httpx 客户端：SSRF 双检、禁重定向、强超时、可选 mTLS。

    插件必须使用该客户端，禁止自行创建 ``httpx.AsyncClient``。
    """
    assert_url_syntax(base_url, field="telemetry_provider.base_url")
    await assert_url_allowed(base_url, field="telemetry_provider.base_url")
    auth = decode_auth_config(auth_config)
    headers, basic_auth = _auth_headers(auth)
    timeout = httpx.Timeout(
        connect=min(10.0, timeout_seconds),
        read=timeout_seconds,
        write=timeout_seconds,
        pool=timeout_seconds,
    )
    verify: Any = verify_ssl
    temp_dir: str | None = None
    cert_path: str | None = None
    key_path: str | None = None
    ca_path: str | None = None
    try:
        cert = auth.get("client_cert") or auth.get("client_cert_pem")
        key = auth.get("client_key") or auth.get("client_key_pem")
        ca = auth.get("ca_cert") or auth.get("ca_cert_pem")
        if cert and key:
            try:
                temp_dir = tempfile.mkdtemp(prefix="agent_eval_telemetry_")
                cert_path = os.path.join(temp_dir, "client_cert.pem")
                key_path = os.path.join(temp_dir, "client_key.pem")
                _write_secret(cert_path, str(cert))
                _write_secret(key_path, str(key))
                if ca:
                    ca_path = os.path.join(temp_dir, "ca_cert.pem")
                    _write_secret(ca_path, str(ca))
                if ca_path:
                    verify = httpx.create_ssl_context(
                        verify=ssl.create_default_context(cafile=ca_path)
                    )
                else:
                    verify = httpx.create_ssl_context(verify=verify_ssl)
                verify.load_cert_chain(
                    cert_path, key_path, auth.get("key_password") or None
                )
            except (ssl.SSLError, OSError, ValueError) as exc:
                # P2-8：证书/私钥不可用属于永久配置错误，包装后由调度器直落 FAILED。
                raise TelemetryConfigError(
                    f"mTLS 证书配置无效: {type(exc).__name__}: {exc}"
                ) from exc
        client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers or None,
            auth=basic_auth,
            timeout=timeout,
            # AUDIT-010：与 TargetApiAdapter / Cypher 执行器同口径——禁止跟随重定向、
            # 忽略代理环境变量，并由 GuardedAsyncTransport 固定已校验 IP。
            # verify（含 mTLS SSLContext）/ limits 由传输层持有。
            **safe_client_kwargs(
                follow_redirects=False,
                trust_env=False,
                verify=verify,
                limits=httpx.Limits(
                    max_connections=max(
                        1, int(settings.telemetry_client_max_connections)
                    ),
                    max_keepalive_connections=min(
                        10, max(1, int(settings.telemetry_client_max_connections))
                    ),
                ),
            ),
        )
        try:
            yield client
        finally:
            await client.aclose()
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


async def read_bounded_response(response: httpx.Response) -> bytes:
    """按字节上限读取响应体，防止底座异常大报文撑爆内存。"""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ValueError(f"底座响应超过上限 {MAX_RESPONSE_BYTES} 字节")
        chunks.append(chunk)
    return b"".join(chunks)


__all__ = [
    "MAX_RESPONSE_BYTES",
    "decode_auth_config",
    "managed_client",
    "read_bounded_response",
]
