"""项目上下文解析：Header / PAT 锁定 / 成员角色与权限合并。"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.asset_scope import can_manage_domain_assets
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import (
    CurrentUser,
    ProjectInfo,
    can_write_domain_var,
    current_domain_code_var,
    current_domain_id_var,
    current_permissions_var,
    current_project_id_var,
    current_project_stage_var,
    current_project_var,
)
from agent_eval.core.permissions import (
    ALL_PERMISSION_CODES,
    DOMAIN_PERMISSION_CODES,
    PAT_FORBIDDEN_PERMISSIONS,
)
from agent_eval.db.session import apply_rls_context
from agent_eval.models.user import SysPermission, SysRole, sys_role_permission
from agent_eval.models.workspace import AgentDomain, DomainMember, Project, ProjectMember


@dataclass(frozen=True, slots=True)
class ProjectResolution:
    project: ProjectInfo
    permissions: frozenset[str]


def _context_required() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="缺少项目上下文，请通过 X-Project-Id 或 X-Project-Code 指定项目",
    )


def _forbidden(message: str = "没有访问该项目的权限") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=message)


def _scope_allows(scopes: frozenset[str], permission: str) -> bool:
    # Fail-Closed：空 scopes 不授予任何权限，PAT 必须在签发时显式声明范围。
    if not scopes or "*" in scopes:
        return False
    for scope in scopes:
        if scope == permission:
            return True
        if scope.endswith(":*") and permission.startswith(scope[:-1]):
            return True
    return False


def _pat_scope_type(user: CurrentUser) -> str:
    """规范化 PAT 作用域类型；历史缺失时按字段推断 PROJECT / USER / GLOBAL。"""
    scope_type = str(getattr(user, "token_scope_type", "") or "").strip().upper()
    if scope_type in {"GLOBAL", "USER", "PROJECT"}:
        return scope_type
    if getattr(user, "is_global_admin_token", False):
        return "GLOBAL"
    if user.is_pat and getattr(user, "allowed_project_ids", None) is not None:
        return "USER"
    if user.is_pat and user.project_id is not None:
        return "PROJECT"
    return ""


def is_token_project_allowed(user: CurrentUser, project_id: int | None) -> bool:
    """令牌项目锁与 ``allowed_project_ids`` 白名单的纯布尔判定（MCP 多项目防越权）。

    * 非令牌身份恒为 ``True``；
    * ``GLOBAL`` 令牌不受单项目锁约束；
    * ``PROJECT`` 令牌：仅绑定项目放行；
    * ``USER`` 令牌：声明了白名单时仅白名单内项目放行，未声明则跟随本人全部有权项目；
    * ``project_id`` 为 ``None``（平台级对象）不构成越界，交由后续权限校验兜底。

    A1-03：严格按 ``token_scope_type`` 分流，不再把请求头绑定后写入 ``project_id``
    的 ``USER`` 令牌误判为单项目锁定令牌。本函数**绝不抛异常**，供列表 / 范围计算等
    批量场景做交集裁剪。
    """
    if not user.is_pat or project_id is None:
        return True
    pid = int(project_id)
    if getattr(user, "is_global_admin_token", False):
        return True
    scope_type = _pat_scope_type(user)
    if scope_type == "GLOBAL":
        return True
    if scope_type == "PROJECT" and user.project_id is not None and pid != int(user.project_id):
        return False
    allowed = user.allowed_project_ids
    return allowed is None or pid in allowed


def assert_token_project_access(user: CurrentUser, project_id: int | None) -> None:
    """单资源读写前的令牌项目强校验：不满足时抛 ``403``，错误口径与项目解析入口一致。"""
    if is_token_project_allowed(user, project_id):
        return
    assert project_id is not None
    if (
        _pat_scope_type(user) == "PROJECT"
        and user.project_id is not None
        and int(project_id) != int(user.project_id)
    ):
        raise _forbidden("API Token 已锁定其他项目，禁止跨项目访问")
    raise _forbidden("目标项目不在该令牌的项目白名单内")


#: 令牌可用资格：目标项目角色必须持有任一令牌权限（签发 / 使用同一口径）
_TOKEN_ELIGIBILITY_PERMS: frozenset[str] = frozenset({"project:tokens:self", "project:tokens:manage"})


def _has_token_eligibility(role_perm_sets: list[frozenset[str]]) -> bool:
    return any(_TOKEN_ELIGIBILITY_PERMS & perms for perms in role_perm_sets)


async def _role_permissions(db: AsyncSession, role_id: int, role_code: str) -> frozenset[str]:
    """角色权限码（严格以 ``sys_role_permission`` 为准）。

    AUDIT-007：``sys_role_permission`` 为空时**不再回退**到代码默认权限。
    旧行为在管理员通过 ``PUT /roles/{id}/permissions`` 传 ``[]`` 清空内置角色后，
    运行时反而把代码里的默认全量权限重新赋回（fail-open）。现在一律 fail-closed
    返回空集；内置角色的默认权限由 :func:`agent_eval.services.auth.seed.sync_auth_seed`
    在角色创建 / 重置时写入，并对零权限行的可编辑内置角色自动补种。
    """
    del role_code  # 保留签名兼容既有调用方；权限不再依赖角色编码回退
    codes = (
        await db.execute(
            select(SysPermission.code)
            .join(
                sys_role_permission,
                sys_role_permission.c.permission_id == SysPermission.id,
            )
            .where(sys_role_permission.c.role_id == role_id)
        )
    ).scalars().all()
    return frozenset(codes)


async def domain_membership(
    db: AsyncSession, user_id: int, domain_id: int
) -> tuple[int, str, str] | None:
    """返回用户在指定业务域的 (role_id, role_code, status)；非成员返回 None。"""
    return (
        await db.execute(
            select(SysRole.id, SysRole.code, SysRole.status)
            .join(DomainMember, DomainMember.role_id == SysRole.id)
            .where(
                DomainMember.domain_id == domain_id,
                DomainMember.user_id == user_id,
                SysRole.scope == "DOMAIN",
            )
        )
    ).first()


async def domain_derived_role_ids(
    db: AsyncSession, user_id: int, domain_id: int, stage: str | None
) -> list[int]:
    """按业务域角色的 dev_role_id / qa_role_id 派生当前阶段的项目角色 ID。

    A-02：域派生角色必须同时满足 ``status == ACTIVE`` 且 ``scope == "PROJECT"``；
    禁用态或非 PROJECT 作用域的角色一律忽略，避免禁用派生角色继续计入域级权限向量。
    """
    rows = (
        await db.execute(
            select(SysRole.id, SysRole.dev_role_id, SysRole.qa_role_id, SysRole.status)
            .join(DomainMember, DomainMember.role_id == SysRole.id)
            .where(
                DomainMember.domain_id == domain_id,
                DomainMember.user_id == user_id,
                SysRole.scope == "DOMAIN",
            )
        )
    ).all()
    wanted = "qa_role_id" if (stage or "").upper() == "QA" else "dev_role_id"
    candidate_ids: list[int] = []
    for _rid, dev_role_id, qa_role_id, role_status in rows:
        if role_status != "ACTIVE":
            continue
        derived = qa_role_id if wanted == "qa_role_id" else dev_role_id
        if derived is not None and int(derived) not in candidate_ids:
            candidate_ids.append(int(derived))
    if not candidate_ids:
        return []
    active_ids = set(
        int(role_id)
        for role_id in (
            await db.execute(
                select(SysRole.id).where(
                    SysRole.id.in_(candidate_ids),
                    SysRole.status == "ACTIVE",
                    SysRole.scope == "PROJECT",
                )
            )
        )
        .scalars()
        .all()
    )
    return [role_id for role_id in candidate_ids if role_id in active_ids]


async def compute_domain_permissions(
    db: AsyncSession, user: CurrentUser, domain_id: int
) -> frozenset[str]:
    """用户在指定业务域的域级治理权限（仅 DOMAIN 作用域权限码）。

    R2-A05：超管全局令牌 ``ae_adm_`` 按显式 ``token.scopes`` 收敛授予域级治理权限；
    PROJECT / USER 令牌恒为空集；无匹配 scope 的全局令牌同样为空集（后续 403）。
    """
    from agent_eval.core.authz import is_platform_admin

    if user.is_pat:
        if user.is_global_admin_token and user.token_scopes is not None:
            perms = {
                p
                for p in DOMAIN_PERMISSION_CODES
                if _scope_allows(user.token_scopes, p)
            }
            # R2-A05：平台级 ``domain:manage`` 表示全局项目管理（含域读取 / 成员 / 项目配置），
            # 但域共享资产写权仍按 ``domain:asset_write``（或 ``domain:*``）显式 scope 收敛。
            if _scope_allows(user.token_scopes, "domain:manage"):
                perms |= DOMAIN_PERMISSION_CODES - {"domain:asset_write"}
            return frozenset(perms)
        return frozenset()
    if is_platform_admin(user):
        return DOMAIN_PERMISSION_CODES
    membership = await domain_membership(db, user.id, domain_id)
    if membership is None or membership[2] != "ACTIVE":
        return frozenset()
    perms = await _role_permissions(db, int(membership[0]), str(membership[1]))
    return frozenset(p for p in perms if p in DOMAIN_PERMISSION_CODES)


async def compute_project_permissions(
    db: AsyncSession,
    user: CurrentUser,
    project: Project,
    *,
    via_default: bool = False,
) -> tuple[frozenset[str], bool]:
    """计算用户在指定项目内的真实权限集合与业务域写权（无副作用）。

    ARCH-001 §3.3 唯一真相源：``直属 ProjectMember 权限 ∪ 所属域 DomainMember 按当前 stage
    派生的项目权限 ∪ (非 PAT 保留平台 audit:read) ∪ {"project:read"}``；
    直属与域派生均无命中时 Fail-Closed 返回 403。
    """
    from agent_eval.core.authz import is_platform_admin

    # MCP-01：令牌项目锁 / 白名单之外的项目一律不授予权限。这里返回空集而非抛异常，
    # 使审批范围计算、成员权威向量等批量调用方可以安全地把它当作「无权项目」裁剪掉；
    # 需要显式 403 的单资源场景由调用方使用 assert_token_project_access()。
    if not is_token_project_allowed(user, project.id):
        return frozenset(), False

    platform_admin = is_platform_admin(user)
    role_perm_sets: list[frozenset[str]] = []
    if platform_admin:
        merged: frozenset[str] = ALL_PERMISSION_CODES
    elif user.is_global_admin_token:
        # 超管全局令牌：全量权限按显式 token.scopes 收敛，不需要任何项目/领域成员关系
        assert user.token_scopes is not None
        merged = frozenset(
            p for p in ALL_PERMISSION_CODES if _scope_allows(user.token_scopes, p)
        )
    else:
        role_perm_sets = []
        row = (
            await db.execute(
                select(SysRole.id, SysRole.code, SysRole.status)
                .join(ProjectMember, ProjectMember.role_id == SysRole.id)
                .where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == user.id,
                    SysRole.scope == "PROJECT",
                )
            )
        ).first()
        if row is not None and row.status == "ACTIVE":
            role_perm_sets.append(await _role_permissions(db, row.id, row.code))

        # 业务域派生：DOMAIN_OWNER / DOMAIN_QA_LEAD / DOMAIN_DEV_LEAD / DOMAIN_VIEWER（含自定义域角色）
        derived_ids = await domain_derived_role_ids(db, user.id, project.domain_id, project.stage)
        derived_codes = (
            (
                await db.execute(
                    select(SysRole.id, SysRole.code).where(
                        SysRole.id.in_(derived_ids),
                        SysRole.scope == "PROJECT",
                        SysRole.status == "ACTIVE",
                    )
                )
            ).all()
            if derived_ids
            else []
        )
        for derived_id, derived_code in derived_codes:
            role_perm_sets.append(await _role_permissions(db, derived_id, derived_code))

        if not role_perm_sets:
            if via_default and not settings.is_production and not user.is_pat:
                role_perms = frozenset()
            else:
                raise _forbidden("不是该项目的成员")
        else:
            role_perms = frozenset().union(*role_perm_sets)
        # 非平台管理员（含任意 PAT）进入项目后，业务权限严格来源于项目成员/域派生角色；
        # 仅对非 PAT 保留平台级只读审计权，绝不并入业务写权。
        platform_keep = (
            (user.permissions & {"audit:read"}) if not user.is_pat else frozenset()
        )
        merged = frozenset(set(role_perms) | set(platform_keep) | {"project:read"})

    if user.is_pat and not user.is_global_admin_token:
        # Fail-Closed：PROJECT / USER 令牌必须有非空 scopes，且强制剔除平台/域治理/项目管理特权。
        if not user.token_scopes:
            merged = frozenset()
        else:
            merged = frozenset(
                p
                for p in merged
                if p not in PAT_FORBIDDEN_PERMISSIONS
                and _scope_allows(user.token_scopes, p)
            )
        # 目标项目必须实时具备令牌使用资格（tokens:self / tokens:manage）：
        # 仅持有 PROJECT_VIEWER 等只读角色的项目，USER PAT 不得进入；PROJECT PAT 被降权后同样失效。
        if not _has_token_eligibility(role_perm_sets):
            raise _forbidden("当前项目角色不具备使用 API 令牌的权限")

    can_write_domain = (
        user.is_global_admin_token
        and user.token_scopes is not None
        and _scope_allows(user.token_scopes, "domain:asset_write")
    ) or (
        not user.is_pat
        and (platform_admin or await can_manage_domain_assets(db, user, project.domain_id))
    )
    return merged, can_write_domain


async def resolve_project_for_user(
    db: AsyncSession,
    user: CurrentUser,
    *,
    project_id_header: str | None = None,
    project_code_header: str | None = None,
    allow_default: bool = True,
) -> ProjectResolution:
    """解析并激活项目上下文，返回合并后的权限集合。"""
    raw = (project_id_header or "").strip()
    code = (project_code_header or "").strip()

    project: Project | None = None
    via_default = False
    if raw:
        if raw.isdigit():
            project = await db.get(Project, int(raw))
        else:
            project = (
                await db.execute(select(Project).where(Project.code == raw))
            ).scalar_one_or_none()
    elif code:
        project = (
            await db.execute(select(Project).where(Project.code == code))
        ).scalar_one_or_none()

    # 显式传入的项目头非法 / 不存在时不得静默回退到令牌锁定项目（R1-D01 严格校验）。
    if (
        project is None
        and user.is_pat
        and _pat_scope_type(user) == "PROJECT"
        and user.project_id is not None
        and not raw
        and not code
    ):
        project = await db.get(Project, user.project_id)
    # MCP-04：任何 PAT（PROJECT / USER / GLOBAL）都不得回退 DEFAULT_PROJECT_CODE——
    # 未绑定项目的 USER / GLOBAL 令牌未显式指定项目时保持未绑定，由调用方拿到 403 /
    # MCP_PROJECT_REQUIRED，避免静默落到默认项目（超管全局令牌表现为「只能访问一个项目」）。
    if (
        project is None
        and allow_default
        and not raw
        and not code
        and not user.is_pat
        and settings.default_project_code
    ):
        project = (
            await db.execute(
                select(Project).where(Project.code == settings.default_project_code)
            )
        ).scalar_one_or_none()
        via_default = project is not None

    if project is None:
        if not raw and not code and not user.is_pat:
            raise _context_required()
        raise _forbidden("项目不存在或无权访问")

    assert_token_project_access(user, project.id)

    domain = await db.get(AgentDomain, project.domain_id)
    if domain is None or not domain.is_active:
        raise _forbidden("项目或所属业务域已停用")
    if not project.is_active:
        raise _forbidden("项目已停用")

    from agent_eval.core.authz import is_platform_admin

    merged: frozenset[str]
    can_write_domain: bool
    if user.is_pat or is_platform_admin(user) or not settings.cache_enabled:
        merged, can_write_domain = await compute_project_permissions(
            db, user, project, via_default=via_default
        )
    else:
        eu = await read_cache.get_epoch("u", user.id)
        ep = await read_cache.get_epoch("p", project.id)
        ed = await read_cache.get_epoch("d", project.domain_id)
        er = await read_cache.get_epoch("roles", "global")
        cache_key = (
            f"cache:authz:u{user.id}:p{project.id}:v{eu}.{ep}.{ed}.{er}"
        )
        cached = await read_cache.get_json(cache_key, domain="authz")
        if (
            isinstance(cached, dict)
            and isinstance(cached.get("permissions"), list)
        ):
            merged = frozenset(str(item) for item in cached["permissions"])
            can_write_domain = bool(cached.get("can_write_domain"))
        else:
            merged, can_write_domain = await compute_project_permissions(
                db, user, project, via_default=via_default
            )
            await read_cache.set_json(
                cache_key,
                {
                    "project": {
                        "id": project.id,
                        "code": project.code,
                        "stage": project.stage,
                        "domain_id": project.domain_id,
                        "domain_code": domain.code,
                        "is_active": bool(project.is_active),
                    },
                    "domain_active": bool(domain.is_active),
                    "permissions": sorted(merged),
                    "can_write_domain": can_write_domain,
                },
                ttl=settings.cache_authz_ttl_seconds,
            )
    info = ProjectInfo(
        id=project.id,
        code=project.code,
        stage=project.stage,
        domain_id=project.domain_id,
    )
    current_project_id_var.set(project.id)
    current_project_stage_var.set(project.stage)
    current_domain_id_var.set(project.domain_id)
    current_domain_code_var.set(str(domain.code) if domain.code else None)
    current_project_var.set(info)
    current_permissions_var.set(merged)
    can_write_domain_var.set(can_write_domain)
    await apply_rls_context(
        db,
        project.id,
        bypass_rls=False,
        domain_id=project.domain_id,
        can_write_domain=can_write_domain,
    )
    return ProjectResolution(project=info, permissions=merged)
