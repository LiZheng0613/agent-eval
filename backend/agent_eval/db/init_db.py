"""数据库初始化：创建库、升级表结构、写入种子数据。

表结构只由 Alembic 维护，本脚本内部调用 ``agent_eval.db.migrations.upgrade_schema``，
不再使用 ``create_all`` 与 ``alembic stamp``，保证全项目只有一条建表链路。

用法（在 backend 目录下）：
    python -m agent_eval.db.init_db            # 建库 + 升级表结构 + 出厂基线（Prompt/权限/角色）
    python -m agent_eval.db.init_db --demo     # 额外写入演示业务域/团队/环境/模型/用例
    python -m agent_eval.db.init_db --demo --reset  # 清空全部用例后重建演示数据

出厂基线不预制任何业务域、团队或演示数据；仅保留内置 Prompt（V1）、权限目录、
内置角色与引导管理员。默认视图由前端在未保存自定义视图时按系统配置渲染。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable

import psycopg
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import make_url

from agent_eval.core.config import settings
from agent_eval.core.logging import get_logger
from agent_eval.db.migrations import upgrade_schema
from agent_eval.db.seed import seed_builtin_prompts
from agent_eval.db.session import SessionLocal, engine, open_bypass_session
from agent_eval.services.auth.seed import sync_auth_seed

logger = get_logger(__name__)


def ensure_database() -> None:
    """连接维护库，创建目标数据库（若不存在）。"""
    target = make_url(settings.sync_migration_database_url)
    target_db = target.database or settings.postgres_db
    maintenance = target.set(
        drivername="postgresql", database=settings.postgres_maintenance_db
    )
    try:
        with psycopg.connect(
            maintenance.render_as_string(hide_password=False), autocommit=True
        ) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (target_db,))
            if cur.fetchone() is None:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} ENCODING 'UTF8' TEMPLATE template0").format(
                        sql.Identifier(target_db)
                    )
                )
                logger.info("数据库已创建: %s", target_db)
            else:
                logger.info("数据库已存在: %s", target_db)
    except psycopg.errors.DuplicateDatabase:
        logger.info("数据库已存在: %s", target_db)
    except psycopg.errors.InsufficientPrivilege as exc:
        raise RuntimeError(
            f"当前 PostgreSQL 账号无权创建数据库，请先手动创建 {target_db!r}，"
            "或改用具备 CREATEDB 权限的账号。"
        ) from exc
    except psycopg.OperationalError as exc:
        raise RuntimeError(
            f"无法连接 PostgreSQL {target.host or settings.postgres_host}:"
            f"{target.port or settings.postgres_port}，请确认服务已启动、账号密码正确。"
        ) from exc


async def upgrade_database() -> None:
    """统一走 Alembic 升级表结构（空库会按迁移脚本从零建表）。"""
    import agent_eval.models  # noqa: F401  # 注册全部表结构
    from agent_eval.db.base import Base

    await asyncio.to_thread(upgrade_schema)
    logger.info("数据表已就绪，共 %d 张", len(Base.metadata.tables))


def ensure_app_role() -> None:
    """幂等创建低权限运行账号并授予 DML 权限（老数据卷同样生效）。"""
    app_user = settings.db_app_user.strip()
    app_password = settings.db_app_password
    if not app_user or not app_password:
        logger.info("未配置 DB_APP_USER/DB_APP_PASSWORD，跳过运行时低权限账号初始化")
        return

    target = make_url(settings.sync_migration_database_url)
    migration_user = target.username or ""
    if app_user == migration_user:
        logger.info("DB_APP_USER 与迁移账号相同，跳过双角色初始化")
        return

    db_name = target.database or settings.postgres_db
    conn_str = target.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(conn_str, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (app_user,))
        exists = cur.fetchone() is not None
        if exists:
            cur.execute(
                sql.SQL(
                    "ALTER ROLE {} WITH LOGIN PASSWORD {} "
                    "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"
                ).format(sql.Identifier(app_user), sql.Literal(app_password))
            )
        else:
            cur.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD {} "
                    "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"
                ).format(sql.Identifier(app_user), sql.Literal(app_password))
            )
        cur.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(db_name), sql.Identifier(app_user)
            )
        )
        cur.execute(
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(app_user))
        )
        cur.execute(
            sql.SQL(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}"
            ).format(sql.Identifier(app_user))
        )
        cur.execute(
            sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}").format(
                sql.Identifier(app_user)
            )
        )
        cur.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
            ).format(sql.Identifier(app_user))
        )
        cur.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                "GRANT USAGE, SELECT ON SEQUENCES TO {}"
            ).format(sql.Identifier(app_user))
        )
    logger.info("运行时低权限账号已就绪: %s", app_user)


class InitGuardError(RuntimeError):
    """破坏性初始化被防护规则拦截（R2 FINAL-35）。"""


def guard_destructive_init(
    *,
    with_demo: bool,
    reset: bool,
    force_reset: bool = False,
    is_interactive: bool | None = None,
    confirm: Callable[[str], str] | None = None,
) -> None:
    """破坏性初始化防护，必须在触碰任何表之前调用。

    * 生产环境（``APP_ENV=production``）硬拒绝 ``--reset`` 与 ``--demo``；
    * 非生产 ``--reset``：未显式 ``--force-reset`` 时，非交互终端直接拒绝；
      交互终端需人工确认（默认取消）。
    """
    if settings.is_production:
        if reset:
            raise InitGuardError("生产环境禁止执行 --reset（会跨租户清空用例/执行/任务等数据）")
        if with_demo:
            raise InitGuardError("生产环境禁止执行 --demo（演示固定口令账号不得在生产创建）")
        return
    if not reset or force_reset:
        return
    interactive = sys.stdin.isatty() if is_interactive is None else is_interactive
    if not interactive:
        raise InitGuardError(
            "非交互终端执行 --reset 必须显式传入 --force-reset；"
            "该操作会清空全部用例、执行记录、任务与审计日志，请确认已备份。"
        )
    prompt = "即将清空全部用例/执行记录/任务/审计日志并重建演示数据，确认继续？[y/N] "
    reader = confirm or input
    answer = reader(prompt).strip().lower()
    if answer not in {"y", "yes"}:
        raise InitGuardError("已取消 --reset")


async def init_database(
    with_demo: bool = False,
    reset: bool = False,
    *,
    force_reset: bool = False,
    confirm: Callable[[str], str] | None = None,
) -> None:
    guard_destructive_init(with_demo=with_demo, reset=reset, force_reset=force_reset, confirm=confirm)
    ensure_database()
    await upgrade_database()
    await asyncio.to_thread(ensure_app_role)
    async with open_bypass_session() as db:
        created = await seed_builtin_prompts(db)
        if created:
            logger.info("已写入内置 Prompt 模板: %s", ", ".join(created))
        else:
            logger.info("内置 Prompt 模板已存在，跳过")
        await sync_auth_seed(db)
        logger.info("权限目录、内置角色与引导管理员已同步")

    if with_demo:
        from sqlalchemy import select

        from agent_eval.db.seed import seed_demo_workspaces
        from agent_eval.db.seed_demo import seed_demo_data
        from agent_eval.models.workspace import Project

        async with open_bypass_session() as db:
            # 演示业务域 / 团队只在 --demo 下创建；出厂初始化保持干净空库。
            await seed_demo_workspaces(db)
            dev_project_id = await db.scalar(
                select(Project.id).where(Project.code == "ask-bill-dev")
            )
        if dev_project_id is None:
            raise RuntimeError("演示数据初始化失败：默认项目 ask-bill-dev 不存在")
        from agent_eval.core.context import project_context

        with project_context(dev_project_id, "DEV", bypass_rls=True):
            async with SessionLocal() as db:
                # 演示数据：L2 资产保持公共池；L3 严格对象按 seed_mode 回填项目。
                db.info["hybrid_scoped"] = False
                db.info["seed_mode"] = True
                await seed_demo_data(db, reset=reset)
        logger.info("演示数据已就绪%s", "（已先清空全部用例）" if reset else "")


async def _main() -> None:
    parser = argparse.ArgumentParser(description="初始化批量测试平台数据库")
    parser.add_argument("--demo", action="store_true", help="同时写入演示环境/模型/用例")
    parser.add_argument(
        "--reset",
        action="store_true",
        help="先清空全部用例、执行记录与候选池，再重建演示数据（需配合 --demo；生产环境禁止）",
    )
    parser.add_argument(
        "--force-reset",
        action="store_true",
        help="非交互终端（CI/脚本）执行 --reset 时显式跳过人工确认；生产环境同样无效",
    )
    args = parser.parse_args()
    try:
        await init_database(
            with_demo=args.demo, reset=args.reset, force_reset=args.force_reset
        )
    except InitGuardError as exc:
        logger.error("%s", exc)
        sys.exit(1)
    # 校验连接
    async with SessionLocal() as db:
        value = (await db.execute(text("SELECT 1"))).scalar_one()
        logger.info("连通性校验通过: SELECT 1 -> %s", value)
    await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
