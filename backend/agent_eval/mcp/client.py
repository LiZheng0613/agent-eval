"""进程内后端客户端：MCP 工具通过它调用现有 ``/api/v1`` REST 接口。

设计要点（与 MCP_DESIGN.md 第 2.2 / 4.3 节一致）：

* 使用 ``httpx.ASGITransport(app=app)`` 进程内调用，零网络开销、零新增端口；
* 首次调用自动用 ``MCP_USERNAME`` / ``MCP_PASSWORD``（留空回退管理员账号）
  登录并缓存 JWT，过期前 60 秒或遇 ``401`` 自动重新登录；
* 支持普通 JSON、multipart 文件上传（用例导入）与纯文本（JSONL 导出）；
* 统一把后端错误归一为 :class:`BackendError`，由工具层包装成
  ``ok=False`` 的结构化结果，绝不把 traceback / SQL 暴露给模型。

鉴权：工具调用统一透传调用方的用户绑定令牌（``ae_pat_`` / ``ae_adm_``），
项目上下文由连接头与 ``project_scope`` 共同决定；``MCP_USERNAME`` / ``MCP_PASSWORD``
登录缓存仅在未携带令牌的本地开发兼容模式（``MCP_ALLOW_DEV_BYPASS``）下使用，
生产环境启动时会拒绝该模式。

调用通道：由本客户端发起的请求会在审计中标记为 ``mcp``（进程内 ContextVar），
用于区分 Web 人工操作与 Agent 操作。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from agent_eval.core.config import settings
from agent_eval.core.context import (
    mcp_connection_project_var,
    mcp_internal_channel_var,
    mcp_project_code_override_var,
    mcp_project_id_var,
    mcp_project_override_var,
    mcp_token_scope_type_var,
    mcp_token_var,
)

# 进程内调用的虚拟主机名，仅用于 httpx 组装 URL，不会发起真实网络请求。
_INTERNAL_BASE_URL = "http://mcp-internal"

# 提前刷新 JWT 的缓冲时间，避免请求途中恰好过期。
_TOKEN_REFRESH_MARGIN_SECONDS = 60


class BackendError(Exception):
    """归一化的后端错误。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.hint = hint

    @classmethod
    def from_response(cls, response: httpx.Response) -> BackendError:
        """把 FastAPI 的错误响应体转换成统一错误。"""
        code = "HTTP_ERROR"
        message = f"后端返回 HTTP {response.status_code}"
        hint: str | None = None
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            raw_code = payload.get("code")
            if isinstance(raw_code, str) and raw_code:
                code = raw_code
            elif isinstance(payload.get("detail"), str):
                code = payload["detail"]
            raw_message = payload.get("message")
            if isinstance(raw_message, str) and raw_message:
                message = raw_message
            elif isinstance(payload.get("detail"), str):
                message = str(payload["detail"])
            # FastAPI 422：把逐条校验错误拼成可读信息，便于 Agent 自我修正。
            detail_items = payload.get("detail")
            if isinstance(detail_items, list):
                details: list[str] = []
                for item in detail_items:
                    if isinstance(item, dict):
                        loc = ".".join(str(part) for part in item.get("loc") or [])
                        msg = str(item.get("msg") or "")
                        details.append(f"{loc}: {msg}" if loc else msg)
                    else:
                        details.append(str(item))
                if details:
                    message = f"{message}：{'；'.join(details[:5])}"
            elif detail_items is not None and not isinstance(detail_items, str):
                message = json.dumps(detail_items, ensure_ascii=False)
        if response.status_code == 401:
            code = "UNAUTHORIZED"
            hint = "内部账号登录已失效，请检查 MCP_USERNAME / MCP_PASSWORD 配置"
        elif response.status_code == 404:
            code = "NOT_FOUND"
            # MCP-15：资源可能属于其他项目而被项目隔离隐藏；不得诱导 Agent 改用其他项目重试
            hint = (
                "请确认资源 ID 是否存在、已被删除，或不属于当前绑定的项目；"
                "跨项目访问会被拒绝，请勿尝试切换到其他项目重试"
            )
        elif response.status_code in (409, 422):
            hint = "请检查入参约束或当前资源状态是否允许该操作"
        return cls(response.status_code, code, message, hint)

    @property
    def status_code_safe(self) -> int:
        return self.status_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "status_code": self.status_code,
            "message": self.message,
            "hint": self.hint,
        }


