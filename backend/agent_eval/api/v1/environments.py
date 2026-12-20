"""环境与被测接口配置接口。"""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import unquote_plus, urlsplit

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from agent_eval.api.v1.serializers import env_to_out, env_variable_to_out
from agent_eval.core.authz import (
    effective_permissions,
    get_current_project,
    is_platform_admin,
    require_module_access,
    require_permission,
)
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, current_project_stage_var
from agent_eval.core.crypto import decrypt_value, encrypt_value, mask_value
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    TargetApiError,
    ValidationError,
)
from agent_eval.core.logging import get_logger
from agent_eval.core.net_guard import assert_relative_path, assert_url_allowed, assert_url_syntax
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.search import keyword_condition
from agent_eval.core.secret_masker import (
    is_placeholder,
    is_sensitive_key,
    merge_placeholders,
)
from agent_eval.core.security import get_current_operator, get_current_user
from agent_eval.db.base import now
from agent_eval.db.session import get_db
from agent_eval.models.enums import ApprovalKind
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.task import BatchTask
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.case import normalize_request_variables
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.environment import (
    DEFAULT_BODY_TEMPLATE,
    BasicAuthIn,
    EnvDebugChatRequest,
    EnvDebugChatResult,
    EnvironmentCreate,
    EnvironmentOut,
    EnvironmentUpdate,
    EnvironmentUsage,
    EnvPreviewRequest,
    EnvPreviewResponse,
    EnvVariableOut,
    HealthCheckResult,
    MtlsAuthIn,
    VariableBatchUpdate,
)
from agent_eval.services.adapter.renderer import (
    find_variables,
    format_history,
    render_body_template,
    render_structure,
)
from agent_eval.services.adapter.session import (
    init_session_id,
    resolve_session_mode,
    session_updates_from_response,
)
from agent_eval.services.adapter.target_api import (
    EnvContext,
    TargetApiAdapter,
    _sanitize_headers,
    basic_auth_header,
    build_runtime_extra_variables,
    now_iso,
)
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.engine.debug_slot import build_debug_holder, debug_concurrency_slots
from agent_eval.services.telemetry.secret_scope import (
    collect_cookie_literals,
    collect_environment_secret_values,
    collect_sensitive_literals,
)

router = APIRouter(
    prefix="/environments",
    tags=["环境配置"],
    dependencies=[
        Depends(get_current_project),
        Depends(
            require_module_access(
                "environment:read",
                # 密钥读取（environment:secret_read）是读权限，不应放行模块内写方法；
                # 动作级校验由各端点的 require_permission 完成。
                ("environment:write",),
            )
        )
    ],
)

logger = get_logger(__name__)


def _can_read_secret(user: CurrentUser) -> bool:
    """拥有环境密钥读取权限时才回显明文。"""
    return PermissionCode.ENVIRONMENT_SECRET_READ.value in user.permissions


def _can_reveal_env_secret(user: CurrentUser, env: Environment) -> bool:
    """环境明文密钥回显门禁（ARCH-001 §5.2 第 4 处漏洞）。

    ``PERSONAL`` 个人环境的明文变量 / BasicAuth / mTLS 私钥仅对 ``owner_user_id == user.id``
    或 ``SYSTEM_ADMIN`` 回显；项目负责人可看他人个人环境元数据用于归档，但不可读明文密钥。
    """
    if not _can_read_secret(user):
        return False
    if env.visibility == "PERSONAL" and env.owner_user_id != user.id:
        return is_platform_admin(user)
    return True


