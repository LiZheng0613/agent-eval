"""自审缺陷回归：PATCH 留存窗口按项目当前值合并。"""

from __future__ import annotations

import pytest
from sqlalchemy import select, text, update
from starlette.requests import Request

from agent_eval.api.v1.workspaces import ProjectUpdate, update_project
from agent_eval.core.context import CurrentUser
from agent_eval.core.exceptions import ValidationError
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.workspace import Project


async def _db_ready() -> bool:
    try:
        async with open_bypass_session() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


def _admin() -> CurrentUser:
    return CurrentUser(
        id=1,
        username="admin",
        display_name="admin",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(),
        is_admin=True,
    )


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "PUT",
            "path": "/api/v1/workspaces/projects/1",
            "headers": [],
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
            "client": ("127.0.0.1", 12345),
            "root_path": "",
            "query_string": b"",
        }
    )


async def test_update_project_partial_retention_patch_merges_current_values() -> None:
    """P2 修复：只 PATCH trace 时按项目当前值合并，不得用 ``or 0`` 误判成 422。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    async with open_bypass_session() as db:
        project = (
            await db.execute(select(Project).order_by(Project.id).limit(1))
        ).scalar_one_or_none()
        if project is None:
            pytest.skip("缺少项目种子数据")
        project_id = int(project.id)
        original_name = project.name
        original_trace = int(project.trace_retention_days)
        original_execution = int(project.execution_retention_days)
        original_task = int(project.task_retention_days)
    new_trace = min(original_execution, 20)
    invalid_trace = original_execution + 1

    try:
        async with SessionLocal() as db:
            out = await update_project(
                project_id,
                ProjectUpdate(trace_retention_days=new_trace),
                _request(),
                db,
                _admin(),
            )
            assert out["trace_retention_days"] == new_trace
            # 未提交的字段保持项目当前值（不是被 0 覆盖）
            assert out["execution_retention_days"] == original_execution
            assert out["task_retention_days"] == original_task

        if invalid_trace <= 3650:
            async with SessionLocal() as db:
                with pytest.raises(ValidationError):
                    await update_project(
                        project_id,
                        ProjectUpdate(trace_retention_days=invalid_trace),
                        _request(),
                        db,
                        _admin(),
                    )

        async with SessionLocal() as db:
            out = await update_project(
                project_id,
                ProjectUpdate(name=original_name),
                _request(),
                db,
                _admin(),
            )
            assert out["name"] == original_name
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                update(Project)
                .where(Project.id == project_id)
                .values(
                    name=original_name,
                    trace_retention_days=original_trace,
                    execution_retention_days=original_execution,
                    task_retention_days=original_task,
                )
            )
            await db.commit()