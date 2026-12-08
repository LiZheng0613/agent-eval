"""PostgreSQL 行级安全（RLS）迁移工具与运行时权限守卫。"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_eval.core.config import settings
from agent_eval.core.logging import get_logger

logger = get_logger(__name__)

STRICT_POLICY = "p_tenant_isolation"
HYBRID_SELECT_POLICY = "p_hybrid_select"
HYBRID_WRITE_POLICY = "p_hybrid_write"
CASE_FLOW_POLICY = "p_case_flow_participant"
USER_OWNED_POLICY = "p_user_owned"
APPROVAL_POLICY = "p_approval_participant"
SAVED_VIEW_POLICY = "p_case_saved_view_scope"
VIEW_DEFAULT_POLICY = "p_case_view_default_owner"


def _is_postgresql(op) -> bool:
    return op.get_bind().dialect.name == "postgresql"


def enable_strict_rls(op, table_name: str) -> None:
    """L3 强隔离表：ENABLE + FORCE，读写都必须匹配当前项目。"""
    if not _is_postgresql(op):
        return
    op.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
    op.execute(text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
    op.execute(text(f"DROP POLICY IF EXISTS {STRICT_POLICY} ON {table_name}"))
    op.execute(
        text(
            f"""
            CREATE POLICY {STRICT_POLICY} ON {table_name}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            )
            """
        )
    )


def enable_hybrid_rls(op, table_name: str) -> None:
    """L2 三级共享：平台 / 业务域 / 阶段空间。

    - 读：平台共享 + 当前业务域共享 + 当前阶段私有；
    - 写：平台共享仅 allow bypass（平台管理员），业务域共享需匹配当前域，
      阶段私有需匹配当前项目。
    """
    if not _is_postgresql(op):
        return
    op.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
    op.execute(text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
    op.execute(text(f"DROP POLICY IF EXISTS {HYBRID_SELECT_POLICY} ON {table_name}"))
    op.execute(text(f"DROP POLICY IF EXISTS {HYBRID_WRITE_POLICY} ON {table_name}"))
    op.execute(
        text(
            f"""
            CREATE POLICY {HYBRID_SELECT_POLICY} ON {table_name}
            FOR SELECT
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR (project_id IS NULL AND domain_id IS NULL)
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                OR (
                    project_id IS NULL
                    AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
                )
            )
            """
        )
    )
    op.execute(
        text(
            f"""
            CREATE POLICY {HYBRID_WRITE_POLICY} ON {table_name}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                OR (
                    project_id IS NULL
                    AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
                    AND current_setting('app.can_write_domain', true) = 'on'
                )
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                OR (
                    project_id IS NULL
                    AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
                    AND current_setting('app.can_write_domain', true) = 'on'
                )
            )
            """
        )
    )


def disable_rls(op, table_name: str) -> None:
    """可逆关闭 RLS（downgrade 用）。"""
    if not _is_postgresql(op):
        return
    for policy in (
        STRICT_POLICY,
        HYBRID_SELECT_POLICY,
        HYBRID_WRITE_POLICY,
        CASE_FLOW_POLICY,
        USER_OWNED_POLICY,
        APPROVAL_POLICY,
        SAVED_VIEW_POLICY,
        VIEW_DEFAULT_POLICY,
    ):
        op.execute(text(f"DROP POLICY IF EXISTS {policy} ON {table_name}"))
    op.execute(text(f"ALTER TABLE {table_name} DISABLE ROW LEVEL SECURITY"))


def enable_saved_view_rls(op, table_name: str = "case_saved_view") -> None:
    """ARCH-010 个人 / 团队保存视图：项目 + 可见范围双维度 RLS。

    - ``TEAM``：同项目成员可读可写（写权限仍由应用层 ``case:update`` 二次校验）；
    - ``PERSONAL``：仅 ``owner_user_id`` 本人可见可写；
    - 受控跨用户运维（清理默认指针）通过 ``app.bypass_rls=on``。

    PostgreSQL 多条 PERMISSIVE 策略以 ``OR`` 组合，因此必须先删除建表阶段
    （``l7f8a9b0c1d2``）遗留的项目维度 ``p_tenant_isolation``；否则同项目
    其他成员仍能读到他人的 ``PERSONAL`` 视图，个人隔离被静默放宽。
    """
    if not _is_postgresql(op):
        return
    op.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
    op.execute(text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
    op.execute(text(f"DROP POLICY IF EXISTS {STRICT_POLICY} ON {table_name}"))
    op.execute(text(f"DROP POLICY IF EXISTS {SAVED_VIEW_POLICY} ON {table_name}"))
    op.execute(
        text(
            f"""
            CREATE POLICY {SAVED_VIEW_POLICY} ON {table_name}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR (
                    project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                    AND (
                        scope = 'TEAM'
                        OR owner_user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
                    )
                )
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR (
                    project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                    AND (
                        scope = 'TEAM'
                        OR owner_user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
                    )
                )
            )
            """
        )
    )


def enable_strict_user_project_rls(
    op, table_name: str = "case_view_default"
) -> None:
    """ARCH-010 个人默认视图指针：仅当前项目下 ``user_id`` 本人可见可写。

    同样需要删除建表阶段遗留的 ``p_tenant_isolation``，否则 PERMISSIVE
    ``OR`` 语义会让同项目其他成员读到他人的默认视图指针。
    """
    if not _is_postgresql(op):
        return
    op.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
    op.execute(text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
    op.execute(text(f"DROP POLICY IF EXISTS {STRICT_POLICY} ON {table_name}"))
    op.execute(text(f"DROP POLICY IF EXISTS {VIEW_DEFAULT_POLICY} ON {table_name}"))
    op.execute(
        text(
            f"""
            CREATE POLICY {VIEW_DEFAULT_POLICY} ON {table_name}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR (
                    project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                    AND user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
                )
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR (
                    project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                    AND user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
                )
            )
            """
        )
    )


def enable_case_promotion_rls(op, table_name: str = "case_promotion") -> None:
    """域级晋级单：源项目与目标项目双方都可读写同一条流转记录。

    ``case_promotion`` 表已在 ``i4d5e6f7a8b9`` 删除；本函数仅供历史迁移的
    ``downgrade()`` 还原旧表结构时使用，运行时代码不得再调用。
    """
    if not _is_postgresql(op):
        return
    op.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
    op.execute(text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
    op.execute(text(f"DROP POLICY IF EXISTS {CASE_FLOW_POLICY} ON {table_name}"))
    op.execute(
        text(
            f"""
            CREATE POLICY {CASE_FLOW_POLICY} ON {table_name}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR (
                    domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
                    AND (
                        source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                        OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                    )
                )
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR (
                    domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
                    AND (
                        source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                        OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                    )
                )
            )
            """
        )
    )


def enable_user_owned_rls(op, table_name: str) -> None:
    """用户私有表（ARCH-007）：仅 ``app.current_user_id`` 本人可见可写。

    Cron / 受控跨用户服务通过 ``open_bypass_session()``（``app.bypass_rls=on``）
    读取全量数据；业务投递前仍会按目标用户实时三层 RBAC 重新验权。
    """
    if not _is_postgresql(op):
        return
    op.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
    op.execute(text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
    op.execute(text(f"DROP POLICY IF EXISTS {USER_OWNED_POLICY} ON {table_name}"))
    op.execute(
        text(
            f"""
            CREATE POLICY {USER_OWNED_POLICY} ON {table_name}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR user_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
            )
            """
        )
    )


def enable_approval_rls(op, table_name: str = "approval_request") -> None:
    """ARCH-009：审批单参与人可见可写（申请人 / 源项目 / 目标项目 / 目标域写权）。

    ``ENABLE + FORCE ROW LEVEL SECURITY``；平台级审批（DOMAIN_REGISTRATION /
    USER_REGISTRATION / ASSET_PROMOTE_PLATFORM）由受控 bypass 会话与全局实时
    RBAC 硬过滤兜底，普通请求不会拿到全平台审批单。
    """
    if not _is_postgresql(op):
        return
    op.execute(text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))
    op.execute(text(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY"))
    op.execute(text(f"DROP POLICY IF EXISTS {APPROVAL_POLICY} ON {table_name}"))
    op.execute(
        text(
            f"""
            CREATE POLICY {APPROVAL_POLICY} ON {table_name}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR requested_by_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
                OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                OR (
                    target_scope = 'DOMAIN'
                    AND target_domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
                    AND current_setting('app.can_write_domain', true) = 'on'
                )
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR requested_by_id = NULLIF(current_setting('app.current_user_id', true), '')::integer
                OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
                OR (
                    target_scope = 'DOMAIN'
                    AND target_domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
                    AND current_setting('app.can_write_domain', true) = 'on'
                )
            )
            """
        )
    )


async def verify_rls_runtime_role(engine: AsyncEngine) -> None:
    """启动期校验：运行时账号不得为 SUPERUSER 或 BYPASSRLS。

    生产环境强制开启；开发环境由 ``ENFORCE_RLS_RUNTIME_CHECK`` 控制。
    """
    if engine.dialect.name != "postgresql":
        return
    if not (settings.enforce_rls_runtime_check or settings.is_production):
        return
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT current_user, rolsuper, rolbypassrls "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            )
        ).first()
        await conn.rollback()
    if row is None:
        raise RuntimeError("无法识别当前 PostgreSQL 运行时账号，拒绝启动")
    user, is_super, bypass_rls = row
    if is_super or bypass_rls:
        logger.error(
            "RLS 运行时守卫失败：current_user=%s rolsuper=%s rolbypassrls=%s",
            user,
            is_super,
            bypass_rls,
        )
        raise RuntimeError(
            f"运行时数据库账号 {user!r} 具备 SUPERUSER/BYPASSRLS 权限，"
            "会绕过行级安全，拒绝启动。请改用低权限业务账号。"
        )
