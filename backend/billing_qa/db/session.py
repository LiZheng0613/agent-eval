"""异步数据库引擎、会话管理与事务级 RLS 上下文注入。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event, false, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, with_loader_criteria

from billing_qa.core.config import settings
from billing_qa.core.context import (
    current_project_id_var,
    project_context,
    rls_bypass_var,
)
from billing_qa.core.exceptions import TenantIsolationError
from billing_qa.db.base import Base, HybridProjectScopedMixin, StrictProjectScopedMixin

engine = create_async_engine(
    settings.async_database_url,
    echo=False,
    pool_pre_ping=True,
    pool_size=settings.postgres_pool_size,
    max_overflow=settings.postgres_pool_size * 2,
    pool_recycle=settings.postgres_pool_recycle,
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


def _bypass() -> bool:
    return bool(rls_bypass_var.get())


def _apply_rls(connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    pid = current_project_id()
    connection.execute(
        text("SELECT set_config('app.bypass_rls', :bypass, true)"),
        {"bypass": "on" if _bypass() else "off"},
    )
    connection.execute(
        text("SELECT set_config('app.current_project_id', :pid, true)"),
        {"pid": "" if pid is None else str(pid)},
    )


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
    criterion = (lambda cls: cls.project_id == pid) if pid is not None else (lambda cls: false())
    for cls in _strict_classes():
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(cls, criterion, include_aliases=True)
        )
    hybrid_criterion = (
        (lambda cls: (cls.project_id.is_(None)) | (cls.project_id == pid))
        if pid is not None
        else (lambda cls: cls.project_id.is_(None))
    )
    for cls in _hybrid_classes():
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(cls, hybrid_criterion, include_aliases=True)
        )


@event.listens_for(Session, "before_flush")
def _apply_tenant_before_flush(session, flush_context, instances) -> None:
    pid = current_project_id()
    bypass = _bypass()
    hybrid_scoped = bool(session.info.get("hybrid_scoped", True))
    seed_mode = bool(session.info.get("seed_mode", False))
    for obj in [*session.new, *session.dirty]:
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
            if (
                obj_pid is None
                and pid is not None
                and not bypass
                and not seed_mode
                and hybrid_scoped
            ):
                obj.project_id = pid
            elif not bypass and not seed_mode and obj_pid is not None and (
                pid is None or obj_pid != pid
            ):
                raise TenantIsolationError(
                    f"{type(obj).__name__} 的 project_id={obj_pid} 与当前项目 {pid} 不一致"
                )


async def apply_rls_context(
    session: AsyncSession,
    project_id: int | None = None,
    bypass_rls: bool = False,
) -> None:
    """在已存在的请求会话中立即刷新 PG 事务级变量。"""
    if session.bind is not None and session.bind.dialect.name != "postgresql":
        return
    current_project_id_var.set(project_id)
    rls_bypass_var.set(bypass_rls)
    await session.execute(
        text(
            "SELECT set_config('app.bypass_rls', :bypass, true), "
            "set_config('app.current_project_id', :pid, true)"
        ),
        {"bypass": "on" if bypass_rls else "off", "pid": "" if project_id is None else str(project_id)},
    )


@asynccontextmanager
async def open_scoped_session(
    project_id: int, stage: str | None = None
) -> AsyncIterator[AsyncSession]:
    """绑定项目上下文的短会话（Worker / Cron / 领域服务使用）。"""
    with project_context(project_id, stage=stage, bypass_rls=False):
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
