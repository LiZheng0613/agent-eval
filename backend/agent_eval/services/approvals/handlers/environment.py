"""ARCH-009 §5.3：项目内个人环境转共享审批 Handler。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import (
    ApprovalSourceStaleError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.project_scope import compute_project_permissions
from agent_eval.models.enums import ApprovalKind
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.approvals.handlers.base import (
    ApprovalDraft,
    ApprovalHandler,
    ReviewAction,
    canonical_hash,
    inactive_scope_reason,
)


class EnvironmentHandler(ApprovalHandler):
    kinds = frozenset({ApprovalKind.ENV_SHARE_IN_PROJECT.value})

    async def _fingerprint(self, db: AsyncSession, env: Environment) -> dict[str, Any]:
        """ANTI-P1-04：覆盖全部可影响执行语义 / 安全边界的字段。

        只保留变量键名与敏感键名，绝不把变量值写入摘要；``base_url`` /
        ``headers_template`` 等一旦变化也必须触发 STALE，避免审批人看到的
        是旧连接配置。
        """
        variables = (
            await db.execute(
                select(EnvironmentVariable.key, EnvironmentVariable.is_secret).where(
                    EnvironmentVariable.environment_id == env.id
                )
            )
        ).all()
        return {
            "code": env.code,
            # AUDIT-015：环境归属纳入指纹——归属易主（A 的 PERSONAL 环境被 B 切回自己的
            # PERSONAL）后旧申请必须判定漂移，防止误公开他人个人环境凭据。
            "owner_user_id": env.owner_user_id,
            "base_url": env.base_url,
            "health_path": env.health_path,
            "api_method": env.api_method,
            "api_path": env.api_path,
            "is_stream": bool(env.is_stream),
            "timeout_seconds": env.timeout_seconds,
            "max_concurrency": env.max_concurrency,
            "verify_ssl": bool(env.verify_ssl),
            "session_mode": env.session_mode,
            "headers_template": env.headers_template,
            "body_template": env.body_template,
            "cookies_template": env.cookies_template,
            "extractors": env.extractors,
            "pre_hook": env.pre_hook,
            "pre_hooks": env.pre_hooks,
            "variable_keys": sorted(str(row[0]) for row in variables),
            "secret_variable_keys": sorted(
                str(row[0]) for row in variables if row[1]
            ),
            "has_basic_auth": bool(env.basic_auth),
            "has_mtls": bool(env.mtls),
        }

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
        project_row = await db.get(Project, int(project.id))
        if project_row is None or not project_row.is_active:
            raise ConflictError("项目不存在或已停用，不能提交环境转共享申请")
        domain_row = await db.get(AgentDomain, int(project_row.domain_id))
        if domain_row is None or not domain_row.is_active:
            raise ConflictError("所属业务域不存在或已停用，不能提交环境转共享申请")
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
        perms, _ = await compute_project_permissions(db, user, project_row)
        if "environment:write" not in perms:
            raise ForbiddenError("申请环境转共享需要 environment:write 权限")
        if "env:manage_shared" in perms:
            raise ValidationError("你已具备共享环境管理权限，请直接编辑切换可见性")
        fingerprint = await self._fingerprint(db, env)
        variable_keys = list(fingerprint["variable_keys"])
        secret_keys = list(fingerprint["secret_variable_keys"])
        detail = {
            "env_code": env.code,
            "from_visibility": env.visibility,
            "to_visibility": "SHARED",
            "base_url": env.base_url,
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
                source_hash=canonical_hash(fingerprint),
                dedupe_key=f"ENV_SHARE:P:{project.id}:E:{env.id}",
                detail_json=detail,
                submit_note=payload.get("note"),
            )
        ]

    async def stale(self, db: AsyncSession, approval: Any) -> bool:
        if approval.resource_id is None:
            return True
        if await inactive_scope_reason(db, approval) is not None:
            return True
        env = await db.get(Environment, int(approval.resource_id))
        if env is None or env.is_archived:
            return True
        if (env.visibility or "SHARED").upper() != "PERSONAL":
            return True
        # AUDIT-015：归属已不是申请人 → 漂移
        if env.owner_user_id is None or (
            approval.requested_by_id is not None
            and int(env.owner_user_id) != int(approval.requested_by_id)
        ):
            return True
        if approval.source_hash:
            current = canonical_hash(await self._fingerprint(db, env))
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
        # A-04：执行前复核项目与业务域仍活跃，禁止向停用租户写入共享环境。
        if await inactive_scope_reason(db, approval) is not None:
            raise ApprovalSourceStaleError("审批关联项目或业务域已停用，审批单已置为 STALE")
        # A-03：FOR UPDATE + populate_existing 获取最新环境行后复核冻结摘要。
        env = (
            await db.execute(
                select(Environment)
                .where(Environment.id == int(approval.resource_id))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if env is None or env.is_archived:
            raise ApprovalSourceStaleError("环境不存在或已归档，审批单已置为 STALE")
        if (env.visibility or "SHARED").upper() != "PERSONAL":
            raise ApprovalSourceStaleError("环境已不是 PERSONAL，审批单已置为 STALE")
        # AUDIT-015：执行前再次断言归属仍是申请人，防止归属易主后误公开他人个人环境
        if env.owner_user_id is None or (
            approval.requested_by_id is not None
            and int(env.owner_user_id) != int(approval.requested_by_id)
        ):
            raise ApprovalSourceStaleError("环境归属已变更，审批单已置为 STALE")
        if approval.source_hash:
            current_hash = canonical_hash(await self._fingerprint(db, env))
            if current_hash != approval.source_hash:
                raise ApprovalSourceStaleError("环境配置已漂移，审批单已置为 STALE")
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
