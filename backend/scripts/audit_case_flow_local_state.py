"""存量跨阶段流转用例本地状态审计脚本（默认只读，需显式 --fix 才修复）。

用法（在 backend 目录下）：
    python -m scripts.audit_case_flow_local_state          # 只读扫描
    python -m scripts.audit_case_flow_local_state --fix    # 将异常跨阶段状态重置为 PENDING + 清空 dataset_version
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import or_, select

from agent_eval.db.session import open_bypass_session
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project


async def scan_anomalies(*, fix: bool = False) -> list[dict]:
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(TestCase, Project.code.label("project_code"))
                .join(Project, Project.id == TestCase.project_id)
                .where(
                    TestCase.deleted_at.is_(None),
                    TestCase.origin_type.in_(
                        ["PULLED_FROM_QA", "PROMOTED_FROM_DEV", "MINED_FROM_TRACE"]
                    ),
                    or_(
                        (TestCase.review_status == "APPROVED")
                        & TestCase.reviewed_by.is_(None),
                        (TestCase.review_status != "APPROVED")
                        & TestCase.dataset_version.is_not(None),
                    ),
                )
                .order_by(TestCase.id)
            )
        ).all()

        findings: list[dict] = []
        for case, project_code in rows:
            findings.append(
                {
                    "id": int(case.id),
                    "project_code": project_code,
                    "code": case.code,
                    "origin_type": case.origin_type,
                    "review_status": case.review_status,
                    "reviewed_by": case.reviewed_by,
                    "dataset_version": case.dataset_version,
                }
            )
            if fix:
                case.review_status = (
                    "PENDING"
                    if str(case.risk_level or "LOW").upper() == "HIGH"
                    or case.review_status == "APPROVED"
                    else "NOT_REQUIRED"
                )
                case.reviewed_by = None
                case.dataset_version = None
        if fix and findings:
            await db.commit()
        return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="审计跨阶段用例遗留本地评审/冻结状态")
    parser.add_argument(
        "--fix",
        action="store_true",
        help="确认将异常行重置为 PENDING（高风险/原已审）或 NOT_REQUIRED 并清空 dataset_version",
    )
    args = parser.parse_args()
    findings = asyncio.run(scan_anomalies(fix=args.fix))
    mode = "FIX" if args.fix else "READ-ONLY"
    print(f"[{mode}] 发现异常跨阶段用例状态 {len(findings)} 条")
    for item in findings:
        print(
            f"  - id={item['id']} project={item['project_code']} code={item['code']} "
            f"origin={item['origin_type']} review={item['review_status']} "
            f"reviewed_by={item['reviewed_by']} dataset_version={item['dataset_version']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
