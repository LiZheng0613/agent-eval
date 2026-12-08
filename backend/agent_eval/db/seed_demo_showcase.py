"""演示库能力覆盖补强（Showcase）。

基础种子（``seed_demo`` + 历史回放）已经覆盖三层 RBAC、L2 资产、用例矩阵、
流转审批与真实执行。本模块补齐最新版本新增/容易在演示中缺失的能力面：

1. **失败用例分析进度**：20 个责任人、多种执行状态、全部人工归属类型与
   「仅写说明未归属」样例，驱动仪表盘的环形分档与横向滚动；
2. **统一审批中心全类型**：补齐资产发布、平台提升、环境转共享、项目角色升级、
   自助注册审核等历史态样例（不制造会卡住操作的伪造待办）；
3. **批量任务状态矩阵**：补 FAILED 终态与 PENDING 等待启动任务，便于演示
   任务详情、批量删除前置校验与启动动作。

所有写入均幂等：以 ``DEMO-ANALYSIS-*`` / ``DEMO-SHOWCASE*`` 为前缀先清理
再重建，重复执行不会产生重复数据。
"""

from __future__ import annotations

import random
import uuid
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.logging import get_logger
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber
from agent_eval.models.enums import ExecutionSource
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysUser
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.case_workbench.exec_stats import (
    refresh_case_execution_stat_scopes,
)

logger = get_logger(__name__)

ANALYSIS_CASE_PREFIX = "DEMO-ANALYSIS-"
ANALYSIS_TASK_CODE = "DEMO-ANALYSIS-TASK"
SHOWCASE_TASK_PREFIX = "DEMO-SHOWCASE"
APPROVAL_DEDUPE_PREFIX = "DEMO-SHOWCASE:"

FAILURE_STATUSES = {"FAIL", "ERROR", "MAX_TURNS_EXCEEDED", "REPETITION_ABORT"}

ISSUE_ROOT_CAUSES = {
    "CASE": "演示：预期口径与用例配置不一致",
    "SYSTEM": "演示：取数服务超时",
    "ENVIRONMENT": "演示：环境鉴权或网络拦截",
    "DATA": "演示：底层数据缺失",
    "PROMPT": "演示：模拟器追问不到位",
    "UNKNOWN": "演示：根因待定位",
}

# owner -> [(执行状态, 人工问题归属)]；None 表示未分析，NOTE 表示仅写说明。
OWNER_PLANS: list[tuple[str, list[tuple[str, str | None]]]] = [
    (
        "telecom-qa",
        [
            ("FAIL", "SYSTEM"),
            ("FAIL", "CASE"),
            ("FAIL", None),
            ("FAIL", None),
            ("FAIL", None),
            ("PASS", None),
        ],
    ),
    ("未分配", [("FAIL", "SYSTEM"), ("FAIL", None), ("FAIL", None), ("FAIL", None)]),
    (
        "账单组-张伟",
        [("FAIL", "CASE"), ("FAIL", "ENVIRONMENT"), ("FAIL", "DATA"), ("FAIL", None)],
    ),
    (
        "计费组-李娜",
        [("FAIL", "DATA"), ("FAIL", "PROMPT"), ("FAIL", None), ("FAIL", None)],
    ),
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


def _analysis_case_payload(
    code: str, owner: str, environment_id: int | None
) -> dict[str, Any]:
    return {
        "code": code,
        "name": f"演示失败分析 {code.rsplit('-', 1)[-1]} · {owner}",
        "description": "用于演示失败用例分析进度与责任人分组的数据。",
        "case_type": "SINGLE",
        "status": "ACTIVE",
        "priority": "P1",
        "tags": ["演示", "失败分析"],
        "environment_id": environment_id,
        "owner": owner,
        "query": f"请核对演示订单 {code} 的金额与明细",
        "expected_answer": "演示预期：金额与明细一致",
        "grading_mode": "LEGACY",
        "input_type": "CLEAR",
        "risk_level": "LOW",
        "review_status": "NOT_REQUIRED",
        "dataset_version": "demo-analysis-v1",
    }


async def _purge_analysis(db: AsyncSession, project_id: int) -> None:
    task_ids = select(BatchTask.id).where(
        BatchTask.project_id == project_id,
        BatchTask.code == ANALYSIS_TASK_CODE,
    )
    await db.execute(
        delete(CaseRetryRequest).where(CaseRetryRequest.task_id.in_(task_ids))
    )
    await db.execute(
        delete(ExecutionRecord).where(ExecutionRecord.task_id.in_(task_ids))
    )
    await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))

    case_ids = select(TestCase.id).where(
        TestCase.project_id == project_id,
        TestCase.code.like(f"{ANALYSIS_CASE_PREFIX}%"),
    )
    await db.execute(
        delete(ExecutionRecord).where(ExecutionRecord.case_id.in_(case_ids))
    )
    await db.execute(
        delete(TestCaseRevision).where(TestCaseRevision.case_id.in_(case_ids))
    )
    await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
    await db.flush()


