"""工作空间访问解析：三层合并（平台 → 业务域 → 项目）与可见项目集合。

ARCH-001 §3.3 / §6.3：``/workspaces/my``、多领域总览与聚合审批共用本模块，
保证「未授权领域 100% 不可见」与 ``WHERE project_id IN (<allowed_ids>)`` 硬过滤口径一致。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.context import CurrentUser
from agent_eval.core.permissions import DOMAIN_PERMISSION_CODES
from agent_eval.models.user import SysRole
from agent_eval.models.workspace import AgentDomain, DomainMember, Project, ProjectMember


@dataclass(slots=True)
class WorkspaceAccessRow:
    """用户对一个项目的可见性来源。"""

    project: Project
    domain: AgentDomain
    role_code: str | None
    role_name: str | None
    role_source: str  # PLATFORM / PROJECT / DOMAIN
    domain_role_code: str | None
    domain_role_name: str | None
    domain_permissions: frozenset[str]


@dataclass(slots=True)
class WorkspaceAccess:
    rows: list[WorkspaceAccessRow]
    domain_role_codes: frozenset[str]

    @property
    def allowed_project_ids(self) -> list[int]:
        return sorted({row.project.id for row in self.rows})

    def domain_ids(self) -> list[int]:
        return sorted({row.domain.id for row in self.rows})


async def _domain_memberships(
    db: AsyncSession, user_id: int
) -> dict[int, tuple[SysRole, frozenset[str]]]:
    """用户全部活跃业务域成员关系：domain_id → (域角色, 域级治理权限)。"""
    from agent_eval.core.project_scope import _role_permissions

    rows = (
        await db.execute(
            select(DomainMember.domain_id, SysRole)
            .join(SysRole, SysRole.id == DomainMember.role_id)
            .where(
                DomainMember.user_id == user_id,
                SysRole.status == "ACTIVE",
                SysRole.scope == "DOMAIN",
            )
        )
    ).all()
    result: dict[int, tuple[SysRole, frozenset[str]]] = {}
    for domain_id, role in rows:
        perms = await _role_permissions(db, int(role.id), str(role.code))
        result[int(domain_id)] = (
            role,
            frozenset(p for p in perms if p in DOMAIN_PERMISSION_CODES),
        )
    return result


async def _project_roles_by_ids(db: AsyncSession, role_ids: set[int]) -> dict[int, SysRole]:
    """派生 PROJECT 角色必须是 ACTIVE：被禁用的派生角色不得带来任何项目可见性。"""
    if not role_ids:
        return {}
    rows = (
        await db.execute(
            select(SysRole).where(
                SysRole.id.in_(role_ids),
                SysRole.status == "ACTIVE",
                SysRole.scope == "PROJECT",
            )
        )
    ).scalars().all()
    return {int(role.id): role for role in rows}


async def resolve_workspace_access(
    db: AsyncSession, user: CurrentUser, *, include_inactive: bool = False
) -> WorkspaceAccess:
    """三层合并用户可见的项目列表（唯一真相源）。

    - 平台管理员（非令牌）：全部活跃项目，``role_source=PLATFORM``；
    - ``PROJECT`` 令牌：仅锁定项目（且仍需实时成员关系）；
    - ``USER`` 令牌：跟随本人全部有权项目，并受 ``allowed_project_ids`` 白名单约束；
    - 普通用户：直属 ``ProjectMember`` ∪ ``DomainMember`` 按 stage 派生（派生角色为空则该项目不可见）。
    """
    from agent_eval.core.authz import is_platform_admin

    domain_members = await _domain_memberships(db, user.id)
    derived_ids: set[int] = set()
    for role, _perms in domain_members.values():
        for rid in (role.dev_role_id, role.qa_role_id):
            if rid is not None:
                derived_ids.add(int(rid))

    rows: list[WorkspaceAccessRow] = []
    global_admin_token = bool(getattr(user, "is_global_admin_token", False))
    if is_platform_admin(user) or global_admin_token:
        stmt = select(Project, AgentDomain).join(AgentDomain, AgentDomain.id == Project.domain_id)
        if not include_inactive:
            stmt = stmt.where(AgentDomain.is_active.is_(True), Project.is_active.is_(True))
        for project, domain in (await db.execute(stmt.order_by(AgentDomain.id, Project.id))).all():
            if global_admin_token:
                # A-10：GLOBAL 超管令牌可发现全量活跃工作区，但域权限仍严格按 token scopes 收敛。
                from agent_eval.core.project_scope import compute_domain_permissions

                domain_permissions = await compute_domain_permissions(db, user, int(domain.id))
            else:
                domain_permissions = DOMAIN_PERMISSION_CODES
            rows.append(
                WorkspaceAccessRow(
                    project=project,
                    domain=domain,
                    role_code="SYSTEM_ADMIN",
                    role_name="系统管理员",
                    role_source="PLATFORM",
                    domain_role_code="DOMAIN_OWNER",
                    domain_role_name="领域负责人",
                    domain_permissions=domain_permissions,
                )
            )
        return WorkspaceAccess(rows=rows, domain_role_codes=frozenset())

    # 直属项目成员
    direct = (
        await db.execute(
            select(ProjectMember.project_id, SysRole)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(
                ProjectMember.user_id == user.id,
                SysRole.status == "ACTIVE",
                SysRole.scope == "PROJECT",
            )
        )
    ).all()
    direct_roles: dict[int, SysRole] = {}
    for project_id, role in direct:
        if project_id not in direct_roles:
            direct_roles[int(project_id)] = role

    # 域派生：同域各阶段项目
    derived_by_domain: dict[int, dict[str, SysRole | None]] = {}
    if domain_members:
        role_map = await _project_roles_by_ids(db, derived_ids)
        for domain_id, (role, _perms) in domain_members.items():
            derived_by_domain[domain_id] = {
                "DEV": role_map.get(int(role.dev_role_id)) if role.dev_role_id is not None else None,
                "QA": role_map.get(int(role.qa_role_id)) if role.qa_role_id is not None else None,
            }

    wanted_project_ids = set(direct_roles) | set(domain_members)
    stmt = select(Project, AgentDomain).join(AgentDomain, AgentDomain.id == Project.domain_id)
    if wanted_project_ids:
        stmt = stmt.where(
            (Project.id.in_(list(direct_roles))) | (Project.domain_id.in_(list(domain_members)))
        )
    else:
        stmt = stmt.where(False)  # type: ignore[arg-type]
    if not include_inactive:
        stmt = stmt.where(AgentDomain.is_active.is_(True), Project.is_active.is_(True))
    if user.is_pat:
        from agent_eval.core.project_scope import _pat_scope_type

        # A1-03：仅 PROJECT（或历史单项目锁定）令牌按 project_id 单项目锁定；
        # USER PAT 即使经 X-Project-Id 绑定了请求项目，也必须继续使用白名单。
        if _pat_scope_type(user) == "PROJECT" and user.project_id is not None:
            stmt = stmt.where(Project.id == user.project_id)
        if user.allowed_project_ids is not None:
            allowed = list(user.allowed_project_ids)
            stmt = stmt.where(Project.id.in_(allowed)) if allowed else stmt.where(False)  # type: ignore[arg-type]

    from agent_eval.core.project_scope import _role_permissions

    role_perms_cache: dict[int, frozenset[str]] = {}

    async def _cached_perms(role: SysRole) -> frozenset[str]:
        rid = int(role.id)
        cached = role_perms_cache.get(rid)
        if cached is None:
            cached = await _role_permissions(db, rid, str(role.code))
            role_perms_cache[rid] = cached
        return cached

    for project, domain in (await db.execute(stmt.order_by(AgentDomain.id, Project.id))).all():
        pid, did = int(project.id), int(domain.id)
        direct_role = direct_roles.get(pid)
        derived = (
            derived_by_domain.get(did, {}).get(str(project.stage or "").upper())
            if did in domain_members
            else None
        )
        if direct_role is not None and derived is not None:
            # 防角色遮蔽回缩：同时存在直属团队角色与更高权限的域派生角色时，
            # 以更高权限角色展示来源，避免历史低权限直属角色覆盖域负责人/主管视角。
            direct_perms = await _cached_perms(direct_role)
            derived_perms = await _cached_perms(derived)
            if direct_perms < derived_perms:
                role_code, role_name, source = str(derived.code), str(derived.name), "DOMAIN"
            else:
                role_code, role_name, source = str(direct_role.code), str(direct_role.name), "PROJECT"
        elif direct_role is not None:
            role_code, role_name, source = str(direct_role.code), str(direct_role.name), "PROJECT"
        elif derived is not None:
            role_code, role_name, source = str(derived.code), str(derived.name), "DOMAIN"
        else:
            continue  # 域角色未派生该阶段 → 无访问权限，不可见
        domain_role, domain_perms = domain_members.get(
            did, (None, frozenset())  # type: ignore[arg-type]
        )
        rows.append(
            WorkspaceAccessRow(
                project=project,
                domain=domain,
                role_code=role_code,
                role_name=role_name,
                role_source=source,
                domain_role_code=str(domain_role.code) if domain_role is not None else None,
                domain_role_name=str(domain_role.name) if domain_role is not None else None,
                domain_permissions=domain_perms,
            )
        )
    return WorkspaceAccess(
        rows=rows,
        domain_role_codes=frozenset(str(role.code) for role, _ in domain_members.values()),
    )
