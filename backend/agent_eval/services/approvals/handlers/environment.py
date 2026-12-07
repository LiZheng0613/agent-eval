"""ARCH-009 §5.3：项目内个人环境转共享审批 Handler。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import ForbiddenError, NotFoundError, ValidationError
from agent_eval.core.project_scope import compute_project_permissions
from agent_eval.models.enums import ApprovalKind
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.workspace import Project
from agent_eval.services.approvals.handlers.base import (
    ApprovalDraft,
    ApprovalHandler,
    ReviewAction,
    canonical_hash,
)


class EnvironmentHandler(ApprovalHandler):
    kinds = frozenset({ApprovalKind.ENV_SHARE_IN_PROJECT.value})

    async def prepare(
        self,
        db: AsyncSession,
        *,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None,
    ) -> list[ApprovalDraft]:
        if project is None:
            raise ValidationError("缺少项目上下文，无法提交环境转共享申请")
        env_id = payload.get("env_id")
        if not isinstance(env_id, int):
            raise ValidationError("env_id 必填")
        env = await db.get(Environment, env_id)
        if env is None:
            raise NotFoundError("环境不存在")
        if int(env.project_id) != int(project.id):
            raise ValidationError("仅可申请将本项目环境转为共享")
        if env.owner_user_id is None or int(env.owner_user_id) != int(user.id):
            raise ForbiddenError("只能申请将自己的 PERSONAL 环境转为项目共享")
        if (env.visibility or "SHARED").upper() != "PERSONAL":
            raise ValidationError("仅 PERSONAL 个人环境可以申请转为项目共享")
        if env.is_archived:
            raise ValidationError("已归档环境不能转共享")
        project_row = await db.get(Project, int(project.id))
        perms, _ = await compute_project_permissions(db, user, project_row)
        if "environment:write" not in perms:
            raise ForbiddenError("申请环境转共享需要 environment:write 权限")
        if "env:manage_shared" in perms:
            raise ValidationError("你已具备共享环境管理权限，请直接编辑切换可见性")
        variables = (
            await db.execute(
                select(EnvironmentVariable).where(
                    EnvironmentVariable.environment_id == env.id
                )
            )
        ).scalars().all()
        variable_keys = sorted(str(item.key) for item in variables)
        secret_keys = sorted(str(item.key) for item in variables if item.is_secret)
        detail = {
            "env_code": env.code,
            "from_visibility": env.visibility,
            "to_visibility": "SHARED",
            "api_method": env.api_method,
            "api_path": env.api_path,
            "variable_keys": variable_keys,
            "secret_variable_keys": secret_keys,
            "has_basic_auth": bool(env.basic_auth),
            "has_mtls": bool(env.mtls),
            "last_health_status": env.last_health_status,
            "last_health_at": env.last_health_at.isoformat()
            if env.last_health_at
            else None,
        }
        return [
            ApprovalDraft(
                kind=kind,
                category="ASSET",
                target_scope="PROJECT",
                title=f"环境转共享申请 · {env.code}",
                summary=(
                    f"{user.username} 申请将个人环境 {env.code} 转为本项目共享"
                    f"（变量 {len(variable_keys)} 个，其中敏感 {len(secret_keys)} 个）"
                ),
                resource_type="environment",
                resource_id=int(env.id),
                resource_code=str(env.code),
                source_domain_id=int(project.domain_id),
                source_project_id=int(project.id),
                target_domain_id=int(project.domain_id),
                target_project_id=int(project.id),
                source_version=None,
                source_updated_at=env.updated_at,
                source_hash=canonical_hash(
                    {
                        "code": env.code,
                        "api_method": env.api_method,
                        "api_path": env.api_path,
                        "variable_keys": variable_keys,
                        "has_basic_auth": bool(env.basic_auth),
                        "has_mtls": bool(env.mtls),
                    }
                ),
                dedupe_key=f"ENV_SHARE:P:{project.id}:E:{env.id}",
                detail_json=detail,
                submit_note=payload.get("note"),
            )
        ]

    async def stale(self, db: AsyncSession, approval: Any) -> bool:
        if approval.resource_id is None:
            return True
        env = await db.get(Environment, int(approval.resource_id))
        if env is None or env.is_archived:
            return True
        if (env.visibility or "SHARED").upper() != "PERSONAL":
            return True
        if approval.source_hash:
            variables = (
                await db.execute(
                    select(EnvironmentVariable.key, EnvironmentVariable.is_secret).where(
                        EnvironmentVariable.environment_id == env.id
                    )
                )
            ).all()
            current = canonical_hash(
                {
                    "code": env.code,
                    "api_method": env.api_method,
                    "api_path": env.api_path,
                    "variable_keys": sorted(str(row[0]) for row in variables),
                    "has_basic_auth": bool(env.basic_auth),
                    "has_mtls": bool(env.mtls),
                }
            )
            if current != approval.source_hash:
                return True
        return False

    async def execute(
        self,
        db: AsyncSession,
        approval: Any,
        *,
        reviewer: CurrentUser,
        action: ReviewAction,
    ) -> int | None:
        if approval.resource_id is None:
            raise ValidationError("审批单缺少环境 ID")
        env = await db.get(Environment, int(approval.resource_id))
        if env is None or env.is_archived:
            raise NotFoundError("环境不存在或已归档")
        if (env.visibility or "SHARED").upper() != "PERSONAL":
            raise ValidationError("环境已不是 PERSONAL，无法转共享")
        env.visibility = "SHARED"
        env.owner_user_id = None
        write_audit(
            db,
            project_id=env.project_id,
            user=reviewer,
            action="environment.share_in_project",
            resource="environment",
            resource_id=env.id,
            detail={"approval_id": int(approval.id), "visibility": "SHARED"},
        )
        await db.flush()
        return int(env.id)


__all__ = ["EnvironmentHandler"]