async def seed_analysis_progress(db: AsyncSession) -> dict[str, int]:
    """写入失败用例分析进度演示数据（ask-bill-dev，20 个责任人）。"""
    project = (
        await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
    ).scalar_one_or_none()
    if project is None:
        logger.info("演示分析进度跳过：ask-bill-dev 不存在")
        return {"cases": 0, "executions": 0, "owners": 0}
    project_id = int(project.id)
    environment = (
        await db.execute(
            select(Environment).where(
                Environment.project_id == project_id,
                Environment.code == "QA-MOCK",
            )
        )
    ).scalar_one_or_none()
    environment_id = int(environment.id) if environment is not None else None

    await _purge_analysis(db, project_id)

    rng = random.Random(20261208)
    now_ts = datetime.now()
    task_start = now_ts - timedelta(days=1, hours=2)

    cases: list[TestCase] = []
    specs: list[tuple[TestCase, str, str | None]] = []
    index = 0
    for owner, owner_specs in OWNER_PLANS:
        for status, issue_type in owner_specs:
            index += 1
            code = f"{ANALYSIS_CASE_PREFIX}{index:02d}"
            case = TestCase(
                project_id=project_id,
                current_version=1,
                created_by="demo-seed",
                updated_by="demo-seed",
                **_analysis_case_payload(code, owner, environment_id),
            )
            db.add(case)
            cases.append(case)
            specs.append((case, status, issue_type))
    await db.flush()

    for case in cases:
        db.add(
            TestCaseRevision(
                project_id=project_id,
                case_id=case.id,
                version=1,
                change_type="CREATE",
                operator="demo-seed",
                summary="演示数据初始化",
                snapshot={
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
                },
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

    pass_count = statuses.count("PASS")
    aborted_count = statuses.count("ABORTED")
    fail_count = statuses.count("FAIL")
    error_count = statuses.count("ERROR")
    max_turns_count = statuses.count("MAX_TURNS_EXCEEDED")
    task_finished = task_start + timedelta(minutes=len(specs) * 2 + 5)

    task = BatchTask(
        project_id=project_id,
        code=ANALYSIS_TASK_CODE,
        name="演示 · 失败用例分析进度（20 责任人）",
        description="演示失败用例分析进度、问题归属与责任人横向滚动。",
        status="COMPLETED",
        task_role="RUN",
        control_state="RUNNING",
        environment_id=environment_id,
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
        round_index=1,
        created_by="demo-seed",
        created_at=task_start,
        updated_at=task_finished,
        started_at=task_start,
        finished_at=task_finished,
        last_run_at=task_finished,
        summary={
            "demo": True,
            "note": "失败用例分析进度演示数据",
            "failed_cases": len([s for s in statuses if s in FAILURE_STATUSES]),
            "aborted_cases": aborted_count,
        },
    )
    db.add(task)
    await db.flush()

    issue_counter: Counter[str] = Counter()
    for offset, (case, _spec_status, issue_type) in enumerate(specs):
        status = statuses[offset]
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
                environment_id=environment_id,
                source="BATCH",
                status=status,
                attempt_no=1,
                error_kind="SYSTEM" if status == "ERROR" else None,
                pass_flag=status == "PASS",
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
    await db.flush()
    logger.info(
        "演示分析进度已重建：%s 条用例 / %s 责任人 / 归属分布 %s",
        len(specs),
        len(OWNER_PLANS),
        dict(issue_counter),
    )
    return {
        "cases": len(specs),
        "executions": len(specs),
        "owners": len(OWNER_PLANS),
    }


async def _purge_showcase_approvals(db: AsyncSession) -> None:
    await db.execute(
        delete(ApprovalRequest).where(
            ApprovalRequest.dedupe_key.like(f"{APPROVAL_DEDUPE_PREFIX}%")
        )
    )


def _approval_row(
    *,
    kind: str,
    category: str,
    status: str,
    target_scope: str,
    title: str,
    summary: str,
    detail_json: dict[str, Any],
    created_at: datetime,
    requested_by_name: str,
    requested_by_id: int | None,
    resource_type: str,
    resource_id: int | None,
    resource_code: str | None,
    source_domain_id: int | None = None,
    source_project_id: int | None = None,
    target_domain_id: int | None = None,
    target_project_id: int | None = None,
    reviewer_id: int | None = None,
    reviewer_name: str | None = None,
    review_comment: str | None = None,
    expires_at: datetime | None = None,
) -> ApprovalRequest:
    terminal = status in {"APPROVED", "REJECTED", "WITHDRAWN", "EXPIRED", "STALE"}
    return ApprovalRequest(
        kind=kind,
        category=category,
        status=status,
        target_scope=target_scope,
        source_domain_id=source_domain_id,
        source_project_id=source_project_id,
        target_domain_id=target_domain_id,
        target_project_id=target_project_id,
        resource_type=resource_type,
        resource_id=resource_id,
        resource_code=resource_code,
        title=title[:255],
        summary=summary,
        submit_note=summary,
        detail_json=detail_json,
        requested_by_id=requested_by_id,
        requested_by_name=requested_by_name,
        reviewer_id=reviewer_id if terminal else None,
        reviewer_name=reviewer_name if terminal else None,
        review_comment=review_comment if terminal else None,
        reviewed_at=(created_at + timedelta(hours=6)) if terminal else None,
        expires_at=expires_at,
        dedupe_key=f"{APPROVAL_DEDUPE_PREFIX}{kind}:{status}",
        created_at=created_at,
        updated_at=created_at + timedelta(hours=6),
    )


async def seed_approval_coverage(
    db: AsyncSession,
    *,
    domains: dict[str, AgentDomain],
    projects: dict[str, Project],
    users: dict[str, SysUser],
) -> int:
    """补齐统一审批中心的历史态类型样例（避免伪造会卡住操作的待办）。"""
    domain = domains.get("ask-bill")
    dev = projects.get("ask-bill-dev")
    qa = projects.get("ask-bill-qa")
    if domain is None or dev is None or qa is None:
        return 0

    await _purge_showcase_approvals(db)

    caliber = (
        await db.execute(
            select(Caliber)
            .where(Caliber.project_id == int(dev.id))
            .order_by(Caliber.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    environment = (
        await db.execute(
            select(Environment).where(
                Environment.project_id == int(dev.id),
                Environment.code == "BILL-DEV-PERSONAL-1",
            )
        )
    ).scalar_one_or_none()
    requester = users.get("bill_dev_lead") or users.get("admin")
    reviewer = users.get("bill_qa_lead") or users.get("admin")
    if requester is None or reviewer is None:
        return 0

    base = datetime.now() - timedelta(days=4)
    caliber_key = caliber.key if caliber is not None else "BILL-DOMAIN-CALIBER"
    caliber_id = int(caliber.id) if caliber is not None else None
    env_code = environment.code if environment is not None else "BILL-DEV-PERSONAL-1"
    env_id = int(environment.id) if environment is not None else None

    specs: list[dict[str, Any]] = [
        {
            "kind": "ASSET_PUBLISH",
            "category": "ASSET",
            "status": "APPROVED",
            "target_scope": "DOMAIN",
            "title": f"共享口径发布 · {caliber_key}",
            "summary": "问账 DEV 团队口径申请发布到项目共享，供 QA 与兄弟团队复用。",
            "resource_type": "caliber",
            "resource_id": caliber_id,
            "resource_code": caliber_key,
            "target_domain_id": int(domain.id),
            "source_project_id": int(dev.id),
            "detail_json": {
                "resource_type": "caliber",
                "publish_mode": "DOMAIN",
                "source_preview": {
                    "key": caliber_key,
                    "name": "问账演示口径",
                    "scope": "PROJECT",
                },
            },
        },
        {
            "kind": "ASSET_PUBLISH",
            "category": "ASSET",
            "status": "STALE",
            "target_scope": "DOMAIN",
            "title": f"共享口径发布 · {caliber_key}（源已变更）",
            "summary": "提交后源资产被再次修改，审批单自动标记为已过期，需要重新提交。",
            "resource_type": "caliber",
            "resource_id": caliber_id,
            "resource_code": caliber_key,
            "target_domain_id": int(domain.id),
            "source_project_id": int(dev.id),
            "detail_json": {
                "resource_type": "caliber",
                "publish_mode": "DOMAIN",
                "stale_reason": "source_hash_mismatch",
            },
        },
        {
            "kind": "ASSET_PROMOTE_PLATFORM",
            "category": "ASSET",
            "status": "WITHDRAWN",
            "target_scope": "PLATFORM",
            "title": f"平台共享提升 · {caliber_key}",
            "summary": "项目共享口径申请提升为平台共享，申请人主动撤回。",
            "resource_type": "caliber",
            "resource_id": caliber_id,
            "resource_code": caliber_key,
            "target_domain_id": int(domain.id),
            "source_project_id": int(dev.id),
            "detail_json": {
                "resource_type": "caliber",
                "publish_mode": "PLATFORM",
                "withdraw_reason": "口径仍在评审中",
            },
        },
        {
            "kind": "ENV_SHARE_IN_PROJECT",
            "category": "ASSET",
            "status": "APPROVED",
            "target_scope": "PROJECT",
            "title": f"环境转共享 · {env_code}",
            "summary": "个人调试环境申请转为团队共享，已通过项目环境管理员审批。",
            "resource_type": "environment",
            "resource_id": env_id,
            "resource_code": env_code,
            "target_project_id": int(dev.id),
            "detail_json": {
                "env_id": env_id,
                "env_code": env_code,
                "variable_keys": ["TOKEN", "BASE_URL"],
                "secret_variable_keys": ["TOKEN"],
            },
        },
        {
            "kind": "ENV_SHARE_IN_PROJECT",
            "category": "ASSET",
            "status": "EXPIRED",
            "target_scope": "PROJECT",
            "title": f"环境转共享 · {env_code}（已超时）",
            "summary": "环境共享申请长时间未处理，按策略自动过期。",
            "resource_type": "environment",
            "resource_id": env_id,
            "resource_code": env_code,
            "target_project_id": int(dev.id),
            "detail_json": {
                "env_id": env_id,
                "env_code": env_code,
                "expire_reason": "approval_ttl",
            },
        },
        {
            "kind": "UPGRADE_PROJECT_ROLE",
            "category": "ACCESS",
            "status": "REJECTED",
            "target_scope": "PROJECT",
            "title": "团队角色升级 · qa_runner → PROJECT_MAINTAINER",
            "summary": "执行者申请升级为团队维护者，评审认为贡献量不足暂不通过。",
            "resource_type": "project_member",
            "resource_id": users.get("qa_runner").id if users.get("qa_runner") else None,
            "resource_code": "qa_runner",
            "target_project_id": int(qa.id),
            "detail_json": {
                "user_id": users.get("qa_runner").id if users.get("qa_runner") else None,
                "username": "qa_runner",
                "current_role_code": "PROJECT_RUNNER",
                "requested_role_code": "PROJECT_MAINTAINER",
                "reason": "近 30 天完成 120 条用例执行",
            },
        },
        {
            "kind": "USER_REGISTRATION",
            "category": "ACCESS",
            "status": "APPROVED",
            "target_scope": "PLATFORM",
            "title": "自助注册审核 · newcomer_demo",
            "summary": "自助注册账号已通过平台管理员审核并激活。",
            "resource_type": "sys_user",
            "resource_id": users.get("newcomer_demo").id if users.get("newcomer_demo") else None,
            "resource_code": "newcomer_demo",
            "detail_json": {
                "username": "newcomer_demo",
                "email": "newcomer_demo@example.com",
                "source": "SELF_REGISTER",
                "registration_mode": "APPROVAL",
            },
        },
    ]

    for index, spec in enumerate(specs):
        created_at = base + timedelta(hours=index * 3)
        db.add(
            _approval_row(
                kind=spec["kind"],
                category=spec["category"],
                status=spec["status"],
                target_scope=spec["target_scope"],
                title=spec["title"],
                summary=spec["summary"],
                detail_json=spec["detail_json"],
                created_at=created_at,
                requested_by_name=requester.username,
                requested_by_id=int(requester.id),
                resource_type=spec["resource_type"],
                resource_id=spec["resource_id"],
                resource_code=spec["resource_code"],
                source_domain_id=int(domain.id),
                source_project_id=spec.get("source_project_id"),
                target_domain_id=spec.get("target_domain_id"),
                target_project_id=spec.get("target_project_id"),
                reviewer_id=int(reviewer.id),
                reviewer_name=reviewer.username,
                review_comment="演示数据：审批历史样例",
                expires_at=created_at + timedelta(days=2),
            )
        )
    await db.flush()
    logger.info("演示审批类型覆盖已重建：%s 条历史样例", len(specs))
    return len(specs)


async def _purge_showcase_tasks(db: AsyncSession, project_ids: set[int]) -> None:
    task_ids = select(BatchTask.id).where(
        BatchTask.project_id.in_(list(project_ids)),
        BatchTask.code.like(f"{SHOWCASE_TASK_PREFIX}%"),
    )
    await db.execute(
        delete(CaseRetryRequest).where(CaseRetryRequest.task_id.in_(task_ids))
    )
    await db.execute(
        delete(ExecutionRecord).where(ExecutionRecord.task_id.in_(task_ids))
    )
    await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))


async def seed_task_status_matrix(
    db: AsyncSession, *, projects: dict[str, Project]
) -> int:
    """补齐 FAILED / PENDING 任务，覆盖批量任务状态与删除前置校验。"""
    dev = projects.get("ask-bill-dev")
    if dev is None:
        return 0
    project_id = int(dev.id)
    await _purge_showcase_tasks(db, {project_id})

    environment = (
        await db.execute(
            select(Environment).where(
                Environment.project_id == project_id,
                Environment.code == "QA-MOCK",
            )
        )
    ).scalar_one_or_none()
    environment_id = int(environment.id) if environment is not None else None
    case = (
        await db.execute(
            select(TestCase)
            .where(TestCase.project_id == project_id, TestCase.status == "ACTIVE")
            .order_by(TestCase.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if case is None:
        logger.info("演示任务状态矩阵跳过：ask-bill-dev 没有可用用例")
        return 0
    case_id = int(case.id)

    base = datetime.now() - timedelta(days=2)
    failed = BatchTask(
        project_id=project_id,
        code=f"{SHOWCASE_TASK_PREFIX}-FAILED",
        name="演示 · Worker 异常失败批次",
        description="演示任务失败终态、失败原因与批量删除前置校验（失败态可直接删除）。",
        status="FAILED",
        task_role="RUN",
        control_state="FAILED",
        environment_id=environment_id,
        case_ids=[case_id],
        total_cases=1,
        finished_cases=1,
        error_count=1,
        concurrency=1,
        qps_limit=5.0,
        schedule_type="IMMEDIATE",
        schedule_active=False,
        repeat_rounds=1,
        round_index=1,
        created_by="demo-seed",
        created_at=base,
        updated_at=base + timedelta(minutes=3),
        started_at=base,
        finished_at=base + timedelta(minutes=3),
        last_run_at=base + timedelta(minutes=3),
        summary={"demo": True, "note": "演示 Worker 异常失败终态"},
        error_message="Worker 在执行过程中异常退出（演示数据）",
    )
    pending = BatchTask(
        project_id=project_id,
        code=f"{SHOWCASE_TASK_PREFIX}-PENDING",
        name="演示 · 等待启动批次",
        description="演示 PENDING 状态与「启动」动作；执行中/等待中任务需先终止才能删除。",
        status="PENDING",
        task_role="RUN",
        control_state="RUNNING",
        environment_id=environment_id,
        case_ids=[case_id],
        total_cases=1,
        finished_cases=0,
        concurrency=1,
        qps_limit=5.0,
        schedule_type="IMMEDIATE",
        schedule_active=False,
        repeat_rounds=1,
        round_index=1,
        created_by="demo-seed",
        created_at=base + timedelta(hours=1),
        updated_at=base + timedelta(hours=1),
    )
    db.add_all([failed, pending])
    await db.flush()

    db.add(
        ExecutionRecord(
            project_id=project_id,
            trace_uid=str(uuid.uuid4()),
            task_id=int(failed.id),
            case_id=case_id,
            case_version=int(case.current_version or 1),
            case_snapshot={
                "code": case.code,
                "name": case.name,
                "case_type": case.case_type,
                "owner": case.owner,
                "query": case.query,
            },
            environment_id=environment_id,
            source="BATCH",
            status="ERROR",
            attempt_no=1,
            error_kind="SYSTEM",
            pass_flag=False,
            turns_used=0,
            latency_ms=1500.0,
            started_at=base,
            finished_at=base + timedelta(milliseconds=1500),
            error_message="演示：Worker 在执行过程中异常退出",
            project_stage="DEV",
        )
    )
    await db.flush()
    logger.info("演示任务状态矩阵已重建：FAILED / PENDING 各 1 条")
    return 2


async def seed_showcase(
    db: AsyncSession,
    *,
    domains: dict[str, AgentDomain],
    projects: dict[str, Project],
    users: dict[str, SysUser],
) -> dict[str, int]:
    """一次性补强全部演示能力面；返回各类写入计数。"""
    analysis = await seed_analysis_progress(db)
    approvals = await seed_approval_coverage(
        db, domains=domains, projects=projects, users=users
    )
    tasks = await seed_task_status_matrix(db, projects=projects)
    # ARCH-010：showcase 可能新增执行记录，末尾幂等回填用例执行态读模型。
    rows = (
        await db.execute(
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
    ).all()
    grouped: dict[tuple[int, int], set[int | None]] = {}
    for project_id, case_id, environment_id in rows:
        grouped.setdefault((int(project_id), int(case_id)), set()).add(
            int(environment_id) if environment_id is not None else None
        )
    for (project_id, case_id), environment_ids in sorted(grouped.items()):
        await refresh_case_execution_stat_scopes(
            db,
            project_id=project_id,
            case_id=case_id,
            environment_ids=environment_ids,
            commit=False,
        )
    return {
        "analysis_cases": analysis["cases"],
        "analysis_executions": analysis["executions"],
        "analysis_owners": analysis["owners"],
        "approvals": approvals,
        "tasks": tasks,
    }