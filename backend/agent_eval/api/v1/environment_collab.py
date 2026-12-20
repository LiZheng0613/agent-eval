"""环境跨阶段协作双通道（ARCH-001 §4.4）。

独立路由模块：这些端点必须先于 ``/environments/{env_id}`` 注册，避免被动态段抢占匹配。
"""

from __future__ import annotations

import copy
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from agent_eval.api.v1.environments import (
    _can_reveal_env_secret,
    _env_secret_values,
    _get_env,
    _preview_query,
    _render_preview_request,
    _sanitize_headers,
    _url_candidates,
)
from agent_eval.api.v1.serializers import env_to_out
from agent_eval.core.audit import write_audit
from agent_eval.core.authz import (
    effective_permissions,
    get_current_project,
    is_platform_admin,
    require_module_access,
    require_permission,
)
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, current_project_stage_var, current_project_var
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    TargetApiError,
    ValidationError,
)
from agent_eval.core.net_guard import assert_relative_path, assert_url_allowed, assert_url_syntax
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.secret_masker import (
    is_placeholder,
    mask_cookies_template,
    mask_mapping,
    mask_nested,
    mask_pre_hook,
    merge_placeholders,
)
from agent_eval.core.security import get_current_user
from agent_eval.db.session import get_db, temporary_bypass_rls
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.schemas.case import normalize_request_variables
from agent_eval.schemas.environment import EnvDebugChatRequest, EnvDebugChatResult, EnvironmentOut
from agent_eval.services.adapter.renderer import format_history  # noqa: F401 - 保持与主模块一致的渲染依赖
from agent_eval.services.adapter.session import (
    init_session_id,
    resolve_session_mode,
    session_updates_from_response,
)
from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.engine.debug_slot import build_debug_holder, debug_concurrency_slots

router = APIRouter(
    prefix="/environments",
    tags=["环境配置"],
    dependencies=[
        Depends(get_current_project),
        Depends(require_module_access("environment:read", ("environment:write",))),
    ],
)


_PROTOCOL_FIELDS: tuple[str, ...] = (
    "api_method",
    "api_path",
    "is_stream",
    "session_mode",
    "headers_template",
    "body_template",
    "extractors",
    "pre_hook",
    "pre_hooks",
    "cookies_template",
    "health_path",
    "timeout_seconds",
    "verify_ssl",
)


def _assert_cross_stage_flags(env: Environment, data: dict[str, Any], user: CurrentUser) -> None:
    """``allow_dev_debug`` 仅 QA 共享环境维护者可开；``share_template_in_domain`` 仅本人个人环境或本项目共享环境可开。"""
    if data.get("allow_dev_debug"):
        if not (current_project_stage_var.get() == "QA" and env.visibility == "SHARED"):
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


async def _sibling_projects(db: AsyncSession, domain_id: int, exclude_project_id: int) -> list[Project]:
    return list(
        (
            await db.execute(
                select(Project).where(
                    Project.domain_id == domain_id,
                    Project.id != exclude_project_id,
                    Project.is_active.is_(True),
                )
            )
        ).scalars().all()
    )


