"""异步数据库引擎、会话管理与事务级 RLS 上下文注入。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from sqlalchemy import and_, event, false, or_, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, with_loader_criteria

from agent_eval.core.config import settings
from agent_eval.core.context import (
    can_write_domain_var,
    current_domain_id_var,
    current_project_id_var,
    current_user_id_var,
    project_context,
    rls_bypass_var,
)
from agent_eval.core.exceptions import TenantIsolationError
from agent_eval.db.base import Base, HybridProjectScopedMixin, StrictProjectScopedMixin


def resolve_connect_args() -> dict[str, int]:
    """asyncpg 连接参数（ARCH-005 §6.2.2）。

    ``statement_cache_size=0`` 用于兼容 PgBouncer 事务池；默认 100。
    """
    return {
        "statement_cache_size": max(
            0, int(settings.postgres_statement_cache_size)
        )
    }


engine = create_async_engine(
    settings.async_database_url,
    echo=False,
    pool_pre_ping=True,
    pool_size=settings.postgres_pool_size,
    # R2 FINAL-06：溢出连接可配置（默认 min(pool_size, 10)），单进程峰值 = pool + overflow
    max_overflow=settings.resolved_postgres_max_overflow,
    pool_recycle=settings.postgres_pool_recycle,
    # ARCH-005 §6.2.2：PgBouncer 事务池友好参数（默认 100，事务池设 0）。
    connect_args=resolve_connect_args(),
    future=True,
)

SessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)

# 仅测试/本地开发使用：非 postgres_rls 用例在无显式上下文时注入默认项目。
_test_default_project_id: int | None = None
if os.getenv("TEST_DEFAULT_PROJECT_ID", "").strip().isdigit():
    _test_default_project_id = int(os.environ["TEST_DEFAULT_PROJECT_ID"])


def set_test_default_project_id(project_id: int | None) -> None:
    global _test_default_project_id
    _test_default_project_id = project_id


def current_project_id() -> int | None:
    pid = current_project_id_var.get()
    return pid if pid is not None else _test_default_project_id


def current_domain_id() -> int | None:
    return current_domain_id_var.get()


def _bypass() -> bool:
    return bool(rls_bypass_var.get())


def _can_write_domain() -> bool:
    return bool(can_write_domain_var.get())


def _lock_timeout_setting() -> str | None:
    """AUDIT-006：运行时事务级 ``lock_timeout``；``0`` 表示沿用服务端默认（无限等待）。"""
    try:
        timeout_ms = int(settings.postgres_lock_timeout_ms)
    except (TypeError, ValueError):
        return None
    return f"{max(0, timeout_ms)}ms" if timeout_ms > 0 else None


def _is_runtime_engine(connection) -> bool:
    """仅对运行时异步引擎生效；``MIGRATION_DATABASE_URL`` 的 DDL 连接不受影响。"""
    return getattr(connection, "engine", None) is engine.sync_engine


def _apply_rls(connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    pid = current_project_id()
    did = current_domain_id()
    uid = current_user_id_var.get()
    # ARCH-008 §4.4：5 条事务级 GUC 合并为单条 SQL，每次事务少 4 次网络往返。
    # AUDIT-006：运行时引擎顺带注入事务级 lock_timeout（同一条 SQL，零额外往返）。
    lock_timeout = _lock_timeout_setting() if _is_runtime_engine(connection) else None
    statements = [
        "set_config('app.bypass_rls', :bypass, true)",
        "set_config('app.current_project_id', :pid, true)",
        "set_config('app.current_domain_id', :did, true)",
        "set_config('app.current_user_id', :uid, true)",
        "set_config('app.can_write_domain', :cwd, true)",
    ]
    params: dict[str, str] = {
        "bypass": "on" if _bypass() else "off",
        "pid": "" if pid is None else str(pid),
        "did": "" if did is None else str(did),
        "uid": "" if uid is None else str(uid),
        "cwd": "on" if _can_write_domain() else "off",
    }
    if lock_timeout is not None:
        statements.append("set_config('lock_timeout', :lock_timeout, true)")
        params["lock_timeout"] = lock_timeout
    connection.execute(text("SELECT " + ", ".join(statements)), params)


@event.listens_for(Session, "after_begin")
def _apply_rls_on_begin(session, transaction, connection) -> None:
    """同一 AsyncSession 内每次 commit() 后的新事务都重新注入事务级变量。"""
    _apply_rls(connection)


def _strict_classes() -> list[type]:
    return [
        mapper.class_
        for mapper in Base.registry.mappers
        if issubclass(mapper.class_, StrictProjectScopedMixin)
    ]


def _hybrid_classes() -> list[type]:
    return [
        mapper.class_
        for mapper in Base.registry.mappers
        if issubclass(mapper.class_, HybridProjectScopedMixin)
    ]


@event.listens_for(Session, "do_orm_execute")
def _apply_orm_tenant_guard(execute_state) -> None:
    """SQLAlchemy 层双保险：非 bypass 的 SELECT 自动追加 project_id 条件。

    PostgreSQL 下 PG RLS 已是主防线；该钩子同时约束测试/其他方言引擎。
    """
    if _bypass() or not execute_state.is_select or execute_state.is_column_load:
        return
    pid = current_project_id()
    did = current_domain_id()
    criterion = (lambda cls: cls.project_id == pid) if pid is not None else (lambda cls: false())
    for cls in _strict_classes():
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(cls, criterion, include_aliases=True)
        )

    def hybrid_criterion(cls):
        conditions = [and_(cls.project_id.is_(None), cls.domain_id.is_(None))]
        if pid is not None:
            conditions.append(cls.project_id == pid)
        if did is not None:
            conditions.append(
                and_(cls.project_id.is_(None), cls.domain_id == did)
            )
        return or_(*conditions)

    for cls in _hybrid_classes():
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(cls, hybrid_criterion, include_aliases=True)
        )


@event.listens_for(Session, "before_flush")
def _apply_tenant_before_flush(session, flush_context, instances) -> None:
    pid = current_project_id()
    did = current_domain_id()
    bypass = _bypass()
    hybrid_scoped = bool(session.info.get("hybrid_scoped", True))
    seed_mode = bool(session.info.get("seed_mode", False))
    new_objects = set(session.new)
    for obj in [*session.new, *session.dirty, *session.deleted]:
        if isinstance(obj, StrictProjectScopedMixin):
            obj_pid = getattr(obj, "project_id", None)
            if obj_pid is None and pid is not None and (not bypass or seed_mode):
                obj.project_id = pid
            elif not bypass and (pid is None or obj_pid != pid):
                raise TenantIsolationError(
                    f"{type(obj).__name__} 的 project_id={obj_pid} 与当前项目 {pid} 不一致"
                )
        elif isinstance(obj, HybridProjectScopedMixin):
            obj_pid = getattr(obj, "project_id", None)
            obj_did = getattr(obj, "domain_id", None)
            is_new = obj in new_objects
            if bypass or seed_mode:
                continue
            if obj_did is not None and not _can_write_domain():
                raise TenantIsolationError(
                    f"{type(obj).__name__} 为业务域共享资产，当前上下文无业务域写权限"
                )
            if is_new and obj_pid is None and obj_did is None:
                # 未显式声明作用域的新资产默认落在当前阶段空间（保持既有行为）。
                if pid is not None and hybrid_scoped:
                    obj.project_id = pid
                continue
            if obj_pid is not None and obj_did is not None:
                raise TenantIsolationError(
                    f"{type(obj).__name__} 不能同时属于阶段空间与业务域"
                )
            if obj_pid is not None and (pid is None or obj_pid != pid):
                raise TenantIsolationError(
                    f"{type(obj).__name__} 的 project_id={obj_pid} 与当前项目 {pid} 不一致"
                )
            if obj_did is not None and (did is None or obj_did != did):
                raise TenantIsolationError(
                    f"{type(obj).__name__} 的 domain_id={obj_did} 与当前业务域 {did} 不一致"
                )
            if obj_pid is None and obj_did is None:
                raise TenantIsolationError(
                    f"{type(obj).__name__} 为平台共享资产，仅允许平台管理员写入"
                )


async def apply_rls_context(
    session: AsyncSession,
    project_id: int | None = None,
    bypass_rls: bool = False,
    domain_id: int | None = None,
    can_write_domain: bool | None = None,
) -> None:
    """在已存在的请求会话中立即刷新 PG 事务级变量。"""
    if session.bind is not None and session.bind.dialect.name != "postgresql":
        return
    resolved_cwd = _can_write_domain() if can_write_domain is None else bool(can_write_domain)
    current_project_id_var.set(project_id)
    current_domain_id_var.set(domain_id)
    rls_bypass_var.set(bypass_rls)
    can_write_domain_var.set(resolved_cwd)
    await session.execute(
        text(
            "SELECT set_config('app.bypass_rls', :bypass, true), "
            "set_config('app.current_project_id', :pid, true), "
            "set_config('app.current_domain_id', :did, true), "
            "set_config('app.can_write_domain', :cwd, true)"
        ),
        {
            "bypass": "on" if bypass_rls else "off",
            "pid": "" if project_id is None else str(project_id),
            "did": "" if domain_id is None else str(domain_id),
            "cwd": "on" if resolved_cwd else "off",
        },
    )


@asynccontextmanager
async def temporary_bypass_rls(session: AsyncSession) -> AsyncIterator[None]:
    """受控短作用域 bypass：进入即临时开启，退出立即复位当前上下文。"""
    prev_bypass = bool(rls_bypass_var.get())
    prev_pid = current_project_id_var.get()
    prev_did = current_domain_id_var.get()
    prev_cwd = bool(can_write_domain_var.get())
    await apply_rls_context(
        session,
        project_id=prev_pid,
        bypass_rls=True,
        domain_id=prev_did,
        can_write_domain=prev_cwd,
    )
    try:
        yield
    finally:
        # 先无条件复位 ContextVar：即便块内 SQL 异常导致事务进入 aborted，
        # 也不要把临时 bypass 状态泄漏给后续协程。
        current_project_id_var.set(prev_pid)
        current_domain_id_var.set(prev_did)
        rls_bypass_var.set(prev_bypass)
        can_write_domain_var.set(prev_cwd)
        with suppress(Exception):
            # 事务已中止（如唯一键冲突）时 set_config 必然失败；事务级 GUC
            # 会随 get_db()/会话退出的 rollback 一并清除，无需覆盖原始异常。
            await apply_rls_context(
                session,
                project_id=prev_pid,
                bypass_rls=prev_bypass,
                domain_id=prev_did,
                can_write_domain=prev_cwd,
            )


@asynccontextmanager
async def open_scoped_session(
    project_id: int,
    stage: str | None = None,
    domain_id: int | None = None,
    domain_code: str | None = None,
    can_write_domain: bool = False,
) -> AsyncIterator[AsyncSession]:
    """绑定项目上下文的短会话（Worker / Cron / 领域服务使用）。"""
    with project_context(
        project_id,
        stage=stage,
        bypass_rls=False,
        domain_id=domain_id,
        domain_code=domain_code,
        can_write_domain=can_write_domain,
    ):
        async with SessionLocal() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise


@asynccontextmanager
async def open_bypass_session() -> AsyncIterator[AsyncSession]:
    """受控 bypass 会话：仅限启动自检、跨项目运维与受控领域服务。"""
    with project_context(None, None, bypass_rls=True):
        async with SessionLocal() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：每请求一个会话，异常自动回滚。"""
    async with SessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def dispose_engine() -> None:
    await engine.dispose()
