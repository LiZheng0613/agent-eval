"""Prompt 资产中心接口（含版本管理、引用影响面、沙盒试跑）。"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload

from agent_eval.api.v1.asset_collaboration_routes import (
    decorate_collaboration,
    register_collaboration_routes,
)
from agent_eval.core.asset_scope import (
    bump_l2_cache_epochs,
    can_manage_domain_assets,
    clear_deprecated_if_reactivated,
    resolve_default_prompt_by_type,
    resolve_scope_target,
    scope_unique_conditions,
    scope_write_context,
)
from agent_eval.core.audit import sanitize_audit_detail, write_audit
from agent_eval.core.authz import get_current_project, require_module_access, require_permission
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, current_project_var
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.logging import get_logger
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.search import keyword_condition
from agent_eval.core.security import get_current_operator, get_current_user
from agent_eval.db.session import (
    apply_rls_context,
    current_domain_id,
    current_project_id,
    get_db,
)
from agent_eval.models.enums import ModelRole, TemplateType
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysAuditLog
from agent_eval.models.workspace import Project
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.prompt import (
    PromptCreate,
    PromptDefaultOut,
    PromptDomainCandidate,
    PromptForkRequest,
    PromptListItem,
    PromptOut,
    PromptPublishRequest,
    PromptRollbackRequest,
    PromptUpdate,
    PromptUsage,
    PromptUsageCase,
    PromptVersionCreate,
    PromptVersionOut,
    SandboxRequest,
    SandboxResponse,
)
from agent_eval.services.adapter.renderer import format_history, render_text
from agent_eval.services.asset_collaboration import (
    AssetSpec,
    _commit_with_deadlock_guard,
    _domain_publish_event_info,
    bump_asset_version_atomic,
    emit_domain_publish_event,
    ensure_deletable_or_deprecate,
    lock_asset_row,
)
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.engine.judge import build_judge_variables
from agent_eval.services.engine.self_check import build_self_check_variables
from agent_eval.services.llm.client import LLMClient, ModelContext
from agent_eval.services.llm.json_parser import parse_json_object
from agent_eval.services.llm.registry import resolve_context
from agent_eval.services.telemetry.secret_scope import (
    collect_environment_secret_values,
    collect_provider_secret_values,
)
from agent_eval.services.templating.engine import find_variables

# 沙盒试跑模式 → 模板类型 / 模型角色：三种 Prompt 资产各自只允许对应角色试跑，
# 避免把模拟器模板当裁判（或编写助手）模板跑出误导性结果。
_SANDBOX_TEMPLATE_TYPES: dict[str, TemplateType] = {
    "SIMULATOR": TemplateType.USER_SIMULATOR,
    "JUDGE": TemplateType.LLM_JUDGE,
    "CASE_AUTHOR": TemplateType.CASE_AUTHOR,
    "SELF_CHECK": TemplateType.SELF_CHECK,
}
_SANDBOX_MODEL_ROLES: dict[str, ModelRole] = {
    "SIMULATOR": ModelRole.SIMULATOR,
    "JUDGE": ModelRole.JUDGE,
    "CASE_AUTHOR": ModelRole.CASE_AUTHOR,
    # SELF_CHECK 的追问对象是被测系统（Agent），不调用平台模型，
    # 沙盒只做变量渲染预览，无模型调用。
    "SELF_CHECK": ModelRole.JUDGE,
}

logger = get_logger(__name__)

PROMPT_SPEC = AssetSpec(
    model=PromptTemplate,
    label="Prompt 模板",
    code_attr="code",
    write_perm="prompt:write",
    resource="prompt_template",
    version_attr="current_version",
)

router = APIRouter(
    prefix="/prompts",
    tags=["Prompt 资产"],
    dependencies=[
        Depends(get_current_project),
        Depends(require_module_access("prompt:read", ("prompt:write", "prompt:rollback")))
    ],
)


async def _get_template(db: AsyncSession, template_id: int) -> PromptTemplate:
    template = (
        await db.execute(
            select(PromptTemplate).where(PromptTemplate.id == template_id)
        )
    ).scalar_one_or_none()
    if template is None:
        raise NotFoundError("Prompt 模板不存在")
    return template


async def _reload_template(db: AsyncSession, template_id: int) -> PromptTemplate:
    """强制重读模板及其版本列表。

    versions 为 selectin 关系，若实例在插入新版本前已加载，集合会保留旧快照；
    populate_existing 可确保返回给前端的版本历史是最新的。
    """
    return (
        await db.execute(
            select(PromptTemplate)
            .where(PromptTemplate.id == template_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _get_version(
    db: AsyncSession, template_id: int, version: int
) -> PromptTemplateVersion:
    row = (
        await db.execute(
            select(PromptTemplateVersion).where(
                PromptTemplateVersion.template_id == template_id,
                PromptTemplateVersion.version == version,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"模板版本 v{version} 不存在")
    return row


async def _sibling_stage_projects(db: AsyncSession, project: Any) -> list[Project]:
    """读取同业务域的其他阶段项目（DEV/QA 对侧）。

    Project 受项目级 RLS 约束，同域对侧项目不在当前会话可见范围内，
    因此这里连同候选模板一起在受控 bypass 事务中读取，调用方负责恢复上下文。
    """
    return list(
        (
            await db.execute(
                select(Project).where(
                    Project.domain_id == project.domain_id,
                    Project.id != project.id,
                    Project.is_active.is_(True),
                )
            )
        ).scalars().all()
    )


async def _load_publish_source(
    db: AsyncSession,
    template_id: int,
    project: Any,
    user: CurrentUser,
) -> PromptTemplate:
    """加载可沉淀的 STAGE 模板：优先当前项目，其次同域对侧阶段。

    QA 负责人通常不是 DEV 项目成员，受 RLS 限制看不到 DEV 的调优稿；
    这里在「管理员或同域 QA OWNER/MAINTAINER」前提下显式放开只读，
    让 QA 能一键采纳 DEV 调优稿并发布到 DOMAIN，避免 Prompt 沉淀死锁。
    """
    visible = (
        await db.execute(
            select(PromptTemplate)
            .options(noload(PromptTemplate.versions))
            .where(PromptTemplate.id == template_id)
        )
    ).scalar_one_or_none()
    if visible is not None:
        return visible

    if not await can_manage_domain_assets(db, user, project.domain_id):
        raise NotFoundError("Prompt 模板不存在")

    await apply_rls_context(
        db,
        project_id=project.id,
        bypass_rls=True,
        domain_id=project.domain_id,
    )
    try:
        source = (
            await db.execute(
                select(PromptTemplate)
                .options(noload(PromptTemplate.versions))
                .where(PromptTemplate.id == template_id)
            )
        ).scalar_one_or_none()
        if source is None or source.project_id is None:
            raise NotFoundError("Prompt 模板不存在")
        source_project = await db.get(Project, int(source.project_id))
        if source_project is None or source_project.domain_id != project.domain_id:
            raise NotFoundError("Prompt 模板不属于当前业务域")
    finally:
        await apply_rls_context(
            db,
            project_id=project.id,
            bypass_rls=False,
            domain_id=project.domain_id,
        )
    return source


async def _get_publish_version(
    db: AsyncSession,
    source: PromptTemplate,
    version: int,
    project: Any,
    user: CurrentUser,
) -> PromptTemplateVersion:
    try:
        return await _get_version(db, source.id, version)
    except NotFoundError:
        if not await can_manage_domain_assets(db, user, project.domain_id):
            raise
        await apply_rls_context(
            db,
            project_id=project.id,
            bypass_rls=True,
            domain_id=project.domain_id,
        )
        try:
            row = (
                await db.execute(
                    select(PromptTemplateVersion).where(
                        PromptTemplateVersion.template_id == source.id,
                        PromptTemplateVersion.version == version,
                    )
                )
            ).scalar_one_or_none()
        finally:
            await apply_rls_context(
                db,
                project_id=project.id,
                bypass_rls=False,
                domain_id=project.domain_id,
            )
        if row is None:
            raise NotFoundError(f"模板版本 v{version} 不存在") from None
        return row


@router.get(
    "/domain-candidates",
    response_model=list[PromptDomainCandidate],
    summary="同域其他阶段的私有模板（供 QA 采纳沉淀至业务域）",
)
async def list_domain_candidates(
    keyword: str | None = None,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> list[PromptDomainCandidate]:
    project = current_project_var.get()
    if project is None:
        raise ValidationError("缺少项目上下文，无法读取同域待沉淀模板")
    if not await can_manage_domain_assets(db, user, project.domain_id):
        raise ForbiddenError("仅同域 QA 负责人或平台管理员可查看待沉淀模板")

    await apply_rls_context(
        db,
        project_id=project.id,
        bypass_rls=True,
        domain_id=project.domain_id,
    )
    try:
        siblings = await _sibling_stage_projects(db, project)
        project_map = {item.id: item for item in siblings}
        if not project_map:
            return []
        conditions = [
            PromptTemplate.project_id.in_(list(project_map)),
            PromptTemplate.is_active.is_(True),
            PromptTemplate.deprecated_at.is_(None),
        ]
        keyword_filter = keyword_condition(
            (PromptTemplate.name, PromptTemplate.code), keyword
        )
        if keyword_filter is not None:
            conditions.append(keyword_filter)
        rows = (
            await db.execute(
                select(PromptTemplate)
                .options(noload(PromptTemplate.versions))
                .where(*conditions)
                .order_by(PromptTemplate.updated_at.desc(), PromptTemplate.id.desc())
            )
        ).scalars().all()
        items: list[PromptDomainCandidate] = []
        for row in rows:
            owner = project_map.get(int(row.project_id or 0))
            item = PromptDomainCandidate.model_validate(row)
            item.project_code = owner.code if owner is not None else None
            item.project_name = owner.name if owner is not None else None
            item.project_stage = owner.stage if owner is not None else None
            items.append(item)
        return items
    finally:
        await apply_rls_context(
            db,
            project_id=project.id,
            bypass_rls=False,
            domain_id=project.domain_id,
        )


@router.get("", response_model=Page[PromptListItem], summary="模板列表")
async def list_templates(
    template_type: TemplateType | None = None,
    keyword: str | None = None,
    is_active: bool | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[PromptListItem]:
    conditions = []
    if template_type:
        conditions.append(PromptTemplate.template_type == template_type)
    keyword_filter = keyword_condition((PromptTemplate.name, PromptTemplate.code), keyword)
    if keyword_filter is not None:
        conditions.append(keyword_filter)
    if is_active is not None:
        conditions.append(PromptTemplate.is_active.is_(is_active))
    total = (
        await db.execute(select(func.count()).select_from(PromptTemplate).where(*conditions))
    ).scalar_one()
    # 列表序列化不含 versions；noload 避免 selectin 把每模板全部历史版本
    # 正文（每份数 KB）拉进列表页。
    rows = (
        await db.execute(
            select(PromptTemplate)
            .options(noload(PromptTemplate.versions))
            .where(*conditions)
            # R2-A50：稳定倒序（最近更新优先，id 兜底），配合分页完整覆盖 >200 模板。
            .order_by(PromptTemplate.updated_at.desc(), PromptTemplate.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    items = await decorate_collaboration(
        db, PROMPT_SPEC, rows, [PromptListItem.model_validate(item).model_dump() for item in rows]
    )
    return Page[PromptListItem](
        items=[PromptListItem.model_validate(item) for item in items],
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=PromptOut,
    summary="新建模板",
    dependencies=[Depends(require_permission("prompt:write"))],
)
async def create_template(
    payload: PromptCreate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
    user: CurrentUser = Depends(get_current_user),
) -> PromptOut:
    target = await resolve_scope_target(db, payload.scope, user)
    exists = (
        await db.execute(
            select(PromptTemplate.id).where(
                *scope_unique_conditions(
                    value_column=PromptTemplate.code,
                    value=payload.code,
                    target=target,
                    project_column=PromptTemplate.project_id,
                    domain_column=PromptTemplate.domain_id,
                )
            )
        )
    ).scalar_one_or_none()
    if exists:
        raise ConflictError(f"模板编码 {payload.code} 在当前作用域已存在")
    template = PromptTemplate(
        code=payload.code,
        name=payload.name,
        template_type=payload.template_type,
        description=payload.description,
        current_version=1,
        ref_count=0,
        created_by=operator,
        updated_by=operator,
    )
    target.apply(template)
    async with scope_write_context(db, target):
        db.add(template)
        await db.flush()
        if target.scope == "DOMAIN":
            write_audit(
                db,
                project_id=current_project_var.get().id if current_project_var.get() else None,
                domain_id=target.domain_id,
                user=user,
                action="asset:domain_created",
                resource="prompt_template",
                resource_id=template.id,
                detail={"code": template.code, "scope": target.scope},
            )
        db.add(
            PromptTemplateVersion(
                template_id=template.id,
                version=1,
                content=payload.content,
                variables=find_variables(payload.content),
                changelog=payload.changelog,
                created_by=operator,
                project_id=target.project_id,
                domain_id=target.domain_id,
            )
        )
        await db.commit()
    return PromptOut.model_validate(await _reload_template(db, template.id))


@router.get(
    "/resolve-default",
    response_model=PromptDefaultOut,
    summary="按类型解析当前团队默认 Prompt（STAGE > DOMAIN > PLATFORM）",
)
async def resolve_default_prompt(
    template_type: TemplateType,
    db: AsyncSession = Depends(get_db),
) -> PromptDefaultOut:
    pid = current_project_id()
    did = current_domain_id()
    default = await resolve_default_prompt_by_type(
        db, template_type, project_id=pid, domain_id=did
    )
    rows = (
        await db.execute(
            select(PromptTemplate)
            .where(
                PromptTemplate.template_type == template_type,
                PromptTemplate.is_active.is_(True),
                PromptTemplate.deprecated_at.is_(None),
            )
        )
    ).scalars().all()

    def _rank(item: PromptTemplate) -> int:
        if pid is not None and item.project_id == pid:
            return 1
        if item.project_id is None and did is not None and item.domain_id == did:
            return 2
        return 3

    ordered = sorted(rows, key=lambda item: (_rank(item), -int(item.id)))
    return PromptDefaultOut(
        template_type=str(template_type),
        default=PromptListItem.model_validate(default) if default is not None else None,
        candidates=[PromptListItem.model_validate(item) for item in ordered],
    )


@router.post(
    "/{template_id}/fork",
    response_model=PromptOut,
    status_code=201,
    summary="派生为当前阶段私有副本",
    dependencies=[Depends(require_permission("prompt:write"))],
)
async def fork_template(
    template_id: int,
    payload: PromptForkRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> PromptOut:
    project = current_project_var.get()
    if project is None:
        raise ValidationError("缺少项目上下文，无法派生私有模板")
    source = await _get_template(db, template_id)
    if source.project_id is not None:
        raise AppError(
            "当前模板已是本阶段私有模板，可直接编辑",
            code="INVALID_FORK_SOURCE",
            status_code=400,
        )

    target_code = (payload.code or source.code).strip()
    target_name = (
        payload.name
        or f"{source.name}（{project.stage or 'STAGE'}私有）"
    ).strip()[:128]
    exists = (
        await db.execute(
            select(PromptTemplate.id).where(
                PromptTemplate.project_id == project.id,
                PromptTemplate.code == target_code,
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise ConflictError(
            "当前阶段已存在同编码的私有模板，请直接编辑或指定新编码"
        )

    source_version = payload.version or source.current_version
    source_ver = await _get_version(db, source.id, source_version)

    template = PromptTemplate(
        code=target_code,
        name=target_name,
        template_type=source.template_type,
        description=source.description,
        current_version=1,
        ref_count=0,
        is_builtin=False,
        is_active=True,
        project_id=project.id,
        domain_id=None,
        forked_from_id=source.id,
        forked_from_version=source_ver.version,
        created_by=user.username,
        updated_by=user.username,
    )
    db.add(template)
    await db.flush()
    db.add(
        PromptTemplateVersion(
            template_id=template.id,
            version=1,
            content=source_ver.content,
            variables=source_ver.variables,
            changelog=f"派生自 {source.code} v{source_ver.version}",
            created_by=user.username,
            project_id=project.id,
            domain_id=None,
        )
    )
    db.add(
        SysAuditLog(
            project_id=project.id,
            actor_id=user.id,
            actor_username=user.username,
            action="prompt:fork",
            resource="prompt_template",
            resource_id=str(template.id),
            method="POST",
            path=f"/api/v1/prompts/{template_id}/fork",
            success=True,
            detail=sanitize_audit_detail({
                "source_template_id": source.id,
                "source_code": source.code,
                "source_version": source_ver.version,
                "target_code": target_code,
                "target_scope": "STAGE",
            }),
        )
    )
    await db.commit()
    return PromptOut.model_validate(await _reload_template(db, template.id))


@router.post(
    "/{template_id}/publish-to-domain",
    response_model=PromptOut,
    summary="将本团队私有 Prompt 沉淀发布至业务域共享",
    dependencies=[Depends(require_permission("prompt:write"))],
)
async def publish_template_to_domain(
    template_id: int,
    payload: PromptPublishRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> PromptOut:
    project = current_project_var.get()
    if project is None:
        raise ValidationError("缺少项目上下文，无法发布业务域共享模板")
    source = await _load_publish_source(db, template_id, project, user)
    if source.project_id is None:
        raise AppError(
            "仅本团队私有 STAGE 模板可发布至业务域共享",
            code="INVALID_PUBLISH_SOURCE",
            status_code=400,
        )
    # 权限与 DOMAIN 写入口保持一致：管理员或同域 QA OWNER/MAINTAINER。
    await resolve_scope_target(db, "DOMAIN", user)
    overwrite = bool(payload.overwrite_existing) if payload else False

    # R2-P2-04 / R2-A16：直办发布与审批执行必须共用同一加锁顺序（approval_request →
    # 源/目标资产），随后以 FOR UPDATE + populate_existing 读取最新行。
    from agent_eval.services.asset_collaboration import _lock_pending_asset_approvals

    await _lock_pending_asset_approvals(
        db,
        kind="ASSET_PUBLISH",
        resource_type="prompt_template",
        resource_id=int(source.id),
        target_domain_id=int(project.domain_id),
    )
    source = await lock_asset_row(db, PROMPT_SPEC, int(source.id), allow_bypass=True)
    assert source is not None
    if source.project_id is None:
        raise AppError(
            "仅本团队私有 STAGE 模板可发布至业务域共享",
            code="INVALID_PUBLISH_SOURCE",
            status_code=400,
        )

    parent = (
        await db.get(PromptTemplate, source.forked_from_id)
        if source.forked_from_id is not None
        else None
    )
    if (
        (parent is not None
        and parent.project_id is not None)
        or (parent is not None and parent.domain_id != project.domain_id)
    ):
        parent = None
    target = parent
    if target is None:
        target = (
            await db.execute(
                select(PromptTemplate).where(
                    PromptTemplate.project_id.is_(None),
                    PromptTemplate.domain_id == project.domain_id,
                    PromptTemplate.code == source.code,
                )
            )
        ).scalar_one_or_none()
    if target is not None:
        target = await lock_asset_row(
            db, PROMPT_SPEC, int(target.id), allow_bypass=True, required=False
        )
        if target is None:
            raise ConflictError("业务域共享 Prompt 并发变更，请刷新后重试")
        # B-04：直办发布与审批发布保持同一口径——同编码 / 血缘父模板的 template_type
        # 不一致时必须 409 引导 Fork 新编码，绝不静默把目标类型与内容分裂。
        source_template_type = str(getattr(source, "template_type", "") or "").upper()
        target_template_type = str(getattr(target, "template_type", "") or "").upper()
        if (
            source_template_type
            and target_template_type
            and source_template_type != target_template_type
        ):
            raise ConflictError(
                "业务域已存在模板类型不同的共享 Prompt"
                f"（目标类型 {target_template_type}，源类型 {source_template_type}），"
                "请 Fork 新编码后发布"
            )

    source_ver = await _get_publish_version(
        db, source, source.current_version, project, user
    )

    no_change = False
    if target is not None:
        target_latest = (
            await db.execute(
                select(PromptTemplateVersion).where(
                    PromptTemplateVersion.template_id == int(target.id),
                    PromptTemplateVersion.version == int(target.current_version),
                )
            )
        ).scalar_one_or_none()
        # R2-D05：内容完全相同的重复发布幂等跳过，不生成冗余版本号。
        no_change = (
            target_latest is not None
            and target_latest.content == source_ver.content
            and getattr(target, "deprecated_at", None) is None
            and bool(getattr(target, "is_active", True))
        )
    if (
        target is not None
        and target.id != (parent.id if parent else None)
        and not overwrite
    ):
        raise ConflictError(
            "业务域已存在同编码共享模板，请显式 overwrite_existing=true 后发布新版本"
        )

    from agent_eval.db.session import temporary_bypass_rls

    try:
        if target is None:
            target = PromptTemplate(
                code=source.code,
                name=source.name,
                template_type=source.template_type,
                description=source.description,
                current_version=1,
                ref_count=0,
                is_builtin=False,
                is_active=True,
                project_id=None,
                domain_id=project.domain_id,
                forked_from_id=source.forked_from_id or source.id,
                created_by=user.username,
                updated_by=user.username,
            )
            db.add(target)
            await db.flush()
            next_version = 1
            action = "created"
        elif no_change:
            next_version = int(target.current_version)
            action = "skipped"
        else:
            if getattr(source, "deprecated_at", None) is None:
                clear_deprecated_if_reactivated(target, is_active=True)
            next_version = await bump_asset_version_atomic(
                db,
                PROMPT_SPEC,
                target,
                extra_values={"updated_by": user.username},
            )
            action = "version_added"

        # 本地派生基线对齐到最新域版本（消除「上游已更新」遮蔽）；源副本可能位于
        # 对端阶段项目，需在受控 bypass 中修改，避免触发当前项目的租户一致性校验。
        async with temporary_bypass_rls(db):
            source.forked_from_id = target.id
            source.forked_from_version = next_version
            await db.flush()

        if not no_change:
            db.add(
                PromptTemplateVersion(
                    template_id=target.id,
                    version=next_version,
                    content=source_ver.content,
                    variables=source_ver.variables,
                    changelog=(
                        payload.changelog
                        if payload and payload.changelog
                        else f"发布自 {source.code} v{source_ver.version}"
                    ),
                    created_by=user.username,
                    project_id=None,
                    domain_id=project.domain_id,
                )
            )
        if action != "skipped":
            write_audit(
                db,
                project_id=project.id,
                domain_id=project.domain_id,
                user=user,
                action="prompt:publish_domain",
                resource="prompt_template",
                resource_id=target.id,
                method="POST",
                path=f"/api/v1/prompts/{template_id}/publish-to-domain",
                detail={
                    "source_template_id": source.id,
                    "source_code": source.code,
                    "source_version": source_ver.version,
                    "source_project_id": source.project_id,
                    "target_code": target.code,
                    "target_version": next_version,
                    "action": action,
                },
            )
        from agent_eval.services.asset_collaboration import (
            complete_pending_asset_approvals,
            notify_completed_asset_approvals,
        )

        completed = await complete_pending_asset_approvals(
            db,
            kind="ASSET_PUBLISH",
            resource_type="prompt_template",
            resource_id=int(source.id),
            reviewer=user,
            result_resource_id=int(target.id),
            target_domain_id=int(project.domain_id),
        )
        await db.flush()
        event_info = _domain_publish_event_info(
            PROMPT_SPEC,
            action=action,
            target=target,
            source=source,
            info=project,
            code=target.code,
        )
        await _commit_with_deadlock_guard(
            db, message="Prompt 发布并发冲突，请刷新后重试"
        )
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("Prompt 发布并发冲突，请刷新后重试") from exc
    await notify_completed_asset_approvals(completed, user)
    if action != "skipped":
        try:
            await emit_domain_publish_event(event_info, actor=user)
        except Exception:
            logger.exception("Prompt 发布通知埋点异常（已忽略）")
    await bump_l2_cache_epochs(
        project_id=int(project.id),
        domain_id=int(project.domain_id),
        platform=False,
    )
    return PromptOut.model_validate(await _reload_template(db, target.id))


@router.get("/{template_id}", response_model=PromptOut, summary="模板详情（含全部版本）")
async def get_template(template_id: int, db: AsyncSession = Depends(get_db)) -> PromptOut:
    return PromptOut.model_validate(await _get_template(db, template_id))


@router.put(
    "/{template_id}",
    response_model=PromptOut,
    summary="更新模板元信息",
    dependencies=[Depends(require_permission("prompt:write"))],
)
async def update_template(
    template_id: int,
    payload: PromptUpdate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
    user: CurrentUser = Depends(get_current_user),
) -> PromptOut:
    template = await _get_template(db, template_id)
    target = await resolve_scope_target(
        db,
        payload.scope,
        user,
        existing_scope=template.scope_type,
    )
    target.apply(template)
    updates = payload.model_dump(exclude_unset=True, exclude={"scope"})
    async with scope_write_context(db, target):
        for key, value in updates.items():
            setattr(template, key, value)
        clear_deprecated_if_reactivated(template, is_active=updates.get("is_active"))
        template.updated_by = operator
        if target.scope == "DOMAIN":
            write_audit(
                db,
                project_id=current_project_var.get().id if current_project_var.get() else None,
                domain_id=target.domain_id,
                user=user,
                action="asset:domain_updated",
                resource="prompt_template",
                resource_id=template.id,
                detail={"code": template.code, "scope": target.scope},
            )
        await db.commit()
    return PromptOut.model_validate(await _get_template(db, template_id))


@router.delete(
    "/{template_id}",
    response_model=MessageResponse,
    summary="删除模板",
    dependencies=[Depends(require_permission("prompt:write"))],
)
async def delete_template(
    template_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    template = await _get_template(db, template_id)
    # ARCH-001 §4.5 场景 5：共享资产存在活跃引用时禁止删除，仅允许软废弃
    await ensure_deletable_or_deprecate(db, PROMPT_SPEC, template, stage="delete")
    target = await resolve_scope_target(
        db, template.scope_type, user, existing_scope=template.scope_type
    )
    if template.is_builtin:
        raise ConflictError("内置模板不允许删除")
    if template.ref_count > 0:
        raise ConflictError(
            f"模板仍被 {template.ref_count} 条用例引用，请先解除引用后再删除"
        )
    # D2-01：ref_count 是派生缓存列，审批合流等写入路径可能使其漂移；删除保护按与
    # /usage 相同的实时引用计数再复核一次，避免 FK ON DELETE SET NULL 静默置空引用。
    live_refs = await db.scalar(
        select(func.count(TestCase.id)).where(
            TestCase.deleted_at.is_(None),
            or_(
                TestCase.simulator_template_id == template.id,
                TestCase.judge_template_id == template.id,
            ),
        )
    )
    if int(live_refs or 0) > 0:
        raise ConflictError(
            f"模板仍被 {int(live_refs)} 条用例引用，请先解除引用后再删除"
        )
    code = template.code
    async with scope_write_context(db, target):
        if target.scope == "DOMAIN":
            write_audit(
                db,
                project_id=current_project_var.get().id if current_project_var.get() else None,
                domain_id=target.domain_id,
                user=user,
                action="asset:domain_deleted",
                resource="prompt_template",
                resource_id=template.id,
                detail={"code": code, "scope": target.scope},
            )
        await db.delete(template)
        await db.commit()
    return MessageResponse(message=f"模板 {code} 已删除")


@router.post(
    "/{template_id}/versions",
    response_model=PromptOut,
    summary="发布新版本",
    dependencies=[Depends(require_permission("prompt:write"))],
)
async def create_version(
    template_id: int,
    payload: PromptVersionCreate,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
    user: CurrentUser = Depends(get_current_user),
) -> PromptOut:
    template = await _get_template(db, template_id)
    # 非对称 DOMAIN 治理：阶段用户即使具备 prompt:write，也不能改业务域共享模板。
    target = await resolve_scope_target(
        db, template.scope_type, user, existing_scope=template.scope_type
    )
    async with scope_write_context(db, target):
        # R2-A16：单次 FOR UPDATE + populate_existing 锁行读取最新版本号，再以
        # UPDATE ... RETURNING 原子递增；并发唯一冲突统一映射为 409。
        locked = await lock_asset_row(db, PROMPT_SPEC, template_id, allow_bypass=False)
        if locked is None:
            raise NotFoundError("Prompt 模板不存在")
        try:
            next_version = await bump_asset_version_atomic(
                db,
                PROMPT_SPEC,
                locked,
                extra_values={"updated_by": operator},
            )
            db.add(
                PromptTemplateVersion(
                    template_id=locked.id,
                    version=next_version,
                    content=payload.content,
                    variables=find_variables(payload.content),
                    changelog=payload.changelog,
                    created_by=operator,
                    project_id=locked.project_id,
                    domain_id=locked.domain_id,
                )
            )
            await db.flush()
            # R4 回归：在事务内、提交前构建响应，确保并发发布时每个请求返回自己
            # 刚创建的版本号；避免提交后 reload 读到后一个并发请求的新版本。
            response_snapshot = PromptOut.model_validate(
                await _reload_template(db, template_id)
            )
            # P3-04 / A2-05：严格按资产自身作用域记录审计并精确失效缓存，
            # 与回滚路径保持同一口径（STAGE/DOMAIN/PLATFORM 三分支统一写审计）。
            scope = str(target.scope or "").upper()
            if scope == "STAGE":
                audit_project_id = (
                    int(locked.project_id) if locked.project_id is not None else None
                )
                audit_domain_id = None
                cache_project_id = audit_project_id
                cache_domain_id = None
                cache_platform = False
            elif scope == "DOMAIN":
                audit_project_id = None
                audit_domain_id = (
                    int(locked.domain_id) if locked.domain_id is not None else None
                )
                cache_project_id = None
                cache_domain_id = audit_domain_id
                cache_platform = False
            else:
                audit_project_id = None
                audit_domain_id = None
                cache_project_id = None
                cache_domain_id = None
                cache_platform = True
            write_audit(
                db,
                project_id=audit_project_id,
                domain_id=audit_domain_id,
                user=user,
                action="prompt:version_created",
                resource="prompt_template",
                resource_id=locked.id,
                method="POST",
                path=f"/api/v1/prompts/{template_id}/versions",
                detail={
                    "code": locked.code,
                    "scope": scope,
                    "version": next_version,
                },
            )
            await _commit_with_deadlock_guard(
                db, message="Prompt 版本并发冲突，请刷新后重试"
            )
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError("Prompt 版本并发冲突，请刷新后重试") from exc
    await bump_l2_cache_epochs(
        project_id=cache_project_id,
        domain_id=cache_domain_id,
        platform=cache_platform,
    )
    return response_snapshot


@router.post(
    "/{template_id}/rollback",
    response_model=PromptOut,
    summary="回滚模板到指定历史版本",
    dependencies=[Depends(require_permission("prompt:rollback"))],
)
async def rollback_template(
    template_id: int,
    payload: PromptRollbackRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> PromptOut:
    """R2-D06：以历史版本内容生成新的递增版本号，保留完整版本历史并写审计。"""
    template = await _get_template(db, template_id)
    target = await resolve_scope_target(
        db, template.scope_type, user, existing_scope=template.scope_type
    )
    target_version_no = payload.resolved_version
    async with scope_write_context(db, target):
        locked = await lock_asset_row(db, PROMPT_SPEC, template_id, allow_bypass=False)
        if locked is None:
            raise NotFoundError("Prompt 模板不存在")
        try:
            source_version = (
                await db.execute(
                    select(PromptTemplateVersion).where(
                        PromptTemplateVersion.template_id == int(locked.id),
                        PromptTemplateVersion.version == int(target_version_no),
                    )
                )
            ).scalar_one_or_none()
            if source_version is None:
                raise NotFoundError(f"模板版本 v{target_version_no} 不存在")
            next_version = await bump_asset_version_atomic(
                db,
                PROMPT_SPEC,
                locked,
                extra_values={"updated_by": user.username},
            )
            db.add(
                PromptTemplateVersion(
                    template_id=locked.id,
                    version=next_version,
                    content=source_version.content,
                    variables=source_version.variables,
                    changelog=(
                        payload.changelog
                        or f"回滚到 v{target_version_no}"
                    ),
                    created_by=user.username,
                    project_id=locked.project_id,
                    domain_id=locked.domain_id,
                )
            )
            await db.flush()
            # SR-18：提交前快照响应，避免提交后 reload 读到并发请求的新版本。
            response_snapshot = PromptOut.model_validate(
                await _reload_template(db, template_id)
            )
            # A2-05：严格按资产自身作用域记录审计与失效缓存，不向请求上下文回退：
            # STAGE 不写域级审计且只失效项目级缓存；DOMAIN 使用 locked.domain_id；
            # PLATFORM 才触发平台级缓存失效。
            scope = str(target.scope or "").upper()
            if scope == "STAGE":
                audit_project_id = (
                    int(locked.project_id) if locked.project_id is not None else None
                )
                audit_domain_id = None
                cache_project_id = audit_project_id
                cache_domain_id = None
                cache_platform = False
            elif scope == "DOMAIN":
                audit_project_id = None
                audit_domain_id = (
                    int(locked.domain_id) if locked.domain_id is not None else None
                )
                cache_project_id = None
                cache_domain_id = audit_domain_id
                cache_platform = False
            else:
                audit_project_id = None
                audit_domain_id = None
                cache_project_id = None
                cache_domain_id = None
                cache_platform = True
            write_audit(
                db,
                project_id=audit_project_id,
                domain_id=audit_domain_id,
                user=user,
                action="prompt:rollback",
                resource="prompt_template",
                resource_id=locked.id,
                method="POST",
                path=f"/api/v1/prompts/{template_id}/rollback",
                detail={
                    "code": locked.code,
                    "scope": scope,
                    "target_version": target_version_no,
                    "version": next_version,
                },
            )
            await _commit_with_deadlock_guard(
                db, message="Prompt 回滚并发冲突，请刷新后重试"
            )
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError("Prompt 回滚并发冲突，请刷新后重试") from exc
    await bump_l2_cache_epochs(
        project_id=cache_project_id,
        domain_id=cache_domain_id,
        platform=cache_platform,
    )
    return response_snapshot


@router.get(
    "/{template_id}/versions/{version}",
    response_model=PromptVersionOut,
    summary="查看指定版本",
)
async def get_version(
    template_id: int, version: int, db: AsyncSession = Depends(get_db)
) -> PromptVersionOut:
    await _get_template(db, template_id)
    row = await _get_version(db, template_id, version)
    return PromptVersionOut.model_validate(row)


@router.get("/{template_id}/usage", response_model=PromptUsage, summary="引用影响面")
async def template_usage(
    template_id: int, db: AsyncSession = Depends(get_db)
) -> PromptUsage:
    template = await _get_template(db, template_id)
    # 只取组装 PromptUsageCase 需要的列，避免整行加载 TestCase 的
    # turns/hidden_context/answer_envelope 等大 JSON 列。
    rows = (
        await db.execute(
            select(
                TestCase.id,
                TestCase.code,
                TestCase.name,
                TestCase.simulator_template_id,
                TestCase.simulator_template_strategy,
                TestCase.simulator_template_version,
                TestCase.judge_template_id,
                TestCase.judge_template_strategy,
                TestCase.judge_template_version,
            ).where(
                TestCase.deleted_at.is_(None),
                or_(
                    TestCase.simulator_template_id == template_id,
                    TestCase.judge_template_id == template_id,
                ),
            )
        )
    ).all()
    usage_cases: list[PromptUsageCase] = []
    seen_case_ids: set[int] = set()
    for case in rows:
        if case.id in seen_case_ids:
            continue
        seen_case_ids.add(case.id)
        if case.simulator_template_id == template_id:
            strategy = case.simulator_template_strategy
            pinned_version = case.simulator_template_version
        else:
            strategy = case.judge_template_strategy
            pinned_version = case.judge_template_version
        usage_cases.append(
            PromptUsageCase(
                id=case.id,
                code=case.code,
                name=case.name,
                strategy=strategy,
                pinned_version=pinned_version,
            )
        )
    blockers: list[str] = []
    if template.is_builtin:
        blockers.append("内置模板不允许删除")
    if usage_cases:
        blockers.append(f"被 {len(usage_cases)} 条用例引用")
    return PromptUsage(
        template_id=template_id,
        ref_count=len(usage_cases),
        cases=usage_cases,
        can_delete=not blockers,
        delete_blockers=blockers,
    )


@router.post(
    "/{template_id}/sandbox",
    response_model=SandboxResponse,
    summary="沙盒单条试跑",
    dependencies=[Depends(require_permission("prompt:write"))],
)
async def sandbox_run(
    template_id: int,
    payload: SandboxRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> SandboxResponse:
    if (
        payload.execution_id is not None
        and PermissionCode.EXECUTION_READ.value not in user.permissions
    ):
        raise ForbiddenError("在沙盒中回放历史执行记录需要 execution:read 权限")
    template = await _get_template(db, template_id)
    expected_type = _SANDBOX_TEMPLATE_TYPES[payload.mode]
    if template.template_type != expected_type:
        raise ValidationError(
            f"模板类型 {template.template_type} 与试跑模式 {payload.mode} 不匹配"
        )

    version_row = await _get_version(db, template_id, template.current_version)
    content = payload.content_override or version_row.content
    variables = await _build_sandbox_variables(db, payload)

    rendered, missing = render_text(content, variables)

    if payload.mode == "SELF_CHECK":
        # 自检模板的追问对象是被测系统（Agent），沙盒仅做渲染预览：
        # 校验占位符与变量拼装是否正确，不调用任何模型。
        return SandboxResponse(
            rendered_prompt=rendered,
            output=None,
            raw_content="（自检模板发送给被测 Agent，沙盒仅预览渲染结果）",
            missing_variables=missing,
            latency_ms=0.0,
            prompt_tokens=0,
            completion_tokens=0,
            model_name="渲染预览（无模型调用）",
        )

    model = await _pick_model(db, payload.model_id, payload.mode)
    # 发起外部 LLM 调用前释放数据库事务连接
    await db.rollback()
    started = time.perf_counter()
    async with LLMClient(model) as client:
        result = await client.chat(
            [
                {
                    "role": "system",
                    "content": "你是严格的执行引擎，只能输出合法 JSON，不得输出 Markdown。",
                },
                {"role": "user", "content": rendered},
            ],
            json_mode=True,
            temperature=payload.temperature,
        )
    latency = round((time.perf_counter() - started) * 1000, 2)
    try:
        output = parse_json_object(result.content)
    except Exception:
        output = None
    return SandboxResponse(
        rendered_prompt=rendered,
        output=output,
        raw_content=result.content,
        missing_variables=missing,
        latency_ms=latency,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        model_name=f"{model.name}({model.model_name})",
    )


async def _pick_model(db: AsyncSession, model_id: int | None, mode: str) -> ModelContext:
    """统一走模型注册表：显式 id 优先，缺省取该模式的角色默认模型。"""
    role = _SANDBOX_MODEL_ROLES[mode]
    return await resolve_context(db, model_id=model_id, roles=(role,))


def _author_sandbox_variables() -> dict[str, Any]:
    """AI 用例编写模板的默认变量：与作者服务渲染 Prompt 时的变量口径一致。"""
    return {
        "user_request": "帮我生成一条本月账单金额核对的测试用例",
        "mode": "CREATE",
        "count": "1",
        "calibers": "（暂无业务口径资产）",
        "similar_cases": "（暂无相似历史用例）",
    }


async def _collect_sandbox_secret_values(
    db: AsyncSession, record: ExecutionRecord
) -> set[str]:
    """收集沙盒回放执行所绑定环境的全部脱敏密钥（含遥测底座凭据）。

    修复前历史执行记录可能已在 ``TurnTrace.final_answer`` / ``raw_db_data`` 中
    遗留明文 Token/Cookie/模板凭据；回放拼装 Prompt 前按当前环境密钥集合统一
    脱敏，兼容旧数据同时保持正常业务文本完整。
    """
    if record.environment_id is None:
        return set()
    env = (
        await db.execute(
            select(Environment)
            .options(selectinload(Environment.variables))
            .where(Environment.id == record.environment_id)
        )
    ).scalar_one_or_none()
    if env is None:
        return set()
    values: set[str] = set()
    try:
        values |= collect_environment_secret_values(env)
    except Exception as exc:
        logger.warning(
            "沙盒回放收集环境密钥失败 env=%s error=%s",
            env.id,
            type(exc).__name__,
        )
    if env.telemetry_provider_id:
        provider = await db.get(TelemetryProvider, env.telemetry_provider_id)
        try:
            values |= collect_provider_secret_values(provider)
        except Exception as exc:
            logger.warning(
                "沙盒回放收集遥测底座密钥失败 provider=%s error=%s",
                env.telemetry_provider_id,
                type(exc).__name__,
            )
    return values


async def _collect_sandbox_env_variables(
    db: AsyncSession, record: ExecutionRecord
) -> dict[str, str]:
    """加载历史执行所绑定环境的变量池，供裁判沙盒回放还原变量上下文。"""
    if record.environment_id is None:
        return {}
    env = (
        await db.execute(
            select(Environment)
            .options(selectinload(Environment.variables))
            .where(Environment.id == record.environment_id)
        )
    ).scalar_one_or_none()
    if env is None:
        return {}
    try:
        from agent_eval.services.adapter.target_api import EnvContext

        return dict(EnvContext.from_orm(env).variables)
    except Exception as exc:
        logger.warning(
            "沙盒回放加载环境变量失败 env=%s error=%s",
            env.id,
            type(exc).__name__,
        )
        return {}


async def _build_sandbox_variables(
    db: AsyncSession, payload: SandboxRequest
) -> dict[str, Any]:
    variables: dict[str, Any]
    secrets: set[str] = set()
    if payload.mode == "CASE_AUTHOR":
        # 用例编写模板不依赖执行快照，历史执行 ID 在该模式下忽略。
        variables = _author_sandbox_variables()
    elif payload.execution_id:
        record = await db.get(ExecutionRecord, payload.execution_id)
        if record is None:
            raise NotFoundError("历史执行快照不存在")
        secrets = await _collect_sandbox_secret_values(db, record)
        env_variables = await _collect_sandbox_env_variables(db, record)
        turns = [
            redact_secrets(
                {
                    "turn_index": turn.turn_index,
                    "query": turn.query,
                    "final_answer": turn.final_answer,
                    "session_id": turn.session_id,
                    "raw_db_data": turn.raw_db_data,
                },
                secrets,
            )
            for turn in record.turns
        ]
        if payload.mode == "JUDGE":
            variables = build_judge_variables(
                record.case_snapshot or {},
                turns,
                record.termination_status or "COMPLETED",
                env_variables=env_variables,
            )
        elif payload.mode == "SELF_CHECK":
            snapshot = record.case_snapshot or {}
            variables = build_self_check_variables(
                snapshot=snapshot,
                turn_records=turns,
                judge_result=record.judge_result,
                judges=record.judges,
                fact_results=record.fact_results,
                rule_result=record.rule_result,
                total_score=record.total_score or 0.0,
                pass_threshold=float(
                    snapshot.get("pass_threshold") or settings.pass_threshold
                ),
                termination_status=record.termination_status or "COMPLETED",
            )
        else:
            snapshot = record.case_snapshot or {}
            history: list[dict[str, str]] = []
            for turn in turns:
                history.append({"role": "user", "content": turn["query"] or ""})
                history.append({"role": "assistant", "content": turn["final_answer"] or ""})
            hidden_items = snapshot.get("hidden_context") or []
            current_turn = len(turns) + 1
            max_turns = int(snapshot.get("max_turns") or 5)
            last_assistant_reply = next(
                (str(t.get("final_answer") or "") for t in reversed(turns) if t.get("final_answer")),
                "",
            )
            case_tags = snapshot.get("tags") or []
            variables = {
                "persona_description": snapshot.get("persona_description") or "企业财务人员",
                "user_goal": snapshot.get("user_goal") or "（未提供目标）",
                "hidden_context": "\n".join(
                    f"- {item.get('key')}: {item.get('content')}" for item in hidden_items
                )
                or "（无隐藏信息）",
                "current_turn": current_turn,
                "max_turns": max_turns,
                "remaining_turns": max(0, max_turns - current_turn),
                "is_first_turn": current_turn == 1,
                "is_last_turn": current_turn >= max_turns,
                "chat_history": format_history(history, style="text"),
                "last_assistant_reply": last_assistant_reply,
                "initial_query": str(snapshot.get("initial_query") or snapshot.get("query") or ""),
                "case_name": str(snapshot.get("name") or ""),
                "case_code": str(snapshot.get("code") or ""),
                "case_tags": "、".join(str(tag) for tag in case_tags) if case_tags else "",
            }
    elif payload.mode == "JUDGE":
        variables = {
            "case_type": "SINGLE",
            "case_name": "示例用例",
            "case_code": "CASE-DEMO-001",
            "case_tags": "账单核对",
            "first_query": "帮我查一下本月账单总额",
            "final_answer": "（暂无回复）",
            "user_goal": "核对本月账单金额",
            "persona_description": "企业财务人员",
            "request_variables": "{}",
            "chat_history": "（暂无对话）",
            "raw_db_data": "（无）",
            "expected_answer": "（未提供）",
            "actual_turns": 0,
            "max_turns": 1,
            "termination_status": "COMPLETED",
        }
    elif payload.mode == "SELF_CHECK":
        variables = {
            "case_name": "（未选择历史执行，无法回放真实上下文）",
            "case_code": "CASE-DEMO-001",
            "case_type": "SINGLE",
            "judge_total_score": 0,
            "pass_threshold": settings.pass_threshold,
            "termination_status": "COMPLETED",
            "actual_turns": 0,
            "max_turns": 1,
            "judge_error_tags": "（无）",
            "judge_reasons": "（未产出裁判理由，可绑定一条历史失败执行回放真实理由）",
            "rule_failures": "（本用例未执行规则硬校验）",
            "expected_answer": "（未提供）",
            "first_query": "（无输入）",
            "chat_history": "（暂无对话）",
            "final_answer": "（无回复）",
        }
    else:
        variables = {
            "persona_description": "企业财务人员",
            "user_goal": "（未提供目标）",
            "hidden_context": "（无隐藏信息）",
            "current_turn": 1,
            "max_turns": 5,
            "remaining_turns": 4,
            "is_first_turn": True,
            "is_last_turn": False,
            "chat_history": "（暂无对话）",
            "last_assistant_reply": "",
            "initial_query": "",
            "case_name": "示例用例",
            "case_code": "CASE-DEMO-001",
            "case_tags": "",
        }
    if payload.variables:
        variables.update(payload.variables)
    if secrets:
        # 回放路径最终兜底：任何由历史执行拼装出的文本（chat_history /
        # first_query / final_answer / expected_answer 等）在发送 LLM 前再次脱敏。
        variables = {key: redact_secrets(value, secrets) for key, value in variables.items()}
    return variables


# ARCH-001 §4.2 补齐：Prompt 模板的影响面预检 / 上游 Diff 吸收 / DOMAIN→PLATFORM 提升 / 软废弃
# （Fork / Publish / Request-Publish 已由既有端点提供）
register_collaboration_routes(
    router,
    PROMPT_SPEC,
    serialize=lambda asset: PromptListItem.model_validate(asset).model_dump(),
    include=frozenset({"impact", "sync", "promote", "deprecate"}),
)
