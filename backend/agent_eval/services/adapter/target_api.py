"""被测 Agent 系统接口适配器：请求渲染、Pre-Hook 鉴权、SSE/非流式、白盒提取。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import email.utils
import ipaddress
import json
import os
import shutil
import ssl
import tempfile
import time
import urllib.request
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from agent_eval.core.config import settings
from agent_eval.core.context import current_secret_values_var
from agent_eval.core.crypto import decrypt_value
from agent_eval.core.exceptions import TargetApiError
from agent_eval.core.logging import get_logger
from agent_eval.core.net_guard import (
    assert_relative_path,
    assert_url_allowed,
    assert_url_syntax,
    join_environment_url,
    safe_client_kwargs,
    same_origin,
)
from agent_eval.core.secret_masker import is_sensitive_key
from agent_eval.models.environment import Environment
from agent_eval.services.adapter.extraction import ExtractionContext, is_extraction_spec
from agent_eval.services.adapter.extractor import (
    DEFAULT_EXTRACTORS,
    extract_response,
    extract_value,
)
from agent_eval.services.adapter.renderer import (
    format_history,
    render_body_template,
    render_structure,
)
from agent_eval.services.adapter.sse import consume_sse
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.telemetry.secret_scope import collect_environment_secret_values
from agent_eval.services.templating.engine import evaluate_expression, render_text

logger = get_logger(__name__)

DEFAULT_BODY_TEMPLATE: dict[str, Any] = {
    "query": "{{query}}",
    "session_id": "{{session_id}}",
    "history": "{{history}}",
}


def _is_ip_literal(value: str) -> bool:
    """判断 host 是否为 IP 字面量（RFC 6265 禁止对 IP 设置 Domain 属性）。"""
    text = (value or "").strip().strip("[]")
    if not text:
        return False
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _domain_attribute_matches(host: str, domain: str) -> bool:
    """RFC 6265 domain-match：响应来源 host 必须与 Set-Cookie 的 Domain 合法匹配。

    * ``Domain=evil.com`` 来自 ``login.example.com`` → 不匹配，丢弃；
    * ``Domain=.example.com`` / ``Domain=example.com`` 来自 ``login.example.com`` → 接受；
    * 拒绝无点单标签域（如 ``Domain=com``）与 IP 字面量，避免跨站 Cookie 注入。
    """
    host = (host or "").strip().lower().rstrip(".")
    domain = (domain or "").strip().lower().lstrip(".").rstrip(".")
    if not host or not domain:
        return False
    if _is_ip_literal(host) or _is_ip_literal(domain):
        return False
    if "." not in domain:
        return False
    return host == domain or host.endswith(f".{domain}")


def _redact_url_for_log(url: str) -> str:
    """日志安全 URL：剥离 userinfo / query / fragment 后再按当前密钥集合脱敏（P3）。

    解析 Cookie Jar 失败的 URL 可能带查询凭据（如 ``?token=...``）或 userinfo；
    异常日志绝不能把其原文或 Exception traceback args 打入 stderr。
    """
    try:
        parts = urlsplit(str(url))
    except Exception:
        return "<invalid-url>"
    netloc = parts.hostname or ""
    try:
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
    except ValueError:
        netloc = parts.hostname or ""
    safe = parts._replace(netloc=netloc, query="", fragment="").geturl()
    return str(redact_secrets(safe, current_secret_values_var.get()))


@dataclass
class TargetResponse:
    """一次被测接口调用的标准化结果。"""

    final_answer: str
    latency_ms: float
    ttft_ms: float | None = None
    session_id: str | None = None
    intent: str | None = None
    generated_sql: str | None = None
    api_params: dict | None = None
    raw_db_data: Any = None
    tool_calls: list | None = None
    status_code: int | None = None
    request_payload: dict[str, Any] = field(default_factory=dict)
    response_payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class EnvContext:
    """执行期环境快照（已解密变量），避免在异步任务中持有 ORM 会话。"""

    id: int | None
    base_url: str
    health_path: str
    api_method: str
    api_path: str
    headers_template: dict[str, str] | None
    body_template: dict | str | None
    is_stream: bool
    extractors: dict[str, Any] | None
    pre_hook: dict | None
    timeout_seconds: float
    verify_ssl: bool
    # ---- ARCH-006：多步前置鉴权链 / 双向 Cookie / 外部底座绑定 ----
    pre_hooks: list[dict] | None = None
    cookies_template: dict[str, str] | None = None
    telemetry_provider_id: int | None = None
    telemetry_binding: dict | None = None
    variables: dict[str, str] = field(default_factory=dict)
    secret_keys: set[str] = field(default_factory=set)
    # P1-06：环境静态敏感字面量（模板头/Cookie/pre_hook/auth_config/telemetry_binding）。
    # 与 secret_keys 解出的运行期变量值合并后作为阶段 A 的脱敏全集。
    static_secret_values: set[str] = field(default_factory=set)
    session_mode: str = "SERVER_RETURNED"
    basic_username: str | None = None
    basic_password: str | None = None
    mtls_client_cert: str | None = None
    mtls_client_key: str | None = None
    mtls_key_password: str | None = None
    mtls_ca_cert: str | None = None
    code: str = ""
    name: str = ""

    @classmethod
    def from_orm(cls, env: Environment) -> EnvContext:
        variables: dict[str, str] = {}
        secret_keys: set[str] = set()
        for item in env.variables:
            variables[item.key] = decrypt_value(item.value_encrypted) or ""
            if item.is_secret:
                secret_keys.add(item.key)
        basic = env.basic_auth or {}
        mtls = env.mtls or {}
        # P1-06：生产路径与测试 fake_load 都走 from_orm，天然获得与阶段 B / 环境 API
        # 相同的完整静态敏感集合（headers_template / cookies_template / pre_hooks /
        # auth_config / telemetry_binding），避免只收集 is_secret 变量的旧缺口。
        try:
            static_secret_values = collect_environment_secret_values(env)
        except Exception:
            logger.warning(
                "环境静态敏感值收集失败 env=%s", getattr(env, "id", None), exc_info=True
            )
            static_secret_values = set()
        return cls(
            id=env.id,
            base_url=env.base_url.rstrip("/"),
            health_path=env.health_path or "/health",
            api_method=(env.api_method or "POST").upper(),
            api_path=env.api_path or "",
            headers_template=env.headers_template,
            body_template=env.body_template,
            is_stream=bool(env.is_stream),
            extractors=env.extractors or dict(DEFAULT_EXTRACTORS),
            pre_hook=env.pre_hook,
            pre_hooks=env.pre_hooks,
            cookies_template=env.cookies_template,
            telemetry_provider_id=env.telemetry_provider_id,
            telemetry_binding=env.telemetry_binding,
            timeout_seconds=env.timeout_seconds or 60.0,
            verify_ssl=env.verify_ssl,
            variables=variables,
            secret_keys=secret_keys,
            static_secret_values=static_secret_values,
            session_mode=env.session_mode or "SERVER_RETURNED",
            basic_username=(str(basic.get("username") or "") or None),
            basic_password=(decrypt_value(basic.get("password_encrypted")) or None),
            mtls_client_cert=(decrypt_value(mtls.get("client_cert_encrypted")) or None),
            mtls_client_key=(decrypt_value(mtls.get("client_key_encrypted")) or None),
            mtls_key_password=(decrypt_value(mtls.get("key_password_encrypted")) or None),
            mtls_ca_cert=(decrypt_value(mtls.get("ca_cert_encrypted")) or None),
            code=env.code or "",
            name=env.name or "",
        )

    @property
    def secret_values(self) -> set[str]:
        """阶段 A 脱敏全集：运行期 is_secret 变量值 + 静态模板/认证字面量（P1-06）。"""
        values = set(self.static_secret_values)
        values |= {
            self.variables[key]
            for key in self.secret_keys
            if self.variables.get(key)
        }
        return {item for item in values if item}

    @property
    def mtls_enabled(self) -> bool:
        """客户端证书与私钥齐备时才启用双向认证。"""
        return bool(self.mtls_client_cert and self.mtls_client_key)

    @property
    def chat_url(self) -> str:
        # P0-04：api_path 只能是相对路径，禁止借绝对 URL 覆盖 base_url 的域名
        return join_environment_url(self.base_url, self.api_path, field="api_path")


class TargetApiAdapter:
    """被测系统对话接口适配器，单次执行复用一个实例。"""

    def __init__(self, env: EnvContext):
        self.env = env
        # P0-04：构造即做同步快速校验（scheme / 嵌入凭据 / IP 字面量 / 相对路径），
        # 完整 DNS 校验在真正发起请求前由 ensure_target_allowed() 完成。
        assert_url_syntax(env.base_url, field="base_url")
        assert_relative_path(env.health_path, field="health_path")
        assert_relative_path(env.api_path, field="api_path")
        if isinstance(env.pre_hook, dict):
            assert_relative_path(env.pre_hook.get("path"), field="pre_hook.path")
        for index, step in enumerate(env.pre_hooks or []):
            if not isinstance(step, dict):
                continue
            assert_relative_path(
                step.get("path"), field=f"pre_hooks[{index}].path"
            )
            if step.get("base_url"):
                assert_url_syntax(
                    str(step["base_url"]), field=f"pre_hooks[{index}].base_url"
                )
        self._target_checked = False
        self._token_loaded = False
        self._hook_variables: dict[str, Any] = {}
        # ARCH-006 SEC-01：每条执行独占 CookieJar 与跨主机桥接池，绝不跨执行复用。
        self._cookies = httpx.Cookies()
        # 桥接 Cookie 保留属性（domain/path/secure/expires），避免跨主机误发（P2-21）。
        self._bridge_cookies: dict[str, dict[str, Any]] = {}
        self._token_lock = asyncio.Lock()
        self._client_lock = asyncio.Lock()
        self._mtls_dir: str | None = None
        self._mtls_files: tuple[str, str, str | None, str | None] | None = None
        # 多轮对话复用的 HTTP 客户端（懒加载）：避免每轮重新建立 TCP/TLS 连接。
        # 生命周期由 aclose() 收口，调用方在 finally 中与 close() 一起执行。
        self._shared_client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ #
    # HTTP 基础
    # ------------------------------------------------------------------ #
    def _prepare_mtls(self) -> tuple[str, str, str | None, str | None] | None:
        """把加密存储的 PEM 落为临时文件，供 httpx 建立 TLS 客户端证书链。

        Python 的 SSL 只接受文件路径，因此这里写入仅当前用户可读的临时目录，
        适配器生命周期结束后统一清理。
        """
        if not self.env.mtls_enabled:
            return None
        if self._mtls_files is not None:
            return self._mtls_files
        if self._mtls_dir is None:
            self._mtls_dir = tempfile.mkdtemp(prefix="agent_eval_mtls_")
        cert_path = os.path.join(self._mtls_dir, "client_cert.pem")
        key_path = os.path.join(self._mtls_dir, "client_key.pem")
        _write_secret(cert_path, self.env.mtls_client_cert or "")
        _write_secret(key_path, self.env.mtls_client_key or "")
        ca_path: str | None = None
        if self.env.mtls_ca_cert:
            ca_path = os.path.join(self._mtls_dir, "ca_cert.pem")
            _write_secret(ca_path, self.env.mtls_ca_cert)
        self._mtls_files = (cert_path, key_path, self.env.mtls_key_password, ca_path)
        return self._mtls_files

    def close(self) -> None:
        """清理 mTLS 临时证书文件。"""
        self._mtls_files = None
        if self._mtls_dir:
            shutil.rmtree(self._mtls_dir, ignore_errors=True)
            self._mtls_dir = None

    async def aclose(self) -> None:
        """关闭复用的 HTTP 连接池（与 close 分离：关闭客户端需要 async 上下文）。"""
        client, self._shared_client = self._shared_client, None
        if client is not None:
            await client.aclose()

    def _build_ssl_context(self, mtls: tuple[str, str, str | None, str | None]):
        """构建 TLS 上下文：加载客户端证书链，并按需替换服务端信任根。

        注意：httpx 0.28 同时传 ``verify=<字符串路径>`` 与 ``cert=`` 时，
        ``cert`` 会被静默忽略，因此这里统一用 SSLContext 显式配置。
        """
        cert_path, key_path, password, ca_path = mtls
        if ca_path:
            context = httpx.create_ssl_context(
                verify=ssl.create_default_context(cafile=ca_path)
            )
        else:
            context = httpx.create_ssl_context(verify=self.env.verify_ssl)
        try:
            context.load_cert_chain(cert_path, key_path, password or None)
        except (ssl.SSLError, OSError) as exc:
            raise TargetApiError(f"mTLS 客户端证书加载失败: {exc}") from exc
        return context

    def _client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(
            connect=min(15.0, self.env.timeout_seconds),
            read=self.env.timeout_seconds,
            write=self.env.timeout_seconds,
            pool=self.env.timeout_seconds,
        )
        verify: Any = self.env.verify_ssl
        mtls = self._prepare_mtls()
        if mtls:
            verify = self._build_ssl_context(mtls)
        return httpx.AsyncClient(
            timeout=timeout,
            # P1-01：直接传入底层 CookieJar 引用，避免 httpx.Cookies(Cookies) 复制导致
            # Client 与适配器持有不同 Jar 实例。
            cookies=self._cookies.jar,
            # P0-04：禁止自动跟随重定向，避免重定向把请求带到未校验的内网地址；
            # AUDIT-010：trust_env=False + GuardedAsyncTransport 把已校验 IP 固定到 TCP 连接
            # （两项均由 safe_client_kwargs 强制，这里显式写出以满足静态门禁扫描）。
            # P1 修复：verify / limits 必须交给 safe_client_kwargs 内置的传输层，
            # 否则 AsyncClient 在显式 transport 下会忽略 mTLS SSLContext 与 500 连接上限。
            **safe_client_kwargs(
                follow_redirects=False,
                trust_env=False,
                verify=verify,
                limits=httpx.Limits(
                    max_connections=500, max_keepalive_connections=100
                ),
            ),
        )

    async def ensure_target_allowed(self) -> None:
        """发起任何外发请求前完整校验目标主机（含 DNS 解析出的全部 IP）。

        AUDIT-010：不再永久缓存校验结果——每次调用都重新校验，实际 TCP 连接由
        ``GuardedAsyncTransport`` 绑定到本次已校验的 IP。
        """
        await assert_url_allowed(self.env.base_url, field="base_url")
        # 仅作诊断标记（最近一次校验是否通过），不再作为跳过校验的缓存开关。
        self._target_checked = True

    @contextlib.asynccontextmanager
    async def _reused_client(self) -> AsyncIterator[httpx.AsyncClient]:
        """多轮对话复用同一连接池：进入时懒加载，退出时不关闭。"""
        await self.ensure_target_allowed()
        async with self._client_lock:
            if self._shared_client is None:
                self._shared_client = self._client()
            client = self._shared_client
        yield client

    def _join_url(self, path: str | None, *, field: str = "path") -> str:
        return join_environment_url(self.env.base_url, path, field=field)

    async def health_check(self) -> tuple[bool, int | None, float | None, str]:
        # 校验失败直接抛出 SSRFBlockedError（422），而不是被下方兜底成「探活失败」
        await self.ensure_target_allowed()
        url = self._join_url(self.env.health_path, field="health_path")
        headers: dict[str, str] = {}
        auth_header = basic_auth_header(self.env.basic_username, self.env.basic_password)
        if auth_header:
            headers["Authorization"] = auth_header
        started = time.perf_counter()
        try:
            async with (
                self._client() as client,
                client.stream("GET", url, headers=headers or None) as response,
            ):
                await _read_bounded(response, _MAX_ERROR_SNIPPET_BYTES, truncate=True)
                status_code = response.status_code
            latency = round((time.perf_counter() - started) * 1000, 2)
            ok = status_code < 500
            return ok, status_code, latency, f"HTTP {status_code}"
        except Exception as exc:
            latency = round((time.perf_counter() - started) * 1000, 2)
            return False, None, latency, f"{type(exc).__name__}: {exc}"

    def _resolved_pre_hooks(self) -> list[dict[str, Any]]:
        """优先读取 ``pre_hooks``；为空时兼容包装存量单步 ``pre_hook``。"""
        hooks = self.env.pre_hooks
        if isinstance(hooks, list) and hooks:
            return [dict(item) for item in hooks if isinstance(item, dict)]
        hook = self.env.pre_hook
        if isinstance(hook, dict) and hook.get("enabled"):
            return [dict(hook)]
        return []

    @staticmethod
    def _normalize_extract_rules(step: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """把简写 / 完整 ExtractRule / 老 token_jsonpath 统一成规则字典。"""
        rules: dict[str, dict[str, Any]] = {}
        raw = step.get("extract") or {}
        if isinstance(raw, dict):
            for name, rule in raw.items():
                if hasattr(rule, "model_dump"):
                    rule = rule.model_dump()
                if isinstance(rule, dict):
                    rules[str(name)] = {
                        "source": str(rule.get("source") or "body").lower(),
                        "expr": str(rule.get("expr") or ""),
                        "required": bool(rule.get("required", True)),
                    }
                else:
                    rules[str(name)] = {
                        "source": "body",
                        "expr": str(rule or ""),
                        "required": True,
                    }
        if not rules and step.get("token_jsonpath"):
            rules[str(step.get("token_var") or "auth_token")] = {
                "source": "body",
                "expr": str(step.get("token_jsonpath")),
                "required": True,
            }
        return rules

    @staticmethod
    def _scalar_text(value: Any) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, (int, float, bool)):
            return str(value)
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    @staticmethod
    def _extract_rule_value(
        rule: dict[str, Any],
        payload: Any,
        response: httpx.Response,
        bridge: dict[str, str],
    ) -> Any:
        source = str(rule.get("source") or "body").lower()
        expr = str(rule.get("expr") or "")
        if source == "header":
            return response.headers.get(expr)
        if source == "cookie":
            return response.cookies.get(expr) or bridge.get(expr)
        return extract_value(payload, expr)

    async def _run_pre_hook_step(
        self,
        client: httpx.AsyncClient,
        step: dict[str, Any],
        variables: dict[str, Any],
        *,
        index: int,
    ) -> None:
        """执行单个前置步骤：SSRF 双检 → 全量渲染 → 请求 → 三元提取 + Cookie 接管。"""
        step_id = str(step.get("step_id") or f"step_{index}")
        base_url = str(step.get("base_url") or self.env.base_url)
        assert_url_syntax(base_url, field=f"pre_hooks[{step_id}].base_url")
        await assert_url_allowed(base_url, field=f"pre_hooks[{step_id}].base_url")

        missing: list[str] = []
        errors: list[str] = []
        raw_path = str(step.get("path") or "/")
        rendered_path, path_missing = render_text(raw_path, variables, errors)
        missing.extend(path_missing)
        assert_relative_path(rendered_path, field=f"pre_hooks[{step_id}].path")
        url = join_environment_url(
            base_url.rstrip("/"), rendered_path, field=f"pre_hooks[{step_id}].path"
        )
        method = str(step.get("method") or "POST").upper()
        headers = render_structure(
            step.get("headers") or {}, variables, missing, errors
        )
        cookies = render_structure(step.get("cookies") or {}, variables, missing, errors)
        body = render_structure(step.get("body"), variables, missing, errors)
        if errors:
            raise TargetApiError(
                f"前置步骤 {step_id} 模板表达式错误: " + "; ".join(dict.fromkeys(errors))
            )
        if missing:
            raise TargetApiError(
                f"前置步骤 {step_id} 变量缺失: " + ", ".join(dict.fromkeys(missing))
            )
        final_headers = {str(k): str(v) for k, v in (headers or {}).items()}
        # AUDIT-017：环境级 Basic 凭据只发给与环境 base_url 同源的前置步骤（或步骤显式
        # 声明 use_env_basic=true）；跨源第三方 pre_hooks[].base_url 默认不携带环境密码。
        inject_env_basic = bool(step.get("use_env_basic")) or same_origin(
            base_url, self.env.base_url
        )
        auth_header = (
            basic_auth_header(self.env.basic_username, self.env.basic_password)
            if inject_env_basic
            else None
        )
        if auth_header and not any(
            key.lower() == "authorization" for key in final_headers
        ):
            final_headers["Authorization"] = auth_header
        explicit_cookies = {
            str(key): str(value)
            for key, value in (cookies or {}).items()
            if value not in (None, "")
        }
        # P1-1：显式合成唯一 Cookie 头（Jar → 桥接 → 步级 → headers 显式），
        # 不再同时向 httpx 传入 Jar 与请求级 cookies 造成同名重复头。
        explicit_header = self._extract_explicit_cookie_header(final_headers)
        cookie_header = self._build_cookie_header(
            url, explicit_cookies, explicit_header
        )
        if cookie_header:
            final_headers["Cookie"] = cookie_header
        request_kwargs: dict[str, Any] = {
            "headers": final_headers or None,
        }
        if method in {"GET", "DELETE"}:
            request_kwargs["params"] = body if isinstance(body, dict) else None
        else:
            request_kwargs["json"] = body
        try:
            # AUDIT-016：与主对话一致改用流式读取——非流式 ``client.request()`` 在返回前
            # 已把整个响应体读进内存，20MB 上限形同虚设；流式下正常分支与错误分支
            # 都走 ``_read_bounded`` 有界读取，超大响应在累计超限时立即中断而非 OOM。
            async with client.stream(method, url, **request_kwargs) as response:
                status_code = response.status_code
                if status_code >= 400:
                    snippet = await _read_bounded(
                        response, _MAX_ERROR_SNIPPET_BYTES, truncate=True
                    )
                    raise TargetApiError(
                        f"前置步骤 {step_id} 失败 HTTP {status_code}: "
                        f"{snippet.decode('utf-8', 'ignore')[:300]}",
                        retryable=is_retryable_status(status_code),
                    )
                try:
                    raw_body = await _read_bounded(response, _MAX_RESPONSE_BYTES)
                except TargetApiError as exc:
                    raise TargetApiError(
                        f"前置步骤 {step_id} 响应体超过上限（>"
                        f"{_MAX_RESPONSE_BYTES // (1024 * 1024)} MB），已流式早停",
                        retryable=False,
                    ) from exc
        except httpx.HTTPError as exc:
            raise TargetApiError(
                f"前置步骤 {step_id} 调用失败: {exc}", retryable=True
            ) from exc
        try:
            payload: Any = json.loads(raw_body) if raw_body else None
        except ValueError:
            payload = None

        rules = self._normalize_extract_rules(step)
        missing_required: list[str] = []
        for name, rule in rules.items():
            value = self._extract_rule_value(
                rule, payload, response, self._bridge_values_for(url)
            )
            if value in (None, ""):
                if rule.get("required", True):
                    missing_required.append(name)
                continue
            self._hook_variables[name] = self._scalar_text(value)
        if missing_required:
            raise TargetApiError(
                f"前置步骤 {step_id} 未提取到字段: {', '.join(missing_required)}，"
                "请检查 extract 配置"
            )
        # 服务端下发的 Set-Cookie 进入本执行独占 Jar；跨域桥接池同步接管，
        # 以便后续不同域名的网关也能携带本执行登录态（绝不写回全局/Redis）。
        if bool(step.get("forward_cookies_across_hosts", True)):
            self._sync_bridge_cookies(response)

    def _compose_variables(
        self,
        *,
        extra_variables: dict[str, Any] | None = None,
        history: list[dict[str, str]] | None = None,
        turn_no: int = 1,
        runtime_core: dict[str, Any] | None = None,
        runtime_defaults: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按固定优先级重建变量（R1-A23 / R1-A24 / P2-09）。

        优先级（低 → 高）：扩展运行时默认 < 环境变量池 < 前置提取变量
        < 用例 request_variables < 核心运行时（query/session_id/history/turn/timestamp）。
        ``runtime_defaults`` 由入口一次性生成并在整条 pre_hooks 流水线复用，
        确保多步鉴权与主请求共享同一 request_id / 时间戳。
        """
        if runtime_defaults is None:
            runtime_defaults = {
                "timestamp_iso": now_iso(),
                **build_runtime_extra_variables(
                    env=self.env, history=history or [], turn=turn_no
                ),
            }
        variables: dict[str, Any] = dict(runtime_defaults)
        variables.update(self.env.variables)
        variables.update(self._hook_variables)
        variables.update(extra_variables or {})
        variables.setdefault("request_variables", dict(extra_variables or {}))
        if runtime_core:
            variables.update(runtime_core)
        return variables

    async def _ensure_token(
        self,
        client: httpx.AsyncClient,
        extra_variables: dict[str, Any] | None = None,
        *,
        history: list[dict[str, str]] | None = None,
        turn_no: int = 1,
        runtime_core: dict[str, Any] | None = None,
        runtime_defaults: dict[str, Any] | None = None,
    ) -> None:
        """执行有序前置鉴权流水线（每条执行一次，单执行内多轮粘性复用）。

        仅在完整成功后才置 ``_token_loaded = True``，避免瞬时网络/5xx 失败
        永久毒化同实例后续调用；提取变量写入适配器实例字段，绝不跨执行共享。
        R1-A23：每步结束按固定优先级重建变量，确保用例 extra_variables 始终高于
        前序 hook 提取变量，后续 hook 覆盖更早 hook，核心运行时变量始终最高。
        P2-09：runtime_defaults 在入口只生成一次，多步 pre_hooks 共享 request_id/时间戳。
        """
        if self._token_loaded:
            return
        async with self._token_lock:
            if self._token_loaded:
                return
            steps = self._resolved_pre_hooks()
            if not steps:
                self._token_loaded = True
                return
            if runtime_defaults is None:
                runtime_defaults = {
                    "timestamp_iso": now_iso(),
                    **build_runtime_extra_variables(
                        env=self.env, history=history or [], turn=turn_no
                    ),
                }
            variables = self._compose_variables(
                extra_variables=extra_variables,
                history=history,
                turn_no=turn_no,
                runtime_core=runtime_core,
                runtime_defaults=runtime_defaults,
            )
            for index, step in enumerate(steps, start=1):
                if not bool(step.get("enabled", True)):
                    continue
                skip_if = step.get("skip_if")
                if skip_if:
                    condition = evaluate_expression(str(skip_if), variables)
                    if bool(condition):
                        logger.info(
                            "前置步骤 %s 命中 skip_if，已安全跳过",
                            step.get("step_id") or index,
                        )
                        continue
                await self._run_pre_hook_step(
                    client, step, variables, index=index
                )
                variables = self._compose_variables(
                    extra_variables=extra_variables,
                    history=history,
                    turn_no=turn_no,
                    runtime_core=runtime_core,
                    runtime_defaults=runtime_defaults,
                )
            self._token_loaded = True

    def _main_request_cookies(
        self,
        variables: dict[str, Any],
        missing: list[str] | None = None,
        errors: list[str] | None = None,
    ) -> dict[str, str]:
        """主对话显式 Cookie（``cookies_template``）；桥接池在合成头时按 URL 过滤。

        AUDIT-050：与 ``headers_template`` / ``body_template`` 同口径收集 ``missing`` /
        ``errors``——缺失变量或表达式错误时由调用方严格报错，而不是把原始
        ``{{var}}`` 当作 Cookie 值静默发出。
        """
        explicit: dict[str, str] = {}
        if isinstance(self.env.cookies_template, dict):
            # 注意：必须传入调用方传入的同一个列表（空列表为假值，不能用 ``or`` 兜底），
            # 否则收集结果会写到临时列表而丢失。
            rendered = render_structure(
                self.env.cookies_template,
                variables,
                [] if missing is None else missing,
                [] if errors is None else errors,
            )
            explicit = {
                str(key): str(value)
                for key, value in (rendered or {}).items()
                if value not in (None, "")
            }
        return explicit

    @property
    def _forward_cookies_across_hosts(self) -> bool:
        """主对话 Set-Cookie 桥接开关。

        P2-21：前置步骤的 ``forward_cookies_across_hosts`` 已在各步独立生效；
        主对话不应因某一步关闭而被整体禁用——只要存在任一步允许桥接即可，
        完全没有前置步骤时保持默认可桥接。
        """
        steps = self._resolved_pre_hooks()
        if not steps:
            return True
        return any(bool(step.get("forward_cookies_across_hosts", True)) for step in steps)

    def _jar_cookies_for(self, url: str) -> dict[str, str]:
        """按目标 URL 用标准 CookieJar 策略筛出本执行 Jar 中 eligible 的 Cookie。

        ``httpx`` 在同时传入 ``cookies=`` 时会把请求级 Cookie 与 Client Jar 简单
        合并，导致同名 Cookie 出现 ``SID=old; SID=new`` 重复头（P1-1）。改为在
        发请求前显式合成唯一的 ``Cookie`` 头，并以 ``cookies=None`` 发包。
        """
        try:
            jar = (
                self._shared_client.cookies.jar
                if self._shared_client is not None
                else self._cookies.jar
            )
            request = urllib.request.Request(url)
            jar.add_cookie_header(request)
            raw = request.get_header("Cookie")
        except Exception:
            # URL 异常时退化为不携带 Jar，避免拖垮正常请求（URL 已由网关卡校验）。
            # P3：URL 查询凭据 / userinfo 与 Exception traceback args 不得进入日志。
            logger.warning(
                "按 URL 解析 Cookie Jar 失败 url=%s", _redact_url_for_log(url)
            )
            return {}
        return _parse_cookie_header(raw)

    def _jar_cookie_values(self) -> set[str]:
        """本执行 CookieJar 中全部真实值（P2-16：forward=false 时仅 Jar 仍有凭据）。"""
        try:
            jar = (
                self._shared_client.cookies.jar
                if self._shared_client is not None
                else self._cookies.jar
            )
            return {
                str(cookie.value)
                for cookie in jar
                if getattr(cookie, "value", None) not in (None, "")
            }
        except Exception:
            return set()

    def _all_bridge_values(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for name, entry in self._bridge_cookies.items():
            if not isinstance(entry, dict):
                continue
            value = entry.get("value")
            if value not in (None, ""):
                values[str(name)] = str(value)
        return values

    def _bridge_values_for(self, url: str | None = None) -> dict[str, str]:
        """返回可发送给目标 URL 的桥接 Cookie（校验 Domain/Path/Secure/Expires）。"""
        values: dict[str, str] = {}
        now_utc = datetime.now(UTC)
        for name, entry in self._bridge_cookies.items():
            if not isinstance(entry, dict):
                continue
            value = entry.get("value")
            if value in (None, ""):
                continue
            expires = entry.get("expires")
            if isinstance(expires, datetime) and expires <= now_utc:
                continue
            if url is not None and not self._bridge_cookie_matches(url, entry):
                continue
            values[str(name)] = str(value)
        return values

    @staticmethod
    def _default_cookie_path(url_path: str) -> str:
        """RFC 6265 default-path：请求路径去掉最后一段。"""
        if not url_path or not url_path.startswith("/"):
            return "/"
        if url_path.count("/") <= 1:
            return "/"
        return url_path.rsplit("/", 1)[0] or "/"

    @staticmethod
    def _bridge_cookie_matches(url: str, entry: dict[str, Any]) -> bool:
        try:
            parsed = urlsplit(url)
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        domain = str(entry.get("domain") or "").lower().lstrip(".")
        if domain:
            if host != domain and not host.endswith(f".{domain}"):
                return False
        else:
            origin_host = str(entry.get("host") or "").lower()
            if origin_host and host != origin_host:
                return False
        if entry.get("secure") and parsed.scheme.lower() not in {"https", "wss"}:
            return False
        request_path = parsed.path or "/"
        cookie_path = str(entry.get("path") or "/")
        if not cookie_path.startswith("/"):
            cookie_path = "/"
        if request_path != cookie_path:
            if not request_path.startswith(cookie_path):
                return False
            if (
                not cookie_path.endswith("/")
                and (
                    len(request_path) <= len(cookie_path)
                    or request_path[len(cookie_path)] != "/"
                )
            ):
                return False
        return True

    def _build_cookie_header(
        self,
        url: str,
        explicit_cookies: dict[str, str] | None = None,
        explicit_header: str | None = None,
    ) -> str:
        """合成唯一 Cookie 头：Jar → 桥接池 → 步级/模板 → headers 显式 Cookie。

        覆盖优先级（低→高）：域名匹配的 Jar → 跨主机桥接 → 当步 ``cookies`` /
        ``cookies_template`` → 用户在 headers 中显式写的 ``Cookie``。同名 Cookie
        只保留最高优先级的一个值，绝不产生重复头。
        """
        merged = self._jar_cookies_for(url)
        merged.update(self._bridge_values_for(url))
        for key, value in (explicit_cookies or {}).items():
            if value not in (None, ""):
                merged[str(key)] = str(value)
        merged.update(_parse_cookie_header(explicit_header))
        return _join_cookie_header(merged)

    @staticmethod
    def _extract_explicit_cookie_header(headers: dict[str, str]) -> str | None:
        """从渲染后的 headers 中摘出全部用户显式 Cookie 头（不区分大小写）。"""
        parts: list[str] = []
        for key in list(headers):
            if str(key).lower() == "cookie":
                val = headers.pop(key)
                if val not in (None, ""):
                    parts.append(str(val))
        return "; ".join(parts) if parts else None

    @classmethod
    def _parse_set_cookie(
        cls,
        raw: str,
        origin_host: str,
        origin_path: str,
    ) -> tuple[str, dict[str, Any], bool] | None:
        """解析单条 Set-Cookie，保留 Domain/Path/Secure/Expires/Max-Age 语义。"""
        first, _, attrs_raw = raw.partition(";")
        name, sep, value = first.partition("=")
        key = name.strip()
        if not sep or not key:
            return None
        value = value.strip()
        attrs: dict[str, str] = {}
        for part in attrs_raw.split(";"):
            attr_key, _, attr_value = part.partition("=")
            attr_key = attr_key.strip().lower()
            if attr_key:
                attrs[attr_key] = attr_value.strip()

        now_utc = datetime.now(UTC)
        expires: datetime | None = None
        delete = value == ""
        max_age_raw = attrs.get("max-age")
        if max_age_raw is not None:
            try:
                max_age = int(max_age_raw)
            except (TypeError, ValueError):
                max_age = 0
            if max_age <= 0:
                delete = True
            else:
                # P3：超大 Max-Age 的 timedelta 会抛 OverflowError/ValueError；
                # 安全封顶到可表示的最大时间，绝不因单条 Cookie 中断整次执行。
                try:
                    expires = now_utc + timedelta(seconds=max_age)
                except (OverflowError, ValueError):
                    expires = datetime.max.replace(tzinfo=UTC)
        elif attrs.get("expires"):
            try:
                parsed_expiry = email.utils.parsedate_to_datetime(attrs["expires"])
            except (TypeError, ValueError, OverflowError):
                parsed_expiry = None
            if parsed_expiry is not None:
                if parsed_expiry.tzinfo is None:
                    parsed_expiry = parsed_expiry.replace(tzinfo=UTC)
                expires = parsed_expiry.astimezone(UTC)
                if expires <= now_utc:
                    delete = True

        domain_attr = attrs.get("domain")
        # P3：Domain 必须与响应来源 host 合法 domain-match，拒绝跨站恶意 Cookie。
        domain: str | None = None
        if domain_attr:
            candidate = domain_attr.strip().lower().lstrip(".").rstrip(".")
            if not _domain_attribute_matches(origin_host, candidate):
                logger.warning(
                    "丢弃跨站 Set-Cookie（Domain 与来源不匹配） host=%s domain=%s",
                    origin_host,
                    candidate,
                )
                return None
            domain = candidate or None
        path_attr = attrs.get("path")
        cookie_path = (
            path_attr
            if isinstance(path_attr, str) and path_attr.startswith("/")
            else cls._default_cookie_path(origin_path)
        )
        entry = {
            "value": value,
            "host": origin_host,
            "domain": domain,
            "path": cookie_path,
            "secure": "secure" in attrs,
            "expires": expires,
        }
        return key, entry, delete

    def _sync_bridge_cookies(self, response: httpx.Response) -> None:
        """同步响应 Set-Cookie 到本执行跨主机桥接池，保留 Cookie 属性（P2-21）。"""
        request = getattr(response, "request", None)
        request_url = str(getattr(request, "url", "") or "")
        origin = urlsplit(request_url) if request_url else None
        origin_host = (origin.hostname or "").lower() if origin else ""
        origin_path = (origin.path or "/") if origin else "/"

        if hasattr(response, "headers"):
            deleted_keys: set[str] = set()
            for raw in response.headers.get_list("set-cookie"):
                parsed = self._parse_set_cookie(raw, origin_host, origin_path)
                if parsed is None:
                    continue
                key, entry, delete = parsed
                if delete:
                    deleted_keys.add(key)
                    self._bridge_cookies.pop(key, None)
                else:
                    self._bridge_cookies[key] = entry
        else:
            deleted_keys = set()
        for name, value in (response.cookies or {}).items():
            key = str(name)
            if key in deleted_keys:
                continue
            if value in (None, ""):
                self._bridge_cookies.pop(key, None)
                continue
            existing = self._bridge_cookies.get(key)
            if isinstance(existing, dict) and existing.get("value") not in (None, ""):
                # Header 已解析出完整属性时只刷新值，避免 response.cookies 丢失 Domain/Path。
                existing["value"] = str(value)
                continue
            self._bridge_cookies[key] = {
                "value": str(value),
                "host": origin_host,
                "domain": None,
                "path": self._default_cookie_path(origin_path),
                "secure": bool(
                    origin is not None and origin.scheme.lower() in {"https", "wss"}
                ),
                "expires": None,
            }

    def _absorb_chat_cookies(self, response: httpx.Response) -> None:
        """主对话响应的 Set-Cookie 同步刷新本执行跨主机桥接池（P1-1）。

        单执行 Jar 已由 httpx 按域名接管；这里只补齐「主对话域下发、
        后续轮次或网关需要复用」的桥接值，绝不写入全局/Redis。
        """
        if not self._forward_cookies_across_hosts:
            return
        self._sync_bridge_cookies(response)

    @property
    def hook_variables(self) -> dict[str, Any]:
        """本执行前置提取变量快照（仅用于遥测上下文，不跨执行共享）。"""
        return dict(self._hook_variables)

    @property
    def sensitive_values(self) -> set[str]:
        """本执行提取/桥接/Jar 内的敏感值，供调试代理、Trace 与 SSE 脱敏（P2-16）。"""
        values = set(self._all_bridge_values().values())
        # P2-16：forward_cookies_across_hosts=False 时登录 Cookie 只落在 Jar，
        # 也必须纳入脱敏集合，否则响应回显会明文进入 Trace / 调试响应。
        values |= self._jar_cookie_values()
        for name, item in self._hook_variables.items():
            if item in (None, ""):
                continue
            normalized = str(name).lower()
            if is_sensitive_key(name) or normalized.endswith(("ticket", "_cookie")):
                values.add(str(item))
        return values

    def _redacted_payload(self, value: Any) -> Any:
        """入 Trace 前用本执行提取出的敏感变量再做一次兜底脱敏。

        仅脱敏键名命中 token / cookie / ticket 等敏感标记的提取值，
        ``conversation_id`` 这类非敏感业务标识保持可读，避免 Trace 失效。
        """
        secrets: set[str] = set()
        for name, item in self._hook_variables.items():
            if item in (None, ""):
                continue
            normalized = str(name).lower()
            if is_sensitive_key(name) or normalized.endswith(("ticket", "_cookie")):
                secrets.add(str(item))
        # 跨主机桥接 Cookie（含主对话响应的 Set-Cookie）与 Jar-only Cookie
        # 同属会话凭据，兜底脱敏（P2-16）。
        secrets.update(self._all_bridge_values().values())
        secrets |= self._jar_cookie_values()
        return redact_secrets(value, secrets)


    # ------------------------------------------------------------------ #
    # 对话调用
    # ------------------------------------------------------------------ #
    async def chat(
        self,
        query: str,
        session_id: str | None = None,
        history: list[dict[str, str]] | None = None,
        extra_variables: dict[str, Any] | None = None,
    ) -> TargetResponse:
        history = history or []
        # R1-A24：先构造含 query/session_id/history/turn 的完整运行时变量再执行
        # pre_hooks，使前置步骤模板可安全引用核心变量；首轮 session_id 保持空串语义。
        # P2-09：runtime_defaults 在单次 chat() 入口一次性生成，所有 pre_hooks 步骤
        # 与主请求共享同一 request_id / timestamp_s/ms/date/datetime。
        turn_no = len(history) // 2 + 1
        runtime_defaults: dict[str, Any] = {
            "timestamp_iso": now_iso(),
            **build_runtime_extra_variables(
                env=self.env, history=history, turn=turn_no
            ),
        }
        runtime_core: dict[str, Any] = {
            "query": query,
            "session_id": session_id or "",
            "history": format_history(history, style="messages"),
            "history_text": format_history(history, style="text"),
            "turn": turn_no,
            "timestamp_iso": runtime_defaults["timestamp_iso"],
        }
        async with self._reused_client() as client:
            await self._ensure_token(
                client,
                extra_variables,
                history=history,
                turn_no=turn_no,
                runtime_core=runtime_core,
                runtime_defaults=runtime_defaults,
            )
            # 变量合并优先级：核心运行时 > 用例级 > 前置钩子提取 > 环境变量池 > 扩展运行时默认
            variables = self._compose_variables(
                extra_variables=extra_variables,
                history=history,
                turn_no=turn_no,
                runtime_core=runtime_core,
                runtime_defaults=runtime_defaults,
            )
            header_missing: list[str] = []
            header_errors: list[str] = []
            headers = render_structure(
                self.env.headers_template or {}, variables, header_missing, header_errors
            )
            missing: list[str] = list(header_missing)
            errors: list[str] = list(header_errors)
            body = render_body_template(
                self.env.body_template or dict(DEFAULT_BODY_TEMPLATE), variables, missing, errors
            )
            # AUDIT-050：cookies_template 与 headers / body 同口径收集 missing / errors。
            request_cookies = self._main_request_cookies(variables, missing, errors)
            if errors:
                unique_errors = list(dict.fromkeys(errors))
                raise TargetApiError("请求模板表达式错误: " + "; ".join(unique_errors))
            if missing:
                unique = list(dict.fromkeys(missing))
                raise TargetApiError(f"请求模板变量缺失: {', '.join(unique)}")

            final_headers: dict[str, str] = {"Content-Type": "application/json"}
            final_headers.update({str(k): str(v) for k, v in (headers or {}).items()})
            if self.env.is_stream:
                final_headers.setdefault("Accept", "text/event-stream")
            auth_header = basic_auth_header(self.env.basic_username, self.env.basic_password)
            if auth_header and not any(
                key.lower() == "authorization" for key in final_headers
            ):
                final_headers["Authorization"] = auth_header

            request_payload: dict[str, Any] = {
                "method": self.env.api_method,
                "url": self.env.chat_url,
                "headers": _sanitize_headers(final_headers),
                "body": body,
            }
            # 主对话 Cookie：本执行 Jar 同域 Cookie → 跨主机桥接 → 显式 cookies_template，
            # 由 _build_cookie_header 按名去重后写入唯一 Cookie 头（P1-1）。
            request_cookies = self._main_request_cookies(variables)
            explicit_header = self._extract_explicit_cookie_header(final_headers)
            cookie_header = self._build_cookie_header(
                self.env.chat_url, request_cookies, explicit_header
            )
            if cookie_header:
                final_headers["Cookie"] = cookie_header
            started = time.perf_counter()
            try:
                stream_kwargs: dict[str, Any] = (
                    {"params": body}
                    if self.env.api_method == "GET"
                    else {"json": body}
                )
                # 统一使用 client.stream() 避免 SSE 响应被整包缓冲导致 TTFT 等于总耗时
                async with client.stream(
                    self.env.api_method,
                    self.env.chat_url,
                    headers=final_headers,
                    **stream_kwargs,
                ) as response:
                    if response.status_code >= 400:
                        text = await _read_bounded(
                            response, _MAX_ERROR_SNIPPET_BYTES, truncate=True
                        )
                        raise TargetApiError(
                            f"被测接口返回 HTTP {response.status_code}: "
                            f"{text.decode('utf-8', 'ignore')[:300]}",
                            retryable=is_retryable_status(response.status_code),
                        )
                    # P1-1：主对话 Set-Cookie 刷新本执行桥接池，供后续轮次/网关复用。
                    self._absorb_chat_cookies(response)
                    content_type = response.headers.get("content-type", "")
                    if self.env.is_stream or "text/event-stream" in content_type:
                        total_stream_timeout = max(
                            float(self.env.timeout_seconds or settings.http_timeout_seconds) * 4.0,
                            180.0,
                        )
                        try:
                            async with asyncio.timeout(total_stream_timeout):
                                sse_result = await consume_sse(
                                    response, started, extractors=self.env.extractors
                                )
                        except TimeoutError:
                            raise TargetApiError(
                                f"SSE 流式响应总耗时超过上限 ({int(total_stream_timeout)}s)",
                                retryable=True,
                            ) from None
                        latency = round((time.perf_counter() - started) * 1000, 2)
                        if sse_result.malformed_frames > 0:
                            raise TargetApiError(
                                "SSE 响应解析失败：检测到 "
                                f"{sse_result.malformed_frames} 个畸形或截断的 JSON 数据帧",
                                retryable=True,
                            )
                        if not sse_result.frames and not sse_result.content:
                            raise TargetApiError(
                                f"SSE 响应为空：status={response.status_code}，未解析到任何数据帧",
                                retryable=True,
                            )
                        extraction_context = ExtractionContext(
                            payload=sse_result.merged_metadata,
                            frames=sse_result.frames,
                            content=sse_result.content,
                            pre_aggregated=sse_result.pre_aggregated,
                            total_frames=sse_result.total_frames,
                            streaming=True,
                        )
                        # R2 FINAL-23：大报文的 JSONPath 提取卸载到线程池，超大报文直接回退聚合文本
                        final_answer, extracted, extraction_trace = await extract_response(
                            extraction_context, self.env.extractors
                        )
                        return TargetResponse(
                            final_answer=final_answer or "",
                            latency_ms=latency,
                            ttft_ms=sse_result.ttft_ms
                            if sse_result.ttft_ms is not None
                            else latency,
                            session_id=extracted.get("session_id") or session_id,
                            intent=extracted.get("intent"),
                            generated_sql=extracted.get("generated_sql"),
                            api_params=extracted.get("api_params"),
                            raw_db_data=extracted.get("raw_db_data"),
                            tool_calls=extracted.get("tool_calls"),
                            status_code=response.status_code,
                            request_payload=self._redacted_payload(request_payload),
                            response_payload=self._redacted_payload({
                                "mode": "sse",
                                "status_code": response.status_code,
                                "headers": _sanitize_headers(dict(response.headers)),
                                "frame_count": len(sse_result.frames),
                                "metadata": sse_result.merged_metadata,
                                "frames": sse_result.frames[-50:],
                                "content": sse_result.content,
                                "extraction": extraction_trace or None,
                            }),
                        )
                    text = await _read_bounded(response, _MAX_RESPONSE_BYTES)
                    latency = round((time.perf_counter() - started) * 1000, 2)
                    if not text.strip():
                        raise TargetApiError(
                            f"被测接口返回空响应：status={response.status_code}，响应体为空",
                            retryable=True,
                        )
                    try:
                        payload = json.loads(text)
                    except ValueError:
                        decoded = text.decode("utf-8", "ignore")
                        if decoded.lstrip().lower().startswith(("<!doctype", "<html")):
                            raise TargetApiError(
                                f"被测接口返回 HTML 错误页（HTTP {response.status_code}），"
                                "通常是网关或上游服务异常",
                                retryable=True,
                            ) from None
                        payload = {"content": decoded}
                    final_answer, extracted, extraction_trace = await extract_response(
                        payload, self.env.extractors
                    )
                    answer_spec = (self.env.extractors or {}).get("final_answer")
                    allow_content_fallback = not (
                        is_extraction_spec(answer_spec)
                        and answer_spec.get("fallback_content") is False
                    )
                    if not final_answer and allow_content_fallback and isinstance(payload, dict):
                        final_answer = str(payload.get("content") or "")
                    return TargetResponse(
                        final_answer=final_answer or "",
                        latency_ms=latency,
                        ttft_ms=latency,
                        session_id=extracted.get("session_id") or session_id,
                        intent=extracted.get("intent"),
                        generated_sql=extracted.get("generated_sql"),
                        api_params=extracted.get("api_params"),
                        raw_db_data=extracted.get("raw_db_data"),
                        tool_calls=extracted.get("tool_calls"),
                        status_code=response.status_code,
                        request_payload=self._redacted_payload(request_payload),
                        response_payload=self._redacted_payload({
                            "mode": "json",
                            "status_code": response.status_code,
                            "headers": _sanitize_headers(dict(response.headers)),
                            "body": payload,
                            "extraction": extraction_trace or None,
                        }),
                    )
            except httpx.TimeoutException as exc:
                raise TargetApiError(
                    f"被测接口超时（{self.env.timeout_seconds}s）", retryable=True
                ) from exc
            except httpx.HTTPError as exc:
                raise TargetApiError(f"被测接口网络异常: {exc}", retryable=True) from exc


def _write_secret(path: str, content: str) -> None:
    """以 0600 权限写入敏感文件（Windows 上等价权限由 ACL 继承，尽力而为）。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def is_retryable_status(status_code: int) -> bool:
    """HTTP 状态码是否属于环境类、可重试的故障。"""
    return status_code == 429 or status_code >= 500


def basic_auth_header(username: str | None, password: str | None) -> str | None:
    """生成 Basic 鉴权请求头：base64(账号:密码)。"""
    if not username:
        return None
    raw = f"{username}:{password or ''}".encode()
    return "Basic " + base64.b64encode(raw).decode("ascii")


_MAX_RESPONSE_BYTES = 20 * 1024 * 1024  # 20 MB 单次响应上限，防止异常大报文 OOM
_MAX_ERROR_SNIPPET_BYTES = 64 * 1024


def _parse_cookie_header(raw: str | None) -> dict[str, str]:
    """解析标准 ``Cookie`` 头为有序字典（同名后者覆盖前者）。"""
    cookies: dict[str, str] = {}
    for part in (raw or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip():
            cookies[name.strip()] = value.strip()
    return cookies


def _join_cookie_header(cookies: dict[str, str]) -> str:
    """把去重后的 Cookie 字典拼成唯一请求头值。"""
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


async def _read_bounded(response: httpx.Response, max_bytes: int, *, truncate: bool = False) -> bytes:
    """按字节上限流式读取响应体，防止畸形或超大报文撑爆内存。"""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - total
        if len(chunk) > remaining:
            if truncate:
                chunks.append(chunk[: max(0, remaining)])
                break
            raise TargetApiError(
                f"被测接口响应体超过上限（>{max_bytes // (1024 * 1024)} MB）",
                retryable=False,
            )
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _sanitize_headers(headers: dict[str, str]) -> dict[str, str]:
    """记录原始报文时对敏感头做掩码（请求头 / 响应头共用）。

    AUDIT-049：在固定白名单之外复用统一脱敏器的 ``is_sensitive_key``，覆盖
    ``X-Auth-Token`` / ``Api-Key`` / ``X-Goog-Api-Key`` / ``X-Signature`` 等常见
    变体，避免目标响应头里新签发的令牌明文写入 ``.json.zst``。
    """
    sensitive = {"authorization", "cookie", "x-api-key", "token", "x-token", "set-cookie"}
    return {
        key: ("***" if key.lower() in sensitive or is_sensitive_key(key) else value)
        for key, value in headers.items()
    }


def build_runtime_extra_variables(
    *,
    env: EnvContext,
    history: list[dict[str, str]] | None = None,
    turn: int = 1,
) -> dict[str, Any]:
    """构造扩展运行时便捷变量（不覆盖用例显式传入的同名自定义变量）。"""
    current = datetime.now()
    ts_float = current.timestamp()
    req_uuid = uuid.uuid4()
    turns_history = history or []
    prev_query = ""
    prev_answer = ""
    for msg in reversed(turns_history):
        role = str(msg.get("role") or "").lower()
        if not prev_answer and role == "assistant":
            prev_answer = str(msg.get("content") or "")
        elif not prev_query and role == "user":
            prev_query = str(msg.get("content") or "")
        if prev_query and prev_answer:
            break
    return {
        "timestamp_s": int(ts_float),
        "timestamp_ms": int(ts_float * 1000),
        "date": current.strftime("%Y-%m-%d"),
        "datetime": current.strftime("%Y-%m-%d %H:%M:%S"),
        "request_id": str(req_uuid),
        "request_id_hex": req_uuid.hex,
        "env_code": env.code or "",
        "env_name": env.name or "",
        "history_count": len(turns_history) // 2,
        "is_first_turn": turn == 1,
        "prev_query": prev_query,
        "prev_answer": prev_answer,
    }


def now_iso() -> str:
    return datetime.now().isoformat(timespec="milliseconds")
