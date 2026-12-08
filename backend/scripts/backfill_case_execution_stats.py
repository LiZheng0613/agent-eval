"""ARCH-010：幂等回填 ``case_execution_stat`` 执行态读模型。

用法（backend 目录）：
    python scripts/backfill_case_execution_stats.py
    python scripts/backfill_case_execution_stats.py --project-id 12
    python scripts/backfill_case_execution_stats.py --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select

from agent_eval.db.session import open_bypass_session
from agent_eval.models.enums import ExecutionSource
from agent_eval.models.execution import ExecutionRecord
from agent_eval.services.case_workbench.exec_stats import (
    refresh_case_execution_stat_scopes,
)


async def _scope_map(project_id: int | None) -> dict[tuple[int, int], set[int | None]]:
    async with open_bypass_session() as db:
        stmt = (
            select(
                ExecutionRecord.project_id,
                ExecutionRecord.case_id,
                ExecutionRecord.environment_id,
            )
            .where(
                ExecutionRecord.pass_flag.is_not(None),
                ExecutionRecord.source != ExecutionSource.SANDBOX.value,
            )
            .distinct()
        )
        if project_id is not None:
            stmt = stmt.where(ExecutionRecord.project_id == int(project_id))
        rows = (await db.execute(stmt)).all()
    scope_map: dict[tuple[int, int], set[int | None]] = {}
    for row_project, case_id, environment_id in rows:
        scope_map.setdefault((int(row_project), int(case_id)), set()).add(
            int(environment_id) if environment_id is not None else None
        )
    return scope_map


async def backfill(*, project_id: int | None = None, dry_run: bool = False) -> int:
    scopes = await _scope_map(project_id)
    if dry_run:
        return len(scopes)
    async with open_bypass_session() as db:
        for (row_project, case_id), environment_ids in sorted(scopes.items()):
            await refresh_case_execution_stat_scopes(
                db,
                project_id=row_project,
                case_id=case_id,
                environment_ids=environment_ids,
            )
    return len(scopes)


def main() -> None:
    parser = argparse.ArgumentParser(description="回填 ARCH-010 用例执行态读模型")
    parser.add_argument("--project-id", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    count = asyncio.run(backfill(project_id=args.project_id, dry_run=args.dry_run))
    mode = "待回填" if args.dry_run else "已回填"
    print(f"{mode} {count} 个用例执行画像")


if __name__ == "__main__":
    sys.exit(main())