class InternalBackendClient:
    """基于 ASGITransport 的进程内 REST 客户端。"""

    def __init__(
        self,
        app: Any,
        *,
        base_url: str = _INTERNAL_BASE_URL,
        timeout: float | None = None,
    ) -> None:
        self._app = app
        self._base_url = base_url
        self._timeout = timeout or settings.mcp_internal_timeout_seconds
        self._http: httpx.AsyncClient | None = None
        self._token: str | None = None
        self._token_expires_at: datetime | None = None
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._app),
                base_url=self._base_url,
                timeout=self._timeout,
                # 进程内 ASGI 调用同样显式禁止跟随重定向（P0-04 口径一致）
                follow_redirects=False,
            )
        return self._http

    async def aclose(self) -> None:
        """关闭底层 HTTP 客户端；关闭后下次请求会自动重建。"""
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._token = None
        self._token_expires_at = None

    # ------------------------------------------------------------------
    # 登录与续期
    # ------------------------------------------------------------------
    @property
    def username(self) -> str:
        return (settings.mcp_username or settings.admin_username).strip()

    @property
    def password(self) -> str:
        return settings.mcp_password or settings.admin_password

    def _token_valid(self) -> bool:
        if not self._token or self._token_expires_at is None:
            return False
        return datetime.now(UTC) + timedelta(
            seconds=_TOKEN_REFRESH_MARGIN_SECONDS
        ) < self._token_expires_at

    async def login(
        self, *, force: bool = False, failed_token: str | None = None
    ) -> str:
        """登录并缓存 JWT；并发 401 重试若已有协程刷新了新令牌则直接复用，只登录一次。"""
        async with self._lock:
            if self._token_valid() and (
                not force or (failed_token is not None and self._token != failed_token)
            ):
                assert self._token is not None
                return self._token
            self._token = None
            self._token_expires_at = None
            try:
                response = await self._client().post(
                    f"{settings.api_prefix}/auth/login",
                    json={"username": self.username, "password": self.password},
                )
            except httpx.HTTPError as exc:  # pragma: no cover - 极端环境
                raise BackendError(
                    503,
                    "LOGIN_UNAVAILABLE",
                    "无法连接内部后端完成登录",
                    hint="请确认应用已正常启动且数据库可用",
                ) from exc
            if response.status_code != 200:
                raise BackendError(
                    401,
                    "LOGIN_FAILED",
                    "MCP 内部账号登录失败，请检查账号密码配置",
                    hint="核对 MCP_USERNAME / MCP_PASSWORD 或 ADMIN_USERNAME / ADMIN_PASSWORD",
                )
            payload = response.json()
            token = str(payload.get("access_token") or "")
            if not token:
                raise BackendError(
                    500,
                    "LOGIN_INVALID",
                    "登录成功但响应缺少访问令牌",
                )
            expires_in = int(payload.get("expires_in") or 0)
            self._token = token
            self._token_expires_at = datetime.now(UTC) + timedelta(seconds=expires_in)
            return token

    async def ensure_authenticated(self) -> str:
        """公开的登录入口，供资源 / 健康自检复用。"""
        pat = mcp_token_var.get()
        if pat:
            return pat
        return await self.login()

    # ------------------------------------------------------------------
    # 请求封装
    # ------------------------------------------------------------------
    def _url(self, path: str) -> str:
        if path.startswith(settings.api_prefix):
            return path
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{settings.api_prefix}{path}"

    async def _auth_headers(self, url: str) -> tuple[dict[str, str], str | None, str]:
        """构造鉴权头；返回 (headers, 本次使用的令牌, 本次使用的 JWT)。

        PROJECT / USER 令牌无权调用平台管理员接口；超管全局令牌 ``ae_adm_`` 可放行平台管理接口，
        由后端按 ``token.scopes`` 收敛后的 ``platform_permissions`` 校验并按真实操作人落审计。
        """
        headers: dict[str, str] = {}
        pat = mcp_token_var.get()
        scope_type = (mcp_token_scope_type_var.get() or "").upper()
        override_id = mcp_project_override_var.get()
        override_code = mcp_project_code_override_var.get()
        project_id = mcp_project_id_var.get()
        # MCP-02：PROJECT / USER 令牌只要连接头已绑定项目，就在请求头拼装处再次禁止参数切换
        # （与 tools.project_scope 构成双重闸门）。连接绑定项目取自整个请求期间不变的
        # mcp_connection_project_var；mcp_project_id_var 在单次调用内会被改写为显式指定的项目。
        connection_bound = mcp_connection_project_var.get()
        connection_locked = scope_type in ("PROJECT", "USER") and connection_bound is not None
        if override_id is not None:
            if scope_type == "PROJECT" and int(override_id) != int(project_id or -1):
                raise BackendError(
                    403,
                    "MCP_PROJECT_LOCKED",
                    "PROJECT 级令牌已锁定绑定项目，禁止通过 project_id 切换项目",
                )
            if connection_locked and int(override_id) != int(connection_bound):
                raise BackendError(
                    403,
                    "MCP_PROJECT_LOCKED",
                    "当前连接已绑定项目，禁止通过 project_id 切换项目",
                )
            project_id = int(override_id)
        if connection_locked and override_code:
            raise BackendError(
                403,
                "MCP_PROJECT_LOCKED",
                "当前连接已绑定项目，禁止通过 project_code 切换项目",
            )
        if pat:
            is_global = pat.startswith("ae_adm_")
            # 使用补全过 api_prefix 的完整 url 匹配，避免永久失效的黑名单 Bug。
            # P1-01：个人令牌必须先放行精确自服务端点，否则手机端连接后的
            # get_my_context（/workspaces/my、/auth/me）会被自身黑名单拦截。
            self_service = (
                url == f"{settings.api_prefix}/workspaces/my"
                or url == f"{settings.api_prefix}/auth/me"
                or url.startswith(f"{settings.api_prefix}/notifications")
            )
            if not is_global and not self_service and url.startswith(
                (
                    f"{settings.api_prefix}/users",
                    f"{settings.api_prefix}/roles",
                    f"{settings.api_prefix}/audit",
                    f"{settings.api_prefix}/workspaces",
                    f"{settings.api_prefix}/ops",
                    f"{settings.api_prefix}/grader",
                )
            ):
                raise BackendError(
                    403,
                    "MCP_PLATFORM_FORBIDDEN",
                    "项目级 / 个人令牌不能调用平台管理员接口",
                )
            headers["Authorization"] = f"Bearer {pat}"
            if project_id is not None:
                headers["X-Project-Id"] = str(project_id)
            elif override_code:
                headers["X-Project-Code"] = str(override_code)
            return headers, pat, ""
        token = await self.login()
        headers["Authorization"] = f"Bearer {token}"
        if project_id is not None:
            headers["X-Project-Id"] = str(project_id)
        elif override_code:
            headers["X-Project-Code"] = str(override_code)
        return headers, None, token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
        authenticated: bool = True,
        retry_on_401: bool = True,
    ) -> httpx.Response:
        # MCP-07：标记本次 REST 请求来自进程内 MCP 客户端，供审计区分调用通道
        channel_token = mcp_internal_channel_var.set("mcp")
        try:
            return await self._request_inner(
                method,
                path,
                params=params,
                json_body=json_body,
                files=files,
                timeout=timeout,
                authenticated=authenticated,
                retry_on_401=retry_on_401,
            )
        finally:
            mcp_internal_channel_var.reset(channel_token)

    async def _request_inner(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
        authenticated: bool = True,
        retry_on_401: bool = True,
    ) -> httpx.Response:
        url = self._url(path)
        headers: dict[str, str] = {}
        pat: str | None = None
        token = ""
        if authenticated:
            headers, pat, token = await self._auth_headers(url)
        # httpx 会丢弃值为 None 的 query 参数，这里显式清理避免误传。
        clean_params = {
            key: value
            for key, value in (params or {}).items()
            if value is not None
        } or None
        response = await self._client().request(
            method,
            url,
            params=clean_params,
            json=json_body,
            files=files,
            headers=headers,
            timeout=timeout or self._timeout,
        )
        if (
            response.status_code == 401
            and authenticated
            and retry_on_401
            and not pat
        ):
            # 令牌可能被改密 / 重置密码吊销：强制重登并重试一次（复用并发刷新结果）。
            # 严禁 PAT 遇 401 时切换为全局超管 JWT 提权重试。
            token = await self.login(force=True, failed_token=token)
            headers["Authorization"] = f"Bearer {token}"
            response = await self._client().request(
                method,
                url,
                params=clean_params,
                json=json_body,
                files=files,
                headers=headers,
                timeout=timeout or self._timeout,
            )
        return response

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        """普通 JSON 读写；非 2xx 统一抛 BackendError。"""
        response = await self._request(
            method.upper(),
            path,
            params=params,
            json_body=json_body,
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise BackendError.from_response(response)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise BackendError(
                500,
                "INVALID_JSON",
                "后端返回了非 JSON 响应",
            ) from exc

    async def request_text(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
    ) -> str:
        """流式读取 JSONL / 文本导出内容（R2 FINAL-31）。

        以 ``client.stream`` 分块消费响应体，累计字节超过 ``max_bytes``
        （默认 ``settings.mcp_raw_max_bytes``）即停止读取并追加截断标注，
        避免大导出整包读入内存把 API 进程打爆；非 2xx 统一抛 BackendError。
        """
        limit = max(1, int(max_bytes if max_bytes is not None else settings.mcp_raw_max_bytes))
        url = self._url(path)
        clean_params = {
            key: value for key, value in (params or {}).items() if value is not None
        } or None
        headers, pat, token = await self._auth_headers(url)
        attempts = 0
        # MCP-07：流式导出同样标记为 MCP 调用通道
        channel_token = mcp_internal_channel_var.set("mcp")
        try:
            return await self._stream_text(
                method, url, clean_params, headers, pat, token, attempts, limit, timeout
            )
        finally:
            mcp_internal_channel_var.reset(channel_token)

    async def _stream_text(
        self,
        method: str,
        url: str,
        clean_params: dict[str, Any] | None,
        headers: dict[str, str],
        pat: str | None,
        token: str,
        attempts: int,
        limit: int,
        timeout: float | None,
    ) -> str:
        while True:
            attempts += 1
            truncated = False
            chunks: list[bytes] = []
            total = 0
            async with self._client().stream(
                method.upper(),
                url,
                params=clean_params,
                headers=headers,
                timeout=timeout or self._timeout,
            ) as response:
                if response.status_code == 401 and attempts == 1 and not pat:
                    # JWT 可能被改密 / 重置密码吊销：强制重登并重试一次。
                    # 严禁 PAT 遇 401 时切换为全局超管 JWT 提权重试。
                    token = await self.login(force=True, failed_token=token)
                    headers["Authorization"] = f"Bearer {token}"
                    continue
                if response.status_code >= 400:
                    await response.aread()
                    raise BackendError.from_response(response)
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    remaining = limit - total
                    if remaining <= 0:
                        truncated = True
                        break
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        total += remaining
                        truncated = True
                        break
                    chunks.append(chunk)
                    total += len(chunk)
            text = b"".join(chunks).decode("utf-8", "replace")
            if truncated:
                text += f"\n...[已截断：响应体超过 {limit} 字节上限，请缩小导出范围或分页获取]"
            return text

    async def request_bytes(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        """读取二进制导出内容（如 Excel）；非 2xx 统一抛 BackendError。"""
        response = await self._request(
            method.upper(),
            path,
            params=params,
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise BackendError.from_response(response)
        return response.content

    async def request_multipart(
        self,
        method: str,
        path: str,
        *,
        files: dict[str, Any],
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """multipart 上传（如用例 Excel 导入）；非 2xx 统一抛 BackendError。"""
        response = await self._request(
            method.upper(),
            path,
            files=files,
            params=params,
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise BackendError.from_response(response)
        if not response.content:
            return None
        return response.json()

    async def download_ticket(self) -> dict[str, Any]:
        """签发 60 秒下载凭证，用于生成浏览器可直点的 Excel 导出链接。"""
        result = await self.request_json("POST", "/auth/download-ticket")
        return dict(result or {})

    async def export_preflight(self, target: str, target_id: int) -> dict[str, Any]:
        """R4-A08：签发下载票据前预检导出权限与目标存在性（403/404 直接抛错）。"""
        result = await self.request_json(
            "GET",
            "/auth/export-preflight",
            params={"target": target, "target_id": int(target_id)},
        )
        return dict(result or {})