def _url_origin(url: str | None) -> tuple[str, str, int | None]:
    parsed = urlsplit((url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80 if scheme == "http" else None)
    return scheme, host, port


def _url_candidates(url: str | None) -> set[str]:
    """``base_url`` 的全部可识别片段（完整 URL / netloc / host），用于响应脱敏。"""
    raw = (url or "").strip()
    if not raw:
        return set()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return {raw}
    return {item for item in (raw, parsed.netloc, parsed.hostname) if item}


def _env_secret_values(env: Environment) -> set[str]:
    """环境全部已解密密钥值 + 模板敏感字面量（供 ``redact_secrets`` 脱敏）。"""
    return collect_environment_secret_values(env)


def _has_masked_or_sensitive(node: Any, *, cookie_map: bool = False) -> bool:
    """模板 / 前置步骤是否含敏感明文或 ``***`` 掩码值（改目标地址时须重新填写）。

    R1-A21：同时扫描敏感键名（headers/body）与 Cookie 层级（pre_hooks[*].cookies /
    pre_hook.cookies / 主对话 cookies_template），确保无 reveal 权限的成员改为跨源
    目标地址时无法把占位符合并后的真实 Cookie/凭据转发到新主机。
    """
    found: set[str] = set()
    collect_sensitive_literals(node, found)
    collect_cookie_literals(node, found, is_cookie_map=cookie_map)
    if found:
        return True
    return _contains_placeholder(node)


def _contains_placeholder(node: Any, *, depth: int = 0) -> bool:
    if depth > 16:
        return False
    if isinstance(node, dict):
        return any(is_placeholder(v) or _contains_placeholder(v, depth=depth + 1) for v in node.values())
    if isinstance(node, list):
        return any(_contains_placeholder(item, depth=depth + 1) for item in node)
    return False


_PATH_TEMPLATE_REF_RE = re.compile(r"\{\{.*?\}\}", re.DOTALL)
#: R5-A04：路径字段总长度上限（api_path/health_path 模型列为 256、pre_hook 为 512），
#: 守卫侧超上限直接判敏感/拒绝，避免超长前缀绕过或截断丢尾。
_MAX_PATH_LENGTH = 1024


def _path_param_has_credential(pair: str) -> bool:
    key, _, val = pair.partition("=")
    key_decoded = unquote_plus(key).strip()
    val_decoded = unquote_plus(val).strip()
    if key_decoded and (
        is_sensitive_key(key_decoded)
        or is_placeholder(key_decoded)
        or "***" in key_decoded
        or _PATH_TEMPLATE_REF_RE.search(key_decoded)
    ):
        return True
    return bool(
        val_decoded
        and (
            is_placeholder(val_decoded)
            or "***" in val_decoded
            or _PATH_TEMPLATE_REF_RE.search(val_decoded)
        )
    )


#: R7-A04：达到解码轮次上限后仍残留任意百分号编码（``%3D`` / ``%23`` / ``%25`` /
#: ``%3b`` / ``%26`` / ``%3f`` 等）直接 fail-closed 判为敏感，避免上游多轮解码链绕过路径守卫。
_RESIDUAL_ENCODED_SEPARATOR_RE = re.compile(r"%[0-9A-Fa-f]{2}")


def _bounded_url_decode(value: str, *, max_rounds: int = 5, max_length: int = 8192) -> str:
    """有界 URL 解码（R4-A07 / R5-A04 / R6-A09）：展开 ``%3B`` / ``%26`` 等编码分隔符与编码键名。

    R5-A04：不再截断超长解码结果（截断会丢弃尾部 ``%3Bkey=SECRET``）；输入长度由
    调用方上限守卫约束，这里仅限制解码轮次保持有界（R6-A09 提升至 5 轮以覆盖多层嵌套，
    达到上限后残留的编码敏感分隔符由 ``_has_path_credentials`` fail-closed 拒绝）。
    """
    from urllib.parse import unquote

    text = str(value or "")
    for _ in range(max_rounds):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    # R5-A04：超长解码结果不截断，原样返回由 _has_path_credentials 拒绝。
    return text


def _has_path_credentials(raw: Any) -> bool:
    """R2-A23 / R3-A12 / R4-A07：路径字段是否携带凭据、占位符或模板引用。

    扫描 ``api_path`` / ``health_path`` / ``pre_hook.path`` / ``pre_hooks[].path``：
    query / fragment / ``;`` 矩阵参数中的敏感键（含 key / sig / signature /
    access_token 等简写）、``***`` 掩码、``{{...}}`` 模板引用，以及会被 Jinja2
    渲染的前置步骤路径全路径（含路径段）。R4-A07：切分参数前对 path/query/
    fragment 做有界 URL 解码，覆盖 ``%3B`` / ``%26`` 等编码分隔符绕过。
    """
    if not isinstance(raw, str):
        return False
    value = raw.strip()
    if not value:
        return False
    # R5-A04：路径字段超上限直接判敏感/拒绝，避免长前缀 + 编码分隔符绕过。
    if len(value) > _MAX_PATH_LENGTH:
        return True
    if (
        is_placeholder(value)
        or "***" in value
        or bool(_PATH_TEMPLATE_REF_RE.search(value))
    ):
        return True
    try:
        parsed = urlsplit(value)
    except ValueError:
        return True
    decoded_path = _bounded_url_decode(parsed.path or "")
    decoded_query = _bounded_url_decode(parsed.query or "")
    decoded_fragment = _bounded_url_decode(parsed.fragment or "")
    # R7-A04：达到有界解码上限后仍残留任意百分号编码时 fail-closed。
    if any(
        _RESIDUAL_ENCODED_SEPARATOR_RE.search(section)
        for section in (decoded_path, decoded_query, decoded_fragment)
    ):
        return True
    # R7-A04 / R8-A06：解码后的 path/query/fragment 统一递归按 ``#``/``?``/``&``/``;``
    # 切分，并识别每一段的 ``=`` 赋值（含编码 ``%3D`` 解码后的多重赋值），
    # 避免多重 ``#``、fragment 内 ``?`` 与无分隔编码 ``=`` 粘连绕过短键凭据识别。
    for section in (decoded_path, decoded_query, decoded_fragment):
        if not section:
            continue
        for segment in re.split(r"[#?&;]+", section):
            segment = segment.strip()
            if not segment:
                continue
            if "=" not in segment:
                decoded_segment = unquote_plus(segment).strip()
                if (
                    is_placeholder(decoded_segment)
                    or "***" in decoded_segment
                    or _PATH_TEMPLATE_REF_RE.search(decoded_segment)
                ):
                    return True
                continue
            assignments = segment.split("=")
            for index in range(len(assignments) - 1):
                if _path_param_has_credential(
                    f"{assignments[index]}={assignments[index + 1]}"
                ):
                    return True
    return False


def _has_path_field_credentials(
    api_path: Any,
    health_path: Any,
    pre_hook: Any,
    pre_hooks: Any,
) -> bool:
    """检查环境全部路径字段的 query/fragment 是否携带凭据（R2-A23 源站变更守卫）。"""
    candidates: list[Any] = [api_path, health_path]
    if isinstance(pre_hook, dict):
        candidates.append(pre_hook.get("path"))
    if isinstance(pre_hooks, list):
        for step in pre_hooks:
            if isinstance(step, dict):
                candidates.append(step.get("path"))
    return any(_has_path_credentials(item) for item in candidates)


def _has_pre_hook_credentials(node: Any) -> bool:
    """检查 pre_hook / pre_hooks[] 的 headers、body、cookies 是否携带凭据。

    R1-A21：只扫描真正会随请求发出的字段，避免把 ``token_var`` / ``token_jsonpath``
    等配置元数据误判为敏感明文；Cookie 映射按键值全量视为凭据。
    """
    if isinstance(node, list):
        return any(_has_pre_hook_credentials(item) for item in node)
    if not isinstance(node, dict):
        return False
    return bool(
        _has_masked_or_sensitive(node.get("headers") or {})
        or _has_masked_or_sensitive(node.get("body"))
        or _has_masked_or_sensitive(node.get("cookies") or {}, cookie_map=True)
        or _has_masked_or_sensitive(
            node.get("cookies_template") or {}, cookie_map=True
        )
    )


async def _get_env(
    db: AsyncSession,
    env_id: int,
    user: CurrentUser,
    *,
    write: bool = False,
    allow_owner_metadata: bool = False,
) -> Environment:
    env = (
        await db.execute(
            select(Environment)
            .options(selectinload(Environment.variables))
            .where(Environment.id == env_id)
        )
    ).scalar_one_or_none()
    if env is None:
        raise NotFoundError("环境不存在")
    assert_environment_access(env, user, write=write, allow_owner_metadata=allow_owner_metadata)
    return env


def assert_environment_access(
    env: Environment,
    user: CurrentUser,
    *,
    write: bool = False,
    allow_owner_metadata: bool = False,
) -> None:
    """对象级环境归属校验，防止 PERSONAL 环境 IDOR 与 QA 共享环境越权修改。

    ``PERSONAL`` 环境仅本人与平台管理员可操作；持有 ``project:manage`` 的项目负责人仅在
    ``allow_owner_metadata=True`` 时放行——该开关只用于元数据只读与显式归档 / 取消归档接口，
    编辑、删除、改变量、探活、预览、调试等一律 ``allow_owner_metadata=False`` 严格拒绝。
    """
    if env.visibility == "PERSONAL":
        if env.owner_user_id == user.id:
            return
        if is_platform_admin(user):
            return
        if allow_owner_metadata and "project:manage" in effective_permissions(user):
            return
        raise ForbiddenError("无权访问他人的个人调测环境")
    if (
        write
        and env.visibility == "SHARED"
        and current_project_stage_var.get() == "QA"
        and "env:manage_shared" not in effective_permissions(user)
    ):
        raise ForbiddenError("QA 共享环境仅允许团队专家及以上修改")


def _encode_basic_auth(config: BasicAuthIn | None, existing: dict | None) -> dict | None:
    """把 Basic 鉴权配置转为存储结构（密码加密；留空表示沿用旧密码）。"""
    if config is None:
        return None
    password = (config.password or "").strip()
    if password:
        encrypted = encrypt_value(password)
    else:
        encrypted = (existing or {}).get("password_encrypted")
        if not encrypted:
            raise ValidationError("Basic 鉴权密码不能为空")
    return {"username": config.username, "password_encrypted": encrypted}


def _encode_mtls(config: MtlsAuthIn | None, existing: dict | None) -> dict | None:
    """把 mTLS 配置转为存储结构。

    证书/私钥留空表示沿用旧值；私钥被替换时，口令以本次输入为准（可为空）。
    """
    if config is None:
        return None
    old = existing or {}
    cert = (config.client_cert_pem or "").strip()
    key = (config.client_key_pem or "").strip()
    encrypted_cert = encrypt_value(cert) if cert else old.get("client_cert_encrypted")
    encrypted_key = encrypt_value(key) if key else old.get("client_key_encrypted")
    if not encrypted_cert or not encrypted_key:
        raise ValidationError("mTLS 客户端证书与私钥不能为空")
    password = (config.key_password or "").strip()
    if password:
        encrypted_password = encrypt_value(password)
    elif key:
        # 替换私钥时清空旧口令，避免与新的私钥不匹配
        encrypted_password = None
    else:
        encrypted_password = old.get("key_password_encrypted")
    ca = (config.ca_cert_pem or "").strip()
    encrypted_ca = encrypt_value(ca) if ca else old.get("ca_cert_encrypted")
    payload: dict[str, Any] = {
        "client_cert_encrypted": encrypted_cert,
        "client_key_encrypted": encrypted_key,
    }
    if encrypted_password:
        payload["key_password_encrypted"] = encrypted_password
    if encrypted_ca:
        payload["ca_cert_encrypted"] = encrypted_ca
    return payload


@router.get("", response_model=Page[EnvironmentOut], summary="环境列表")
async def list_environments(
    keyword: str | None = None,
    is_active: bool | None = None,
    visibility: str | None = Query(default=None, pattern="^(ALL|SHARED|PERSONAL)$"),
    include_archived: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> Page[EnvironmentOut]:
    conditions = []
    is_owner_or_admin = is_platform_admin(user) or (
        "project:manage" in effective_permissions(user)
    )
    keyword_filter = keyword_condition((Environment.name, Environment.code), keyword)
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    if is_active is not None:
        conditions.append(Environment.is_active.is_(is_active))
    if not include_archived:
        conditions.append(Environment.is_archived.is_(False))
    if visibility == "SHARED":
        conditions.append(Environment.visibility == "SHARED")
    elif visibility == "PERSONAL":
        conditions.append(Environment.visibility == "PERSONAL")
        if not is_owner_or_admin:
            conditions.append(Environment.owner_user_id == user.id)
    elif not is_owner_or_admin:
        # 非负责人默认只看「我的个人环境 + 团队共享」
        conditions.append(
            (Environment.visibility == "SHARED")
            | (
                (Environment.visibility == "PERSONAL")
                & (Environment.owner_user_id == user.id)
            )
        )
    total = (
        await db.execute(select(func.count()).select_from(Environment).where(*conditions))
    ).scalar_one()
    rows = (
        await db.execute(
            select(Environment)
            .options(selectinload(Environment.variables))
            .where(*conditions)
            .order_by(Environment.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return Page[EnvironmentOut](
        items=[env_to_out(item, reveal=_can_reveal_env_secret(user, item)) for item in rows],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=EnvironmentOut,
    summary="创建环境",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def create_environment(
    payload: EnvironmentCreate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
    user: CurrentUser = Depends(get_current_user),
) -> EnvironmentOut:
    exists = (
        await db.execute(select(Environment.id).where(Environment.code == payload.code))
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"环境编码 {payload.code} 已存在")
    data = payload.model_dump(exclude={"variables", "basic_auth", "mtls", "visibility"})
    data["pre_hook"] = payload.pre_hook.model_dump() if payload.pre_hook else None
    if payload.pre_hooks is not None:
        data["pre_hooks"] = [item.model_dump() for item in payload.pre_hooks]
    await _assert_pre_hook_targets_allowed(data.get("pre_hooks"))
    await _assert_telemetry_provider_bindable(db, data.get("telemetry_provider_id"))
    data["basic_auth"] = _encode_basic_auth(payload.basic_auth, None)
    data["mtls"] = _encode_mtls(payload.mtls, None)
    stage = current_project_stage_var.get()
    can_manage_shared = "env:manage_shared" in effective_permissions(user)
    # QA 阶段默认 SHARED 仅对具备 env:manage_shared 的维护者生效；其余成员默认落为本人 PERSONAL
    visibility = payload.visibility or ("SHARED" if stage == "QA" and can_manage_shared else "PERSONAL")
    if stage == "QA" and visibility == "SHARED" and not can_manage_shared:
        raise ForbiddenError("QA 共享环境仅允许团队专家及以上创建")
    data["visibility"] = visibility
    data["owner_user_id"] = user.id if visibility == "PERSONAL" else None
    env = Environment(**data)
    # 与更新接口相同的跨阶段开关守卫：allow_dev_debug 仅 QA SHARED + env:manage_shared
    _assert_cross_stage_flags(env, data, user)
    for item in payload.variables:
        env.variables.append(
            EnvironmentVariable(
                key=item.key,
                value_encrypted=encrypt_value(item.value or ""),
                is_secret=item.is_secret,
                description=item.description,
            )
        )
    db.add(env)
    await db.commit()
    env = await _get_env(db, env.id, user)
    return env_to_out(env, reveal=_can_reveal_env_secret(user, env))


@router.get("/{env_id}", response_model=EnvironmentOut, summary="环境详情")
async def get_environment(
    env_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> EnvironmentOut:
    # 负责人可查看他人 PERSONAL 环境的元数据（密钥仍不回显），用于归档决策
    env = await _get_env(db, env_id, user, allow_owner_metadata=True)
    return env_to_out(env, reveal=_can_reveal_env_secret(user, env))


def _effective_target_origins(
    base_url: str | None,
    api_path: str | None,
    health_path: str | None,
    pre_hook: dict[str, Any] | None,
    pre_hooks: list[dict[str, Any]] | None = None,
) -> set[tuple[str, str, int]]:
    """收集环境所有可能发出的外发目标 origin（包含绝对 URL 形式的 path/pre_hook）。"""
    origins: set[tuple[str, str, int]] = set()
    base_origin = _url_origin(base_url)
    if base_origin[1]:
        origins.add(base_origin)
    candidates: list[Any] = [api_path, health_path]
    if isinstance(pre_hook, dict):
        candidates.append(pre_hook.get("path"))
    for step in pre_hooks or []:
        if not isinstance(step, dict):
            continue
        candidates.append(step.get("path"))
        step_origin = _url_origin(step.get("base_url"))
        if step_origin[1]:
            origins.add(step_origin)
    for raw in candidates:
        if isinstance(raw, str) and raw.strip().lower().startswith(("http://", "https://")):
            origin = _url_origin(raw)
            if origin[1]:
                origins.add(origin)
    return origins


async def _assert_telemetry_provider_bindable(
    db: AsyncSession, provider_id: int | None
) -> None:
    """P2-2 / R2-A48：绑定底座前在当前 RLS 会话校验可见且处于可绑定状态。

    使用实体查询（``db.scalar(select(TelemetryProvider))``）而非多列 ``select``，
    避免 ``db.scalar`` 返回首列导致解包 ``TypeError`` → 500。
    """
    if provider_id is None:
        return
    provider = await db.scalar(
        select(TelemetryProvider).where(TelemetryProvider.id == int(provider_id))
    )
    if provider is None:
        raise ValidationError(f"遥测底座 {provider_id} 不存在或当前项目不可见")
    if isinstance(provider, tuple):
        # 兼容历史测试桩返回 (id, is_active, deprecated_at) 元组
        _id, is_active, deprecated_at = provider
    else:
        is_active = getattr(provider, "is_active", False)
        deprecated_at = getattr(provider, "deprecated_at", None)
    if not bool(is_active):
        raise ValidationError(f"遥测底座 {provider_id} 已停用，不能绑定到环境")
    if deprecated_at is not None:
        raise ValidationError(f"遥测底座 {provider_id} 已弃用，不能绑定到环境")


async def _assert_pre_hook_targets_allowed(pre_hooks: Any) -> None:
    """保存前对每个 ``pre_hooks[].base_url`` 做 SSRF 双检（语法 + DNS 解析）。"""
    if not isinstance(pre_hooks, list):
        return
    for step in pre_hooks:
        if not isinstance(step, dict):
            continue
        base_url = str(step.get("base_url") or "").strip()
        if not base_url:
            continue
        assert_url_syntax(base_url, field="pre_hooks[].base_url")
        await assert_url_allowed(base_url, field="pre_hooks[].base_url")


def _merge_pre_hook_list_placeholders(incoming: Any, existing: Any) -> Any:
    """多步前置按 ``step_id`` 对齐合并 ``***`` 占位符（保留本环境原凭据）。"""
    if not isinstance(incoming, list):
        return incoming
    base_list = existing if isinstance(existing, list) else []
    base_by_key: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(base_list):
        if isinstance(item, dict):
            base_by_key[str(item.get("step_id") or index)] = item
    merged: list[Any] = []
    for index, item in enumerate(incoming):
        if not isinstance(item, dict):
            merged.append(item)
            continue
        key = str(item.get("step_id") or index)
        base = base_by_key.get(key) or {}
        step = dict(item)
        step["headers"] = merge_placeholders(
            item.get("headers") or {}, base.get("headers") or {}
        )
        step["body"] = merge_placeholders(item.get("body"), base.get("body"))
        step["cookies"] = merge_placeholders(
            item.get("cookies") or {}, base.get("cookies") or {}
        )
        merged.append(step)
    return merged



@router.put(
    "/{env_id}",
    response_model=EnvironmentOut,
    summary="更新环境",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def update_environment(
    env_id: int,
    payload: EnvironmentUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> EnvironmentOut:
    env = await _get_env(db, env_id, user, write=True)
    data = payload.model_dump(exclude_unset=True)
    # 先校验 / 归一化可见性翻转，再按翻转后的目标状态校验跨阶段开关：
    # 否则「PERSONAL -> SHARED 且 allow_dev_debug=true」会按旧 PERSONAL 状态被误拦（审计尾项 FIX-07）
    _assert_visibility_transition(env, data, user)
    _assert_cross_stage_flags(env, data, user)
    if "pre_hook" in data:
        data["pre_hook"] = (
            payload.pre_hook.model_dump() if payload.pre_hook is not None else None
        )
    if payload.pre_hooks is not None:
        data["pre_hooks"] = [item.model_dump() for item in payload.pre_hooks]
    await _assert_pre_hook_targets_allowed(data.get("pre_hooks", env.pre_hooks))
    if "telemetry_provider_id" in data:
        await _assert_telemetry_provider_bindable(db, data.get("telemetry_provider_id"))
    if not _can_reveal_env_secret(user, env):
        old_origins = _effective_target_origins(
            env.base_url, env.api_path, env.health_path, env.pre_hook, env.pre_hooks
        )
        new_origins = _effective_target_origins(
            data.get("base_url", env.base_url),
            data.get("api_path", env.api_path),
            data.get("health_path", env.health_path),
            data.get("pre_hook", env.pre_hook),
            data.get("pre_hooks", env.pre_hooks),
        )
        if not new_origins.issubset(old_origins):
            reuses_basic = (
                "basic_auth" not in data and bool(env.basic_auth)
            ) or (
                payload.basic_auth is not None
                and not (payload.basic_auth.password or "").strip()
                and bool(env.basic_auth)
            )
            reuses_mtls = (
                "mtls" not in data and bool(env.mtls)
            ) or (
                payload.mtls is not None
                and (
                    not (payload.mtls.client_cert_pem or "").strip()
                    or not (payload.mtls.client_key_pem or "").strip()
                )
                and bool(env.mtls)
            )
            has_secret_vars = any(var.is_secret for var in (env.variables or []))
            # 源站变更守卫补齐：headers_template / pre_hook 仍沿用敏感明文或 *** 掩码值时，
            # 这些凭据会随新地址一并发出，必须重新填写（或显式清除）后才能改目标地址。
            merged_headers = (
                merge_placeholders(data["headers_template"], env.headers_template)
                if "headers_template" in data
                else env.headers_template
            )
            if "pre_hook" in data:
                # SR-19：显式 pre_hook=None 表示清空，不得回退旧 pre_hook 敏感值误报 403。
                merged_hook = (
                    data["pre_hook"]
                    if isinstance(data["pre_hook"], dict)
                    else {}
                )
            else:
                merged_hook = (
                    env.pre_hook if isinstance(env.pre_hook, dict) else {}
                )
            existing_hook = env.pre_hook if isinstance(env.pre_hook, dict) else {}
            reused_hook_headers = merge_placeholders(
                merged_hook.get("headers") or {}, existing_hook.get("headers") or {}
            )
            reused_hook_body = merge_placeholders(
                merged_hook.get("body"), existing_hook.get("body")
            )
            reused_hook_cookies = merge_placeholders(
                merged_hook.get("cookies") or {}, existing_hook.get("cookies") or {}
            )
            reused_hook = {
                **merged_hook,
                "headers": reused_hook_headers,
                "body": reused_hook_body,
                "cookies": reused_hook_cookies,
            }
            if "pre_hooks" in data:
                raw_pre_hooks = data.get("pre_hooks")
                reused_pre_hooks = (
                    _merge_pre_hook_list_placeholders(raw_pre_hooks, env.pre_hooks)
                    if raw_pre_hooks is not None
                    else None
                )
            else:
                reused_pre_hooks = env.pre_hooks
            reused_cookies_template = (
                merge_placeholders(data["cookies_template"], env.cookies_template)
                if "cookies_template" in data
                else env.cookies_template
            )
            # AUDIT-018：源站变更守卫同步扫描 body_template（app_secret 等字面量会随请求体发往新地址）
            merged_body_template = (
                merge_placeholders(data["body_template"], env.body_template)
                if "body_template" in data
                else env.body_template
            )
            effective_api_path = data.get("api_path", env.api_path)
            effective_health_path = data.get("health_path", env.health_path)
            effective_pre_hook = data.get("pre_hook", env.pre_hook)
            effective_pre_hooks = data.get("pre_hooks", env.pre_hooks)
            reuses_template_secrets = (
                _has_masked_or_sensitive(merged_headers)
                or _has_pre_hook_credentials(reused_hook)
                or _has_pre_hook_credentials(reused_pre_hooks)
                or _has_masked_or_sensitive(reused_cookies_template, cookie_map=True)
                or _has_masked_or_sensitive(merged_body_template)
                or _has_path_field_credentials(
                    effective_api_path,
                    effective_health_path,
                    effective_pre_hook,
                    effective_pre_hooks,
                )
            )
            if reuses_basic or reuses_mtls or has_secret_vars or reuses_template_secrets:
                raise ForbiddenError(
                    "无环境密钥读取权限时修改目标地址须重新填写鉴权凭据或先清除原凭据及加密变量"
                )
    if "basic_auth" in data:
        data["basic_auth"] = _encode_basic_auth(payload.basic_auth, env.basic_auth)
    if "mtls" in data:
        data["mtls"] = _encode_mtls(payload.mtls, env.mtls)
    # P1-05：无密钥读取权限的成员拿到的 headers_template / pre_hook 是脱敏值（***），
    # 保存时占位符不覆盖库中原值，避免把星号写回数据库。
    if "headers_template" in data:
        data["headers_template"] = merge_placeholders(
            data["headers_template"], env.headers_template
        )
    # AUDIT-018：body_template 的 *** 占位符与 headers_template / pre_hooks 同口径还原，
    # 无密钥权限的成员回传掩码值保存时不得把真实密文覆盖成星号。
    if "body_template" in data and data["body_template"] is not None:
        data["body_template"] = merge_placeholders(data["body_template"], env.body_template)
    if "pre_hook" in data and data["pre_hook"] is not None:
        merged_hook = dict(data["pre_hook"])
        existing_hook = env.pre_hook if isinstance(env.pre_hook, dict) else {}
        merged_hook["headers"] = merge_placeholders(
            merged_hook.get("headers") or {}, existing_hook.get("headers") or {}
        )
        merged_hook["body"] = merge_placeholders(
            merged_hook.get("body"), existing_hook.get("body")
        )
        data["pre_hook"] = merged_hook
    if "pre_hooks" in data and data["pre_hooks"] is not None:
        data["pre_hooks"] = _merge_pre_hook_list_placeholders(
            data["pre_hooks"], env.pre_hooks
        )
    if "cookies_template" in data and data["cookies_template"] is not None:
        data["cookies_template"] = merge_placeholders(
            data["cookies_template"], env.cookies_template
        )
    # AUDIT-060：持权者直接把 PERSONAL 环境切为 SHARED 时，同事务完结在途
    # ENV_SHARE_IN_PROJECT 审批单，避免审批箱残留永远无人处理的旧申请。
    completed_approvals: list[Any] = []
    if (
        data.get("visibility") == "SHARED"
        and (env.visibility or "").upper() == "PERSONAL"
    ):
        from agent_eval.services.asset_collaboration import (
            complete_pending_asset_approvals,
        )

        completed_approvals = await complete_pending_asset_approvals(
            db,
            kind=ApprovalKind.ENV_SHARE_IN_PROJECT.value,
            resource_type="environment",
            resource_id=int(env.id),
            reviewer=user,
            result_resource_id=int(env.id),
        )
    for key, value in data.items():
        setattr(env, key, value)
    await db.commit()
    if completed_approvals:
        from agent_eval.services.asset_collaboration import (
            notify_completed_asset_approvals,
        )

        await notify_completed_asset_approvals(completed_approvals, user)
    env = await _get_env(db, env_id, user)
    return env_to_out(env, reveal=_can_reveal_env_secret(user, env))


@router.delete(
    "/{env_id}",
    response_model=MessageResponse,
    summary="删除环境",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def delete_environment(
    env_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    env = await _get_env(db, env_id, user, write=True)
    # 引用保护：被用例或任务引用的环境不能物理删除，否则历史任务与环境变量
    # 将无法解析；如需下线请改用「更新环境」调整配置。
    case_count = (
        await db.execute(
            select(func.count())
            .select_from(TestCase)
            .where(TestCase.environment_id == env_id, TestCase.deleted_at.is_(None))
        )
    ).scalar_one()
    task_count = (
        await db.execute(
            select(func.count())
            .select_from(BatchTask)
            .where(BatchTask.environment_id == env_id)
        )
    ).scalar_one()
    if case_count or task_count:
        raise ConflictError(
            f"环境 {env.code} 已被引用（用例 {case_count} 处、任务 {task_count} 处），无法删除"
        )
    await db.delete(env)
    await db.commit()
    return MessageResponse(message=f"环境 {env.code} 已删除")


@router.get(
    "/{env_id}/variables", response_model=list[EnvVariableOut], summary="环境变量池"
)
async def list_variables(
    env_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[EnvVariableOut]:
    # 负责人可查看他人 PERSONAL 环境的变量元数据（值全部掩码，见 _can_reveal_env_secret）
    env = await _get_env(db, env_id, user, allow_owner_metadata=True)
    reveal = _can_reveal_env_secret(user, env)
    return [env_variable_to_out(item, reveal=reveal) for item in env.variables]


@router.put(
    "/{env_id}/variables",
    response_model=list[EnvVariableOut],
    summary="批量覆盖环境变量池",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def replace_variables(
    env_id: int,
    payload: VariableBatchUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[EnvVariableOut]:
    env = await _get_env(db, env_id, user, write=True)
    existing = {item.key: item for item in env.variables}
    incoming_keys = {item.key for item in payload.variables}
    for key, item in existing.items():
        if key not in incoming_keys:
            await db.delete(item)
    for item in payload.variables:
        current = existing.get(item.key)
        if current is None:
            env.variables.append(
                EnvironmentVariable(
                    key=item.key,
                    value_encrypted=encrypt_value(item.value or ""),
                    is_secret=item.is_secret,
                    description=item.description,
                )
            )
        else:
            # 掩码值视为未修改，避免前端回写掩码覆盖真实密钥；
            # 已回显明文时按明文比较，允许保存包含 * 的真实值。
            value_replaced = False
            if item.value is not None:
                current_plain = decrypt_value(current.value_encrypted) or ""
                if not (
                    item.value == mask_value(current_plain)
                    and item.value != current_plain
                ):
                    current.value_encrypted = encrypt_value(item.value)
                    value_replaced = True
            if (
                current.is_secret
                and not item.is_secret
                and not value_replaced
                and not _can_reveal_env_secret(user, env)
            ):
                raise ForbiddenError(
                    "无环境密钥读取权限时不能将已有密钥变量降级为明文变量"
                )
            current.is_secret = item.is_secret
            current.description = item.description
    await db.commit()
    env = await _get_env(db, env_id, user)
    reveal = _can_reveal_env_secret(user, env)
    return [env_variable_to_out(item, reveal=reveal) for item in env.variables]


@router.post(
    "/{env_id}/health-check", response_model=HealthCheckResult, summary="接口连通性探活"
)
async def health_check(
    env_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> HealthCheckResult:
    env = await _get_env(db, env_id, user)
    ctx = EnvContext.from_orm(env)
    # 外部网络 I/O 前释放数据库只读事务，避免慢接口占满连接池。
    await db.rollback()
    # P0-04：发起外发请求前完整校验目标（scheme / DNS 解析出的全部 IP / 放行网段）
    await assert_url_allowed(ctx.base_url, field="base_url")
    adapter = TargetApiAdapter(ctx)
    try:
        ok, status_code, latency, message = await adapter.health_check()
    finally:
        adapter.close()
    env = await _get_env(db, env_id, user)
    env.last_health_status = "UP" if ok else "DOWN"
    env.last_health_latency_ms = latency
    env.last_health_at = now()
    env.last_health_message = message[:1000]
    await db.commit()
    return HealthCheckResult(
        ok=ok,
        status_code=status_code,
        latency_ms=latency,
        message=message,
        checked_at=env.last_health_at,
    )


@router.get("/{env_id}/usage", response_model=EnvironmentUsage, summary="环境引用影响面")
async def environment_usage(
    env_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> EnvironmentUsage:
    await _get_env(db, env_id, user, allow_owner_metadata=True)
    case_count = (
        await db.execute(
            select(func.count())
            .select_from(TestCase)
            .where(TestCase.environment_id == env_id, TestCase.deleted_at.is_(None))
        )
    ).scalar_one()
    task_count = (
        await db.execute(
            select(func.count()).select_from(BatchTask).where(BatchTask.environment_id == env_id)
        )
    ).scalar_one()
    return EnvironmentUsage(
        environment_id=env_id, case_count=int(case_count), task_count=int(task_count)
    )


# ---------------------------------------------------------------------- #
# 请求报文预览（接口配置页使用）
# ---------------------------------------------------------------------- #
_CORE_RUNTIME_VARIABLES = {
    "query",
    "session_id",
    "history",
    "history_text",
    "turn",
    "timestamp_iso",
}
_EXTENDED_RUNTIME_VARIABLES = {
    "timestamp_s",
    "timestamp_ms",
    "date",
    "datetime",
    "request_id",
    "request_id_hex",
    "env_code",
    "env_name",
    "history_count",
    "is_first_turn",
    "prev_query",
    "prev_answer",
}
_RUNTIME_VARIABLES = _CORE_RUNTIME_VARIABLES | _EXTENDED_RUNTIME_VARIABLES


def _prehook_variables(ctx: EnvContext) -> list[str]:
    """前置接口执行后会注入的变量名（兼容单步与多步）。"""
    hooks: list[dict] = []
    if isinstance(ctx.pre_hooks, list) and ctx.pre_hooks:
        hooks = [item for item in ctx.pre_hooks if isinstance(item, dict)]
    elif ctx.pre_hook:
        hooks = [ctx.pre_hook]
    names: list[str] = []
    for hook in hooks:
        if not hook.get("enabled", True):
            continue
        extract = hook.get("extract") or {}
        if extract:
            names.extend(str(key) for key in extract)
        else:
            names.append(str(hook.get("token_var") or "auth_token"))
    return list(dict.fromkeys(names))


def _preview_query(case: TestCase) -> str:
    if case.query:
        return case.query
    if case.initial_query:
        return case.initial_query
    turns = case.turns or []
    if turns and isinstance(turns[0], dict):
        return str(turns[0].get("query") or "")
    return "示例提问"


def _template_placeholders(template: Any) -> list[str]:
    if isinstance(template, str):
        return find_variables(template)
    return find_variables(json.dumps(template or {}, ensure_ascii=False))


def _variable_origins(
    ctx: EnvContext, case_vars: dict[str, Any], mode: str
) -> dict[str, str]:
    names: list[str] = []
    for template in (ctx.headers_template, ctx.body_template or DEFAULT_BODY_TEMPLATE):
        for name in _template_placeholders(template):
            if name not in names:
                names.append(name)
    origins: dict[str, str] = {}
    prehook_names = _prehook_variables(ctx)
    for name in names:
        if name == "session_id":
            origins[name] = "SESSION"
        elif name in _CORE_RUNTIME_VARIABLES:
            origins[name] = "RUNTIME"
        elif name in case_vars:
            origins[name] = "CASE"
        elif name in prehook_names:
            origins[name] = "PREHOOK"
        elif name in ctx.variables:
            origins[name] = "ENV"
        elif name in _EXTENDED_RUNTIME_VARIABLES:
            origins[name] = "RUNTIME"
        else:
            origins[name] = "MISSING"
    return origins


def _render_preview_request(
    ctx: EnvContext,
    case_vars: dict[str, Any],
    query: str,
    session_id: str | None,
    *,
    mask_keys: set[str] | None = None,
    history: list[dict[str, str]] | None = None,
    turn: int = 1,
) -> tuple[dict[str, Any], Any, list[str], list[str]]:
    """用环境模板 + 用例变量渲染一次请求（不发起真实前置接口）。"""
    variables: dict[str, Any] = build_runtime_extra_variables(
        env=ctx, history=history or [], turn=int(turn)
    )
    variables.update(ctx.variables)
    if mask_keys:
        for key in mask_keys:
            if key in variables and isinstance(variables[key], str):
                variables[key] = mask_value(variables[key]) or "***"
    variables.update(case_vars)
    variables.setdefault("request_variables", dict(case_vars))
    for name in _prehook_variables(ctx):
        # 预览不发起真实前置请求，用占位值让模板可完整渲染
        variables.setdefault(name, f"<前置接口注入:{name}>")
    variables.update(
        {
            "query": query,
            "session_id": session_id or "",
            "history": format_history(history or [], style="messages"),
            "history_text": format_history(history or [], style="text"),
            "turn": int(turn),
            "timestamp_iso": now_iso(),
        }
    )

    header_missing: list[str] = []
    header_errors: list[str] = []
    headers = render_structure(
        ctx.headers_template or {}, variables, header_missing, header_errors
    )
    # 与真实执行一致：配置了 Basic 鉴权且模板未显式覆盖时，补充 Authorization 头
    if not any(str(key).lower() == "authorization" for key in (headers or {})):
        auth_header = basic_auth_header(ctx.basic_username, ctx.basic_password)
        if auth_header:
            headers = dict(headers or {})
            headers["Authorization"] = auth_header
    missing: list[str] = list(header_missing)
    errors: list[str] = list(header_errors)
    body = render_body_template(
        ctx.body_template or dict(DEFAULT_BODY_TEMPLATE), variables, missing, errors
    )
    return headers or {}, body, missing, errors


@router.post(
    "/{env_id}/preview",
    response_model=EnvPreviewResponse,
    summary="请求报文预览（选示例用例带入变量）",
)
async def preview_request(
    env_id: int,
    payload: EnvPreviewRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> EnvPreviewResponse:
    """只读预览：用示例用例的请求变量与会话绑定配置渲染一次请求报文。"""
    if PermissionCode.CASE_READ.value not in user.permissions:
        raise ForbiddenError("使用示例用例预览请求报文需要 case:read 权限")
    env = await _get_env(db, env_id, user)
    case = await db.get(TestCase, payload.case_id)
    if case is None or case.deleted_at is not None:
        raise NotFoundError("示例用例不存在或已删除")

    ctx = EnvContext.from_orm(env)
    secret_keys = (
        {item.key for item in env.variables if item.is_secret}
        if not _can_reveal_env_secret(user, env)
        else None
    )
    case_vars = normalize_request_variables(case.request_variables) or {}
    mode = resolve_session_mode(ctx.session_mode)
    preview_turn = max(1, int(payload.turn or 1))
    history_list: list[dict[str, str]] = [
        {"role": msg.role, "content": msg.content} for msg in (payload.history or [])
    ]
    # 预览 T2+ 且未手动传入 history 时，自动注入一条样例历史和模拟 session_id，直观核对续聊报文
    if preview_turn >= 2 and not history_list:
        first_q = _preview_query(case)
        history_list = [
            {"role": "user", "content": first_q},
            {"role": "assistant", "content": "<第 1 轮 Agent 示例回复>"},
        ]
    turns = case.turns or []
    if (
        preview_turn >= 2
        and isinstance(turns, list)
        and len(turns) >= preview_turn
        and isinstance(turns[preview_turn - 1], dict)
        and str(turns[preview_turn - 1].get("query") or "").strip()
    ):
        query = str(turns[preview_turn - 1]["query"]).strip()
    else:
        query = _preview_query(case)
    if payload.session_id is not None and payload.session_id.strip():
        session_id = payload.session_id.strip()
    elif preview_turn >= 2 and mode == "SERVER_RETURNED":
        session_id = "<第 1 轮服务端返回的 session_id>"
    else:
        session_id = init_session_id(mode, None)
    headers, body, missing, errors = _render_preview_request(
        ctx,
        case_vars,
        query,
        session_id,
        mask_keys=secret_keys,
        history=history_list,
        turn=preview_turn,
    )

    warnings: list[str] = []
    unique_errors = list(dict.fromkeys(errors))
    if unique_errors:
        warnings.append(f"模板表达式错误：{'；'.join(unique_errors)}")
    unique_missing = list(dict.fromkeys(missing))
    if unique_missing:
        warnings.append(f"模板占位符缺少变量：{', '.join(unique_missing)}")
    if ctx.basic_username:
        warnings.append("已启用 Basic 鉴权，预览中 Authorization 头已掩码显示")
    if ctx.mtls_enabled:
        warnings.append("已启用 mTLS 双向证书认证，预览不展示证书与私钥内容")

    return EnvPreviewResponse(
        headers=_sanitize_headers({str(k): str(v) for k, v in (headers or {}).items()}),
        body=body,
        origins=_variable_origins(ctx, case_vars, mode),
        session_mode_resolved=mode,
        session_id=session_id,
        query=query,
        turn=preview_turn,
        warnings=warnings,
    )


@router.post(
    "/{env_id}/debug-chat",
    response_model=EnvDebugChatResult,
    summary="调试发送单条消息（不落库）",
)
async def debug_chat(
    env_id: int,
    payload: EnvDebugChatRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> EnvDebugChatResult:
    """探活调试：选一条用例或直接输入消息直发目标环境，仅回显报文，不写执行记录。"""
    if payload.case_id is not None and PermissionCode.CASE_READ.value not in user.permissions:
        raise ForbiddenError("使用示例用例调试发送消息需要 case:read 权限")
    env = await _get_env(db, env_id, user)
    case: TestCase | None = None
    if payload.case_id is not None:
        case = await db.get(TestCase, payload.case_id)
        if case is None or case.deleted_at is not None:
            raise NotFoundError("调试用例不存在或已删除")

    ctx = EnvContext.from_orm(env)
    # 事务释放（下方 rollback）后 ORM 属性不可再懒加载，提前快照并发治理所需字段
    env_project_id = int(env.project_id) if env.project_id is not None else None
    env_max_concurrency = int(env.max_concurrency or 0)
    env_timeout_seconds = float(env.timeout_seconds or 60.0)
    env_id_value = int(env.id)
    secret_keys = (
        {item.key for item in env.variables if item.is_secret}
        if not _can_reveal_env_secret(user, env)
        else None
    )
    case_vars = normalize_request_variables(case.request_variables) if case is not None else {}
    case_vars = case_vars or {}
    # ARCH-006：试跑临时变量（如 ToC 临时账号）优先覆盖用例 request_variables，不落库
    if payload.debug_variables:
        case_vars = {**case_vars, **{str(k): str(v) for k, v in payload.debug_variables.items()}}
    mode = resolve_session_mode(ctx.session_mode)
    query = (payload.query or "").strip() or (_preview_query(case) if case is not None else "")
    if not query:
        raise ValidationError("调试消息内容不能为空")
    history_list: list[dict[str, str]] = [
        {"role": msg.role, "content": msg.content} for msg in (payload.history or [])
    ]
    current_turn = max(1, int(payload.turn or (len(history_list) // 2 + 1)))
    if payload.session_id is not None and payload.session_id.strip():
        session_id: str | None = payload.session_id.strip()
    else:
        session_id = init_session_id(mode, None)
    # 已解密密钥（变量 / BasicAuth / mTLS / 模板敏感字面量）不得回显：须在释放事务前计算
    secret_values = _env_secret_values(env)
    if payload.debug_variables:
        secret_values |= {str(value) for value in payload.debug_variables.values() if value}
    # 发起外部调试请求前释放数据库事务连接
    await db.rollback()
    # P0-04：调试接口会全量回显响应，必须在发请求前拦截内网 / 元数据地址
    await assert_url_allowed(ctx.base_url, field="base_url")
    pre_hook_path = (ctx.pre_hook or {}).get("path") if isinstance(ctx.pre_hook, dict) else None
    assert_relative_path(pre_hook_path, field="pre_hook.path")

    # 无论本次调用成败，都回显渲染后的请求报文，便于排查模板/鉴权/变量问题
    headers, body, _, _ = _render_preview_request(
        ctx,
        case_vars,
        query,
        session_id,
        mask_keys=secret_keys,
        history=history_list,
        turn=current_turn,
    )
    request_preview = {
        "method": ctx.api_method,
        "url": ctx.chat_url,
        "headers": _sanitize_headers({str(k): str(v) for k, v in (headers or {}).items()}),
        "body": body,
    }

    adapter = TargetApiAdapter(ctx)
    started = time.perf_counter()
    result: Any = None
    ok = True
    message = "调试消息发送成功"
    # 调试发送消息与批量任务共用项目 / 环境并发槽位，持有至本次目标请求结束；
    # TTL 按环境接口超时推导，调用未结束时槽位不会提前过期。
    try:
        async with debug_concurrency_slots(
            project_id=env_project_id,
            environment_id=env_id_value,
            environment_limit=env_max_concurrency,
            holder=build_debug_holder("debug-chat", env_id_value),
            ttl_seconds=env_timeout_seconds + 30.0,
            wait_seconds=float(settings.debug_slot_wait_seconds),
        ) as acquired:
            if not acquired:
                raise AppError(
                    "当前项目 / 环境并发已满（含批量任务与其他调试），请稍后再试",
                    code="DEBUG_CONCURRENCY_LIMIT",
                    status_code=429,
                )
            result = await adapter.chat(
                query=query,
                session_id=session_id,
                history=history_list,
                extra_variables=case_vars,
            )
    except TargetApiError as exc:
        ok = False
        message = str(exc)
    except AppError:
        raise
    except Exception as exc:
        ok = False
        message = f"{type(exc).__name__}: {exc}"
    finally:
        secret_values |= adapter.sensitive_values
        # aclose 可能被取消打断；close 清理 mTLS 临时文件必须无条件执行。
        try:
            await adapter.aclose()
        finally:
            adapter.close()
    if result is not None and result.request_payload and not secret_keys:
        # 仅在无敏感变量或具备密钥读取权限时，才用真实发送报文覆盖脱敏预览
        request_preview = result.request_payload
    latency = (
        result.latency_ms if result is not None else round((time.perf_counter() - started) * 1000, 2)
    )
    # 已解密密钥（变量 / BasicAuth / mTLS / 模板敏感字面量）不得回显：响应统一 redact_secrets
    payload_out = EnvDebugChatResult(
        ok=ok,
        message=message,
        persisted=False,
        query=query,
        turn=current_turn,
        latency_ms=latency,
        status_code=result.status_code if result is not None else None,
        session_mode_resolved=mode,
        session_id=(
            session_updates_from_response(mode, session_id, result.session_id)
            if result is not None
            else session_id
        ),
        final_answer=(result.final_answer or None) if result is not None else None,
        intent=result.intent if result is not None else None,
        generated_sql=result.generated_sql if result is not None else None,
        api_params=result.api_params if result is not None else None,
        raw_db_data=result.raw_db_data if result is not None else None,
        tool_calls=result.tool_calls if result is not None else None,
        request_preview=request_preview,
        response=dict(result.response_payload or {}) if result is not None else {},
    ).model_dump()
    if secret_values:
        payload_out = redact_secrets(payload_out, secret_values)
    return EnvDebugChatResult(**payload_out)

@router.post(
    "/{env_id}/archive",
    response_model=EnvironmentOut,
    summary="归档环境",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def archive_environment(
    env_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> EnvironmentOut:
    # 本人 / 平台管理员 / 持有 project:manage 的项目负责人可归档他人的 PERSONAL 环境
    env = await _get_env(db, env_id, user, write=True, allow_owner_metadata=True)
    env.is_archived = True
    await db.commit()
    env = await _get_env(db, env_id, user, allow_owner_metadata=True)
    return env_to_out(env, reveal=_can_reveal_env_secret(user, env))


@router.post(
    "/{env_id}/unarchive",
    response_model=EnvironmentOut,
    summary="取消归档环境",
    dependencies=[Depends(require_permission("environment:write"))],
)
async def unarchive_environment(
    env_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> EnvironmentOut:
    # 本人 / 平台管理员 / 持有 project:manage 的项目负责人可取消归档他人的 PERSONAL 环境
    env = await _get_env(db, env_id, user, write=True, allow_owner_metadata=True)
    env.is_archived = False
    await db.commit()
    env = await _get_env(db, env_id, user, allow_owner_metadata=True)
    return env_to_out(env, reveal=_can_reveal_env_secret(user, env))


def _assert_cross_stage_flags(env: Environment, data: dict[str, Any], user: CurrentUser) -> None:
    """``allow_dev_debug`` 仅 QA 共享环境维护者可开；``share_template_in_domain`` 仅本人个人环境可开。

    可见性以本次请求的**目标状态**（``data["visibility"]``，缺省沿用库中值）判断，
    与同一次 PUT 内的 ``PERSONAL <-> SHARED`` 翻转保持一致。
    """
    target_visibility = data.get("visibility") or env.visibility
    if data.get("allow_dev_debug"):
        if not (current_project_stage_var.get() == "QA" and target_visibility == "SHARED"):
            raise ForbiddenError("仅 QA 阶段的共享环境可以开启 allow_dev_debug（供同域 DEV 单条调试）")
        if "env:manage_shared" not in effective_permissions(user):
            raise ForbiddenError("开启 allow_dev_debug 需要 env:manage_shared 权限")
    if (
        data.get("share_template_in_domain")
        and env.visibility == "PERSONAL"
        and env.owner_user_id != user.id
        and not is_platform_admin(user)
    ):
        raise ForbiddenError("只能将本人创建的个人环境共享为域协议模板")


def _assert_visibility_transition(env: Environment, data: dict[str, Any], user: CurrentUser) -> None:
    """QA 共享环境创建 / 翻转绕过封堵（P0-05）。

    - 切换为 ``SHARED``（QA 阶段）强检 ``env:manage_shared``，并清空 ``owner_user_id``；
    - 切换为 ``PERSONAL`` 强制 ``allow_dev_debug=False`` 且归属当前用户；
    - 同一次请求把 ``allow_dev_debug`` 置真时，要求切换后的可见性满足 QA SHARED。
    """
    stage = current_project_stage_var.get()
    target_visibility = data.get("visibility", env.visibility) or env.visibility
    perms = effective_permissions(user)
    if "visibility" in data and data["visibility"] is not None and data["visibility"] != env.visibility:
        if data["visibility"] == "SHARED":
            if stage == "QA":
                if "env:manage_shared" not in perms:
                    raise ForbiddenError("QA 共享环境仅允许团队专家及以上创建或切换")
            elif (
                env.visibility == "PERSONAL"
                and env.owner_user_id != user.id
                # AUDIT-060：DEV 阶段禁止任意写权成员把他人 PERSONAL 环境私自公开为 SHARED。
                and not (
                    is_platform_admin(user)
                    or "env:manage_shared" in perms
                    or "project:manage" in perms
                )
            ):
                raise ForbiddenError("仅环境归属人或项目管理员可将个人环境转为共享")
            data["owner_user_id"] = None
        else:
            data["owner_user_id"] = user.id
            data["allow_dev_debug"] = False
    if data.get("allow_dev_debug") and not (stage == "QA" and target_visibility == "SHARED"):
        raise ForbiddenError("仅 QA 阶段的共享环境可以开启 allow_dev_debug（供同域 DEV 单条调试）")
    if data.get("share_template_in_domain") and target_visibility != "PERSONAL":
        # SHARED 环境天然可作为模板；该开关仅对个人环境有意义，避免状态混淆
        data["share_template_in_domain"] = False