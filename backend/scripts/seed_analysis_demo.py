"""写入一组“失败用例分析进度”演示数据。

用法（在 backend 目录下）：
    python scripts/seed_analysis_demo.py

脚本幂等：先删除 ``DEMO-ANALYSIS-*`` 用例与 ``DEMO-ANALYSIS-TASK`` 任务，
再创建：
- 20 个责任人，责任人数与失败用例数各不相同；
- 1 个已完成批量任务；
- FAIL / ERROR / MAX_TURNS_EXCEEDED / PASS / ABORTED 多种执行结果；
- CASE / SYSTEM / ENVIRONMENT / DATA / PROMPT / UNKNOWN / 未分类 多种人工归属；
- 不同分析完成度，用于验证环形颜色分档和横向滚动。

数据只写入 ``ask-bill-dev`` 项目，不修改其他演示数据。
"""

from __future__ import annotations

import os
import random
import sys
import uuid
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import delete, select

from agent_eval.db.session import open_bypass_session
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.workspace import Project

PROJECT_CODE = "ask-bill-dev"
TASK_CODE = "DEMO-ANALYSIS-TASK"
CASE_PREFIX = "DEMO-ANALYSIS-"
ENV_CODE = "QA-MOCK"

FAILURE_STATUSES = {"FAIL", "ERROR", "MAX_TURNS_EXCEEDED", "REPETITION_ABORT"}
ISSUE_ROOT_CAUSES = {
    "CASE": "演示：预期口径与用例配置不一致",
    "SYSTEM": "演示：取数服务超时",
    "ENVIRONMENT": "演示：环境鉴权或网络拦截",
    "DATA": "演示：底层数据缺失",
    "PROMPT": "演示：模拟器追问不到位",
    "UNKNOWN": "演示：根因待定位",
}

# owner -> [(执行状态, 人工问题归属)]
# 归属为 None 表示未分析；"NOTE" 表示只写了说明、未选择归属，统计为“未分类”。
OWNER_PLANS: list[tuple[str, list[tuple[str, str | None]]]] = [
    (
        "telecom-qa",
        [("FAIL", "SYSTEM"), ("FAIL", "CASE"), ("FAIL", None), ("FAIL", None), ("FAIL", None), ("PASS", None)],
    ),
    ("未分配", [("FAIL", "SYSTEM"), ("FAIL", None), ("FAIL", None), ("FAIL", None)]),
    ("账单组-张伟", [("FAIL", "CASE"), ("FAIL", "ENVIRONMENT"), ("FAIL", "DATA"), ("FAIL", None)]),
    ("计费组-李娜", [("FAIL", "DATA"), ("FAIL", "PROMPT"), ("FAIL", None), ("FAIL", None)]),
    ("渠道组-王强", [("FAIL", "SYSTEM"), ("FAIL", "UNKNOWN"), ("FAIL", None)]),
    ("数据组-赵敏", [("FAIL", "CASE"), ("FAIL", "CASE"), ("FAIL", "SYSTEM")]),
    ("风控组-陈晨", [("FAIL", "ENVIRONMENT"), ("FAIL", None), ("FAIL", None)]),
    ("工单组-刘洋", [("FAIL", "NOTE"), ("FAIL", None), ("FAIL", None)]),
    ("营销组-周杰", [("FAIL", None), ("FAIL", None)]),
    ("结算组-孙悦", [("FAIL", "DATA"), ("FAIL", None)]),
    ("客服组-吴磊", [("FAIL", None), ("FAIL", None), ("ABORTED", None)]),
    ("账务组-郑爽", [("FAIL", "PROMPT"), ("FAIL", None)]),
    ("支付组-冯涛", [("FAIL", "SYSTEM"), ("FAIL", "CASE")]),
    ("会员组-褚琳", [("FAIL", None), ("FAIL", None)]),
    ("订单组-卫东", [("FAIL", "NOTE"), ("FAIL", None)]),
    ("退款组-蒋雯", [("FAIL", "UNKNOWN")]),
    ("对账组-沈鹏", [("FAIL", None)]),
    ("报表组-韩雪", [("FAIL", None)]),
    ("网关组-杨帆", [("FAIL", "ENVIRONMENT")]),
    ("运维组-朱琳", [("MAX_TURNS_EXCEEDED", None)]),
]


def _case_payload(code: str, name: str, owner: str, env_id: int | None) -> dict[str, Any]:
    return {
        "code": code,
        "name": name,
        "description": "用于演示失败用例分析进度与责任人分组的数据。",
        "case_type": "SINGLE",
        "status": "ACTIVE",
        "priority": "P1",
        "tags": ["演示", "失败分析"],
        "environment_id": env_id,
        "owner": owner,
        "query": f"请核对演示订单 {code} 的金额与明细",
        "expected_answer": "演示预期：金额与明细一致",
        "grading_mode": "LEGACY",
        "input_type": "CLEAR",
        "risk_level": "LOW",
        "review_status": "NOT_REQUIRED",
        "dataset_version": "demo-analysis-v1",
    }


async def _cleanup(db: Any, project_id: int) -> None:
    task_ids = select(BatchTask.id).where(
        BatchTask.project_id == project_id,
        BatchTask.code == TASK_CODE,
    )
    await db.execute(delete(CaseRetryRequest).where(CaseRetryRequest.task_id.in_(task_ids)))
    await db.execute(delete(ExecutionRecord).where(ExecutionRecord.task_id.in_(task_ids)))
    await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))

    demo_case_ids = select(TestCase.id).where(
        TestCase.project_id == project_id,
        TestCase.code.like(f"{CASE_PREFIX}%"),
    )
    await db.execute(delete(ExecutionRecord).where(ExecutionRecord.case_id.in_(demo_case_ids)))
    await db.execute(delete(TestCaseRevision).where(TestCaseRevision.case_id.in_(demo_case_ids)))
    await db.execute(delete(TestCase).where(TestCase.id.in_(demo_case_ids)))
    await db.flush()


async def seed() -> None:
    rng = random.Random(20261207)
    now = datetime.now()
    task_start = now - timedelta(days=1, hours=2)

    async with open_bypass_session() as db:
        project = (
            await db.execute(select(Project).where(Project.code == PROJECT_CODE))
        ).scalar_one_or_none()
        if project is None:
            raise SystemExit(f"项目不存在：{PROJECT_CODE}，请先初始化演示数据")
        project_id = int(project.id)

        env = (
            await db.execute(select(Environment).where(Environment.code == ENV_CODE))
        ).scalar_one_or_none()
        env_id = int(env.id) if env is not None else None

        await _cleanup(db, project_id)

        cases: list[TestCase] = []
        specs: list[tuple[TestCase, str, str | None]] = []
        index = 0
        for owner, owner_specs in OWNER_PLANS:
            for status, issue_type in owner_specs:
                index += 1
                code = f"{CASE_PREFIX}{index:02d}"
                payload = _case_payload(code, f"演示失败分析 {index:02d} · {owner}", owner, env_id)
                case = TestCase(
                    project_id=project_id,
                    current_version=1,
                    created_by="demo-seed",
                    updated_by="demo-seed",
                    **payload,
                )
                db.add(case)
                cases.append(case)
                specs.append((case, status, issue_type))

        await db.flush()

        for case, _, _ in specs:
            snapshot = {
                "code": case.code,
                "name": case.name,
                "description": case.description,
                "case_type": case.case_type,
                "status": case.status,
                "priority": case.priority,
                "tags": case.tags,
                "environment_id": case.environment_id,
                "owner": case.owner,
                "query": case.query,
                "expected_answer": case.expected_answer,
                "grading_mode": case.grading_mode,
                "input_type": case.input_type,
                "risk_level": case.risk_level,
                "review_status": case.review_status,
                "dataset_version": case.dataset_version,
            }
            db.add(
                TestCaseRevision(
                    project_id=project_id,
                    case_id=case.id,
                    version=1,
                    change_type="CREATE",
                    operator="demo-seed",
                    summary="演示数据初始化",
                    snapshot=snapshot,
                )
            )

        statuses: list[str] = []
        for offset, (_, spec_status, _) in enumerate(specs):
            if spec_status == "PASS":
                status = "PASS"
            elif spec_status == "ABORTED":
                status = "ABORTED"
            else:
                # 每 9 条失败制造一个 ERROR，让状态分布更真实。
                status = "ERROR" if offset > 0 and offset % 9 == 0 else spec_status
                if status not in FAILURE_STATUSES:
                    status = "FAIL"
            statuses.append(status)

        failed_specs = [
            spec for spec, status in zip(specs, statuses, strict=True)
            if status in FAILURE_STATUSES
        ]
        pass_count = statuses.count("PASS")
        aborted_count = statuses.count("ABORTED")
        fail_count = statuses.count("FAIL")
        error_count = statuses.count("ERROR")
        max_turns_count = statuses.count("MAX_TURNS_EXCEEDED")
        task_finished = task_start + timedelta(minutes=len(specs) * 2 + 5)

        task = BatchTask(
            project_id=project_id,
            code=TASK_CODE,
            name="演示 · 失败用例分析进度（20 责任人）",
            description="演示失败用例分析进度、问题归属与责任人横向滚动。",
            status="COMPLETED",
            task_role="RUN",
            control_state="RUNNING",
            environment_id=env_id,
            case_ids=[int(case.id) for case in cases],
            total_cases=len(specs),
            finished_cases=len(specs),
            pass_count=pass_count,
            fail_count=fail_count,
            error_count=error_count,
            max_turns_count=max_turns_count,
            concurrency=3,
            qps_limit=5.0,
            schedule_type="IMMEDIATE",
            schedule_active=False,
            repeat_rounds=1,
            round_index=0,
            created_by="demo-seed",
            created_at=task_start,
            updated_at=task_finished,
            started_at=task_start,
            finished_at=task_finished,
            last_run_at=task_finished,
            summary={
                "demo": True,
                "note": "失败用例分析进度演示数据",
                "failed_cases": len(failed_specs),
                "aborted_cases": aborted_count,
            },
        )
        db.add(task)
        await db.flush()

        issue_counter: Counter[str] = Counter()
        analyzed_count = 0
        for offset, (case, _spec_status, issue_type) in enumerate(specs):
            status = statuses[offset]
            pass_flag = status == "PASS"

            started_at = task_start + timedelta(minutes=offset * 2)
            latency_ms = round(rng.uniform(700, 5200), 1)
            turns_used = 5 if status == "MAX_TURNS_EXCEEDED" else rng.randint(1, 4)
            score = 88.0 if status == "PASS" else round(rng.uniform(0, 59), 1)

            manual_issue_type: str | None = None
            manual_root_cause: str | None = None
            manual_note: str | None = None
            marked_by: str | None = None
            marked_at: datetime | None = None
            if status in FAILURE_STATUSES and issue_type:
                if issue_type == "NOTE":
                    manual_note = "演示：仅记录分析说明，未选择问题归属"
                    issue_counter["UNCLASSIFIED"] += 1
                else:
                    manual_issue_type = issue_type
                    manual_root_cause = ISSUE_ROOT_CAUSES.get(issue_type)
                    manual_note = "演示：已完成根因分析"
                    issue_counter[issue_type] += 1
                analyzed_count += 1
                marked_by = "demo-qa"
                marked_at = started_at + timedelta(minutes=8)

            db.add(
                ExecutionRecord(
                    project_id=project_id,
                    trace_uid=str(uuid.uuid4()),
                    task_id=int(task.id),
                    case_id=int(case.id),
                    case_version=1,
                    case_snapshot={
                        "code": case.code,
                        "name": case.name,
                        "case_type": case.case_type,
                        "owner": case.owner,
                        "query": case.query,
                    },
                    environment_id=env_id,
                    source="BATCH",
                    status=status,
                    attempt_no=1,
                    error_kind="SYSTEM" if status == "ERROR" else None,
                    pass_flag=pass_flag,
                    total_score=score,
                    turns_used=turns_used,
                    latency_ms=latency_ms,
                    ttft_ms=round(latency_ms * rng.uniform(0.15, 0.4), 1),
                    started_at=started_at,
                    finished_at=started_at + timedelta(milliseconds=latency_ms),
                    manual_issue_type=manual_issue_type,
                    manual_root_cause=manual_root_cause,
                    manual_note=manual_note,
                    marked_by=marked_by,
                    marked_at=marked_at,
                    project_stage="DEV",
                )
            )

        await db.commit()

        print("演示数据创建完成")
        print(f"  项目：{PROJECT_CODE} (id={project_id})")
        print(f"  任务：{TASK_CODE} (id={task.id})")
        print(f"  总数：{len(specs)} 条，失败：{len(failed_specs)} 条，已分析：{analyzed_count} 条")
        print(f"  状态：PASS={pass_count}, FAIL={fail_count}, ERROR={error_count}, MAX_TURNS={max_turns_count}, ABORTED={aborted_count}")
        print(f"  责任人：{len(OWNER_PLANS)} 位")
        print("  问题归属：" + ", ".join(f"{key}={value}" for key, value in sorted(issue_counter.items())))


if __name__ == "__main__":
    import asyncio

    asyncio.run(seed())
