"""用真实引擎在指定项目 / 环境上跑一遍 ACTIVE 用例，补齐「按执行环境对比」数据。

用法（在 backend 目录下，需先启动 Mock 8001 / 8002 / 8003）：
    python scripts/seed_environment_runs.py --project-code ask-bill-qa --env-code BILL-QA-SSE
    python scripts/seed_environment_runs.py --project-code ask-plan-qa --env-code PLAN-QA-SSE
    python scripts/seed_environment_runs.py --project-code ask-cause-qa --env-code CAUSE-QA-MOCK

脚本显式切换到目标项目 ``project_context``，兼容低权限 PG RLS；执行记录、
轮次轨迹、裁判明细全部由 ``CaseExecutor`` 生产代码写入，不构造任何判分字段。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

# Mock 均在本机回环地址，SSRF 白名单必须在导入 settings 之前注入。
os.environ.setdefault("SSRF_ALLOWLIST_CIDRS", "127.0.0.0/8,::1/128")
os.environ.setdefault("SSRF_ALLOWLIST_HOSTS", "localhost")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from sqlalchemy import or_, select  # noqa: E402

from agent_eval.core.context import project_context  # noqa: E402
from agent_eval.db.session import SessionLocal, open_bypass_session  # noqa: E402
from agent_eval.models.enums import ExecutionSource  # noqa: E402
from agent_eval.models.environment import Environment  # noqa: E402
from agent_eval.models.test_case import TestCase, TestCaseRevision  # noqa: E402
from agent_eval.models.workspace import Project  # noqa: E402
from agent_eval.services.engine.executor import CaseExecutor  # noqa: E402

# 慢响应用例只在「在途终止」演示中执行，避免 30s 单次调用拖长环境回归。
SLOW_CASE_CODE = "DEMO-SINGLE-SLOW-ABORT"


async def _project_meta(code: str) -> dict[str, int | str]:
    async with open_bypass_session() as db:
        project = (
            await db.execute(select(Project).where(Project.code == code))
        ).scalar_one_or_none()
        if project is None:
            raise SystemExit(f"未找到项目 {code}，请先执行 init_db --demo")
        return {
            "id": int(project.id),
            "stage": project.stage,
            "domain_id": int(project.domain_id),
        }


async def _load_cases(db) -> list[tuple[int, int, dict, str]]:
    inactive_envs = select(Environment.id).where(Environment.is_active.is_(False))
    cases = (
        (
            await db.execute(
                select(TestCase)
                .where(
                    TestCase.status == "ACTIVE",
                    TestCase.code != SLOW_CASE_CODE,
                    or_(
                        TestCase.environment_id.is_(None),
                        TestCase.environment_id.notin_(inactive_envs),
                    ),
                )
                .order_by(TestCase.id)
            )
        )
        .scalars()
        .all()
    )
    rows: list[tuple[int, int, dict, str]] = []
    for case in cases:
        revision = (
            await db.execute(
                select(TestCaseRevision).where(
                    TestCaseRevision.case_id == case.id,
                    TestCaseRevision.version == case.current_version,
                )
            )
        ).scalar_one_or_none()
        if revision is not None:
            rows.append((int(case.id), int(case.current_version), revision.snapshot, case.code))
    return rows


async def main() -> None:
    parser = argparse.ArgumentParser(description="在指定项目 / 环境上生成真实执行记录")
    parser.add_argument("--project-code", required=True, help="项目编码，如 ask-bill-qa")
    parser.add_argument("--env-code", required=True, help="执行环境编码，如 BILL-QA-SSE")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条用例，0 表示全部")
    args = parser.parse_args()

    meta = await _project_meta(args.project_code)
    with project_context(
        int(meta["id"]), str(meta["stage"]), bypass_rls=False, domain_id=int(meta["domain_id"])
    ):
        async with SessionLocal() as db:
            env = (
                await db.execute(select(Environment).where(Environment.code == args.env_code))
            ).scalar_one_or_none()
            if env is None:
                raise SystemExit(
                    f"未找到环境 {args.env_code}（项目 {args.project_code}），请先执行 init_db --demo"
                )
            rows = await _load_cases(db)

        if args.limit > 0:
            rows = rows[: args.limit]
        print(f"project={args.project_code} env={args.env_code} cases={len(rows)}", flush=True)

        ok = 0
        for index, (case_id, version, snapshot, code) in enumerate(rows, 1):
            try:
                execution_id = await CaseExecutor().execute(
                    case_id=case_id,
                    case_version=version,
                    snapshot=snapshot,
                    source=ExecutionSource.DEBUG,
                    environment_id=int(env.id),
                    attempt_no=1,
                )
                ok += 1
                print(f"[{index}/{len(rows)}] {code} -> #{execution_id}", flush=True)
            except Exception as exc:
                print(
                    f"[{index}/{len(rows)}] {code} 调用异常 {type(exc).__name__}: {exc}",
                    flush=True,
                )
        print(f"done {ok}/{len(rows)}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