@router.get("/domain-debug-targets", summary="同域 QA 可单条调试的共享环境（仅摘要，无密钥）")
async def domain_debug_targets(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    """通道 A：DEV 空间仅返回同域 QA 开启 ``allow_dev_debug=True`` 的共享环境摘要（不含地址、密钥与内网配置）。"""
    project = current_project_var.get()
    if project is None or (project.stage or "").upper() != "DEV":
        raise ForbiddenError("仅 DEV 阶段空间可以查看同域 QA 调试代理目标")
    if PermissionCode.CASE_DEBUG.value not in effective_permissions(user):
        raise ForbiddenError("查看 QA 调试代理目标需要 case:debug 权限")
    siblings = await _sibling_projects(db, project.domain_id, project.id)
    if not siblings:
        return []
    async with temporary_bypass_rls(db):
        rows = (
            await db.execute(
                select(Environment)
                .where(
                    Environment.project_id.in_([item.id for item in siblings]),
                    Environment.is_active.is_(True),
                    Environment.is_archived.is_(False),
                    Environment.visibility == "SHARED",
                    Environment.allow_dev_debug.is_(True),
                )
                .order_by(Environment.id)
            )
        ).scalars().all()
    owner = {item.id: item for item in siblings}
    return [
        {
            "id": row.id,
            "code": row.code,
            "name": row.name,
            "stage": "QA",
            "project_id": row.project_id,
            "project_code": owner[int(row.project_id)].code if row.project_id in owner else None,
            "allow_dev_debug": True,
            "note": "[同域 QA · 仅单条调试]",
        }
        for row in rows
    ]


async def _load_domain_debug_env(db: AsyncSession, env_id: int, user: CurrentUser) -> tuple[Environment, Project]:
    """受控加载同域 QA ``allow_dev_debug`` 环境：仅 DEV 空间 + 单条调试，响应必须脱敏。"""
    project = current_project_var.get()
    if project is None or (project.stage or "").upper() != "DEV":
        raise ForbiddenError("仅 DEV 阶段空间可以通过代理调试同域 QA 环境")
    if PermissionCode.CASE_DEBUG.value not in effective_permissions(user):
        raise ForbiddenError("代理调试需要 case:debug 权限")
    async with temporary_bypass_rls(db):
        env = (
            await db.execute(
                select(Environment)
                .options(selectinload(Environment.variables))
                .where(
                    Environment.id == env_id,
                    Environment.visibility == "SHARED",
                    Environment.is_active.is_(True),
                    Environment.is_archived.is_(False),
                    Environment.allow_dev_debug.is_(True),
                )
            )
        ).scalar_one_or_none()
        if env is None or env.project_id is None:
            raise NotFoundError("环境不存在或未开启同域调试代理")
        owner_project = await db.get(Project, int(env.project_id))
        if owner_project is None or owner_project.domain_id != project.domain_id or owner_project.stage != "QA":
            raise ForbiddenError("环境不属于同域 QA 阶段，禁止代理调试")
    return env, owner_project


class DomainDebugChatRequest(EnvDebugChatRequest):
    """同域 QA 单条代理调试：字段与单条调试一致，服务端受控代发并脱敏。"""


@router.post("/domain-debug/{env_id}/debug-chat", response_model=EnvDebugChatResult, summary="同域 QA 环境单条代理调试（脱敏，不落库）")
async def domain_debug_chat(
    env_id: int,
    payload: DomainDebugChatRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """通道 A：由服务端受控代发单条请求；响应经 ``redact_secrets`` 脱敏；记录归属 DEV SANDBOX（不落 QA 统计）。"""
    env, owner_project = await _load_domain_debug_env(db, env_id, user)
    case: TestCase | None = None
    if payload.case_id is not None:
        case = await db.get(TestCase, payload.case_id)
        if case is None or case.deleted_at is not None or case.project_id != (current_project_var.get().id if current_project_var.get() else None):
            raise NotFoundError("调试用例不存在或不属于当前 DEV 项目")
    ctx = EnvContext.from_orm(env)
    # 事务释放（下方 rollback）后 ORM 属性不可再懒加载，提前快照并发治理所需字段
    env_max_concurrency = int(env.max_concurrency or 0)
    env_timeout_seconds = float(env.timeout_seconds or 60.0)
    env_id_value = int(env.id)
    # 铁律 2：严禁查看 / 编辑 QA 配置与任何密钥——所有已知密钥值全部脱敏
    secret_values: set[str] = _env_secret_values(env)
    if payload.debug_variables:
        secret_values |= {str(value) for value in payload.debug_variables.values() if value}
    # QA 内网地址（host / netloc / 完整 URL）同样不得出现在响应中
    for candidate in _url_candidates(ctx.base_url):
        secret_values.add(candidate)
    case_vars = (normalize_request_variables(case.request_variables) if case is not None else {}) or {}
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
    headers, body, _, _ = _render_preview_request(
        ctx,
        case_vars,
        query,
        session_id,
        mask_keys={item.key for item in env.variables if item.is_secret},
        history=history_list,
        turn=current_turn,
    )
    request_preview = redact_secrets(
        {
            "method": ctx.api_method,
            "url": "***" if ctx.chat_url else ctx.chat_url,
            "headers": _sanitize_headers({str(k): str(v) for k, v in (headers or {}).items()}),
            "body": body,
        },
        secret_values,
    )
    write_audit(
        db,
        project_id=current_project_var.get().id if current_project_var.get() else None,
        domain_id=owner_project.domain_id,
        user=user,
        action="environment.domain_debug_proxy",
        resource="environment",
        resource_id=env.id,
        detail={"source": "SANDBOX", "owner_project_id": owner_project.id, "stage": "DEV"},
    )
    await db.commit()
    await db.rollback()
    await assert_url_allowed(ctx.base_url, field="base_url")
    # 前置接口路径必须是相对路径，禁止借 pre_hook 把代理请求发往其他主机
    assert_relative_path((ctx.pre_hook or {}).get("path") if isinstance(ctx.pre_hook, dict) else None, field="pre_hook.path")
    adapter = TargetApiAdapter(ctx)
    result: Any = None
    ok = True
    message = "同域 QA 环境调试消息发送成功（已脱敏）"
    # 代理调试同样借用 QA 环境槽位与当前 DEV 项目槽位，与批量任务共享承载力
    current_project = current_project_var.get()
    try:
        async with debug_concurrency_slots(
            project_id=int(current_project.id) if current_project else None,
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
        try:
            await adapter.aclose()
        finally:
            adapter.close()
    latency = result.latency_ms if result is not None else None
    # 错误信息可能回显目标地址 / 模板变量值，统一脱敏
    message = str(redact_secrets(message, secret_values))
    return redact_secrets(
        EnvDebugChatResult(
            ok=ok,
            message=message,
            persisted=False,
            query=query,
            turn=current_turn,
            latency_ms=latency,
            status_code=result.status_code if result is not None else None,
            session_mode_resolved=mode,
            session_id=(session_updates_from_response(mode, session_id, result.session_id) if result is not None else session_id),
            final_answer=(result.final_answer or None) if result is not None else None,
            intent=result.intent if result is not None else None,
            generated_sql=result.generated_sql if result is not None else None,
            api_params=result.api_params if result is not None else None,
            raw_db_data=result.raw_db_data if result is not None else None,
            tool_calls=result.tool_calls if result is not None else None,
            request_preview=request_preview,
            response=dict(result.response_payload or {}) if result is not None else {},
        ).model_dump(),
        secret_values,
    )


@router.get("/domain-templates", summary="同域对端可克隆的脱敏协议模板")
async def domain_templates(
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[dict]:
    """通道 B：列出同域对端的 SHARED 环境（及显式共享的个人环境）脱敏协议模板（无 base_url / 密钥 / 证书）。"""
    project = current_project_var.get()
    if project is None:
        raise ValidationError("缺少项目上下文")
    siblings = await _sibling_projects(db, project.domain_id, project.id)
    if not siblings:
        return []
    async with temporary_bypass_rls(db):
        rows = (
            await db.execute(
                select(Environment)
                .where(
                    Environment.project_id.in_([item.id for item in siblings]),
                    _visible_template_condition(),
                )
                .order_by(Environment.id)
            )
        ).scalars().all()
    owner = {item.id: item for item in siblings}
    return [
        {
            "id": row.id,
            "code": row.code,
            "name": row.name,
            "description": row.description,
            "stage": owner[int(row.project_id)].stage if row.project_id in owner else None,
            "project_code": owner[int(row.project_id)].code if row.project_id in owner else None,
            "visibility": row.visibility,
            "api_method": row.api_method,
            "api_path": row.api_path,
            "is_stream": row.is_stream,
            "session_mode": row.session_mode,
            "headers_template": mask_mapping(row.headers_template),
            "body_template": mask_nested(copy.deepcopy(row.body_template)),
            "extractors": row.extractors,
            "pre_hook": mask_pre_hook(row.pre_hook),
            "timeout_seconds": row.timeout_seconds,
            "verify_ssl": row.verify_ssl,
            "variable_keys": [item.key for item in row.variables],
            "secret_variable_keys": [item.key for item in row.variables if item.is_secret],
        }
        for row in rows
    ]


class CloneTemplateRequest(BaseModel):
    template_id: int
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    description: str | None = None
    base_url: str | None = None


class SyncProtocolRequest(BaseModel):
    template_id: int


def _protocol_payload(source: Environment) -> dict[str, Any]:
    """对端协议字段的脱敏副本：仅保留 ``{{var}}`` 占位符与非敏感结构，敏感字面量一律置为 ``***``。

    ``headers_template`` 经 ``mask_mapping``、``pre_hook`` 经 ``mask_pre_hook``、``body_template``
    经 ``mask_nested`` 处理：敏感键名（Authorization / token / password / cookie ...）下的明文值
    全部剥离为占位符，由克隆方填入本阶段凭据；非敏感协议结构原样保留。
    """
    data = {field: getattr(source, field) for field in _PROTOCOL_FIELDS}
    data["pre_hook"] = mask_pre_hook(copy.deepcopy(source.pre_hook)) if isinstance(source.pre_hook, dict) else None
    data["pre_hooks"] = mask_pre_hook(copy.deepcopy(source.pre_hooks)) if isinstance(source.pre_hooks, list) else None
    data["cookies_template"] = mask_cookies_template(copy.deepcopy(source.cookies_template))
    data["headers_template"] = mask_mapping(copy.deepcopy(source.headers_template))
    data["body_template"] = mask_nested(copy.deepcopy(source.body_template))
    data["extractors"] = copy.deepcopy(source.extractors)
    return data


def _strip_masked_placeholders(value: Any) -> Any:
    """新建克隆时把 ``***`` 占位符彻底剥离（不把星号写进新环境）。"""
    if isinstance(value, dict):
        return {key: _strip_masked_placeholders(item) for key, item in value.items() if not is_placeholder(item)}
    if isinstance(value, list):
        return [_strip_masked_placeholders(item) for item in value]
    return value


def _merge_pre_hook_placeholders(incoming: Any, existing: Any) -> Any:
    """协议同步时 pre_hook / pre_hooks 中的 ``***`` 占位符沿用本环境原值；无原值则剥离。"""
    if isinstance(incoming, list):
        base_list = existing if isinstance(existing, list) else []
        base_by_key: dict[str, Any] = {}
        for index, item in enumerate(base_list):
            if isinstance(item, dict):
                base_by_key[str(item.get("step_id") or index)] = item
        merged_steps: list[Any] = []
        for index, item in enumerate(incoming):
            if not isinstance(item, dict):
                merged_steps.append(item)
                continue
            base = base_by_key.get(str(item.get("step_id") or index)) or {}
            step = dict(item)
            step["headers"] = _strip_masked_placeholders(
                merge_placeholders(item.get("headers") or {}, base.get("headers") or {})
            )
            step["body"] = _strip_masked_placeholders(
                merge_placeholders(item.get("body"), base.get("body"))
            )
            step["cookies"] = _strip_masked_placeholders(
                merge_placeholders(item.get("cookies") or {}, base.get("cookies") or {})
            )
            merged_steps.append(step)
        return merged_steps
    if not isinstance(incoming, dict):
        return incoming
    merged = dict(incoming)
    base = existing if isinstance(existing, dict) else {}
    merged["headers"] = _strip_masked_placeholders(merge_placeholders(incoming.get("headers") or {}, base.get("headers") or {}))
    merged["body"] = _strip_masked_placeholders(merge_placeholders(incoming.get("body"), base.get("body")))
    if isinstance(incoming.get("cookies"), dict):
        merged["cookies"] = _strip_masked_placeholders(
            merge_placeholders(incoming.get("cookies") or {}, base.get("cookies") or {})
        )
    return merged


def _visible_template_condition():
    """可作为对端协议模板的环境：活跃，且为 SHARED 或显式勾选共享的 PERSONAL。"""
    return and_(
        Environment.is_active.is_(True),
        Environment.is_archived.is_(False),
        or_(
            Environment.visibility == "SHARED",
            and_(Environment.visibility == "PERSONAL", Environment.share_template_in_domain.is_(True)),
        ),
    )


async def _load_cross_stage_template(
    db: AsyncSession, template_id: int, siblings: list[Project]
) -> tuple[dict[str, Any], list[tuple[str, str | None, bool]]]:
    """加载同域对端的脱敏协议模板（封堵私有 PERSONAL 环境 IDOR：非共享个人环境一律 404）。

    返回 ``(脱敏协议字段, [(变量名, 描述, 是否密钥), ...])``。
    """
    async with temporary_bypass_rls(db):
        source = (
            await db.execute(
                select(Environment)
                .options(selectinload(Environment.variables))
                .where(
                    Environment.id == template_id,
                    Environment.project_id.in_([item.id for item in siblings] or [-1]),
                    _visible_template_condition(),
                )
            )
        ).scalar_one_or_none()
        if source is None:
            raise NotFoundError("协议模板不存在或不属于同域对端")
        protocol = _protocol_payload(source)
        variable_keys = [(item.key, item.description, bool(item.is_secret)) for item in source.variables]
    return protocol, variable_keys


@router.post("/clone-template", response_model=EnvironmentOut, status_code=201, summary="从对端脱敏模板克隆新建环境")
async def clone_environment_template(
    payload: CloneTemplateRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_permission("environment:write")),
) -> EnvironmentOut:
    """铁律：强制清空 ``base_url``（留空待填）与全部密钥 / BasicAuth / mTLS 私钥，仅复制协议结构与非密钥变量名。"""
    project = current_project_var.get()
    if project is None:
        raise ValidationError("缺少项目上下文")
    siblings = await _sibling_projects(db, project.domain_id, project.id)
    protocol, variable_keys = await _load_cross_stage_template(db, payload.template_id, siblings)
    exists = (
        await db.execute(select(Environment.id).where(Environment.code == payload.code, Environment.project_id == project.id))
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError(f"环境编码 {payload.code} 已存在")
    base_url = (payload.base_url or "").strip()
    if base_url:
        if not base_url.startswith(("http://", "https://")):
            raise ValidationError("base_url 必须以 http:// 或 https:// 开头")
        base_url = base_url.rstrip("/")
        assert_url_syntax(base_url, field="base_url")
    stage = (project.stage or "").upper()
    can_manage_shared = "env:manage_shared" in effective_permissions(user)
    # QA 阶段：无 env:manage_shared 的调用方不得借克隆创建 / 翻转为 SHARED 环境（P0-05）
    shared = stage == "QA" and can_manage_shared
    protocol["headers_template"] = _strip_masked_placeholders(protocol.get("headers_template"))
    protocol["body_template"] = _strip_masked_placeholders(protocol.get("body_template"))
    if isinstance(protocol.get("pre_hook"), dict):
        hook = dict(protocol["pre_hook"])
        hook["headers"] = _strip_masked_placeholders(hook.get("headers") or {})
        hook["body"] = _strip_masked_placeholders(hook.get("body"))
        hook["cookies"] = _strip_masked_placeholders(hook.get("cookies") or {})
        protocol["pre_hook"] = hook
    if isinstance(protocol.get("pre_hooks"), list):
        protocol["pre_hooks"] = _strip_masked_placeholders(protocol["pre_hooks"])
    protocol["cookies_template"] = _strip_masked_placeholders(protocol.get("cookies_template"))
    env = Environment(
        code=payload.code,
        name=payload.name,
        description=payload.description,
        base_url=base_url,
        **protocol,
        visibility="SHARED" if shared else "PERSONAL",
        owner_user_id=None if shared else user.id,
        allow_dev_debug=False,
        share_template_in_domain=False,
        # 强制清空：basic_auth=None / mtls=None（默认），headers_template / pre_hook 仅保留脱敏占位
        basic_auth=None,
        mtls=None,
        project_id=project.id,
    )
    for key, description, is_secret in variable_keys:
        env.variables.append(EnvironmentVariable(project_id=project.id, key=key, value_encrypted=None, is_secret=is_secret, description=description))
    db.add(env)
    write_audit(
        db,
        project_id=project.id,
        domain_id=project.domain_id,
        user=user,
        action="environment.clone_template",
        resource="environment",
        resource_id=None,
        detail={"template_id": payload.template_id, "cleared": ["base_url", "basic_auth", "mtls", "secret_variables"]},
    )
    await db.commit()
    return env_to_out(await _get_env(db, env.id, user), reveal=_can_reveal_env_secret(user, env))


@router.post("/{env_id}/sync-protocol", response_model=EnvironmentOut, summary="同步对端协议字段（保留本环境地址与全部密钥）")
async def sync_environment_protocol(
    env_id: int,
    payload: SyncProtocolRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(require_permission("environment:write")),
) -> EnvironmentOut:
    """仅覆写协议结构字段；完整保留本阶段既有 ``base_url`` 与全部认证密钥（BasicAuth / mTLS / 加密变量）。"""
    project = current_project_var.get()
    if project is None:
        raise ValidationError("缺少项目上下文")
    # 仅本人 / 超管可同步协议；项目负责人对他人的 PERSONAL 环境不得写入
    env = await _get_env(db, env_id, user, write=True)
    siblings = await _sibling_projects(db, project.domain_id, project.id)
    protocol, _variable_keys = await _load_cross_stage_template(db, payload.template_id, siblings)
    kept_base_url = env.base_url
    kept_basic_auth = env.basic_auth
    kept_mtls = env.mtls
    # 仅覆写协议结构字段；完整保留本阶段既有 base_url / BasicAuth / mTLS / 加密变量，
    # 且源端脱敏占位符（***）不得覆盖或清掉本环境原有凭证（merge_placeholders）。
    merged_protocol = {
        "headers_template": _strip_masked_placeholders(merge_placeholders(protocol.get("headers_template"), env.headers_template)),
        "pre_hook": _merge_pre_hook_placeholders(protocol.get("pre_hook"), env.pre_hook),
        "pre_hooks": _merge_pre_hook_placeholders(protocol.get("pre_hooks"), env.pre_hooks),
        "cookies_template": _strip_masked_placeholders(
            merge_placeholders(protocol.get("cookies_template"), env.cookies_template)
        ),
        "body_template": _strip_masked_placeholders(
            merge_placeholders(protocol.get("body_template"), env.body_template)
        ),
    }
    for field, value in protocol.items():
        setattr(env, field, copy.deepcopy(value))
    for field, value in merged_protocol.items():
        setattr(env, field, value)
    env.base_url = kept_base_url
    env.basic_auth = kept_basic_auth
    env.mtls = kept_mtls
    write_audit(
        db,
        project_id=project.id,
        domain_id=project.domain_id,
        user=user,
        action="environment.sync_protocol",
        resource="environment",
        resource_id=env.id,
        detail={"template_id": payload.template_id, "preserved": ["base_url", "basic_auth", "mtls", "variables"]},
    )
    await db.commit()
    return env_to_out(await _get_env(db, env_id, user), reveal=_can_reveal_env_secret(user, env))
