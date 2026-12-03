"""用例流转领域服务：QA → Dev 拉取/同步、Dev → QA 四道门禁晋级。

这是全系统唯一允许在同一 ``AgentDomain`` 下做跨项目快照复制的受控服务。
所有跨空间读写都在短 ``open_bypass_session()`` 事务内完成，并在落库前校验：

* ``source_project.domain_id == target_project.domain_id``；
* 操作人在对应项目拥有所需权限；
* 快照中的环境 / Prompt 引用会按目标空间 code 重新映射，避免跨项目悬空外键。
"""

from __future__ import annotations

import difflib
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.context import CurrentUser
from billing_qa.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from billing_qa.core.permissions import (
    ALL_PERMISSION_CODES,
    PermissionCode,
    role_default_permissions,
)
from billing_qa.core.search import (
    json_array_keyword_condition,
    keyword_condition,
    split_keywords,
)
from billing_qa.db.base import now
from billing_qa.db.session import open_bypass_session
from billing_qa.models.case_promotion import CasePromotion
from billing_qa.models.enums import ExecutionStatus
from billing_qa.models.environment import Environment
from billing_qa.models.execution import ExecutionRecord
from billing_qa.models.prompt_template import PromptTemplate
from billing_qa.models.test_case import TestCase, TestCaseRevision
from billing_qa.models.user import SysAuditLog, SysPermission, SysRole, sys_role_permission
from billing_qa.models.workspace import Project, ProjectMember
from billing_qa.schemas.case_flow import (
    PromotionDetail,
    PromotionList,
    PromotionOut,
    PullItemResult,
    PullResult,
    UpstreamCaseItem,
    UpstreamCaseList,
    UpstreamDiff,
    UpstreamUpdateItem,
)
from billing_qa.services.revision.snapshot import (
    SNAPSHOT_FIELDS,
    build_snapshot,
    diff_snapshots,
)
from billing_qa.services.templating.engine import render_text

CASE_FLOW_PULL = PermissionCode.CASE_FLOW_PULL.value
CASE_FLOW_PROMOTE_SUBMIT = PermissionCode.CASE_FLOW_PROMOTE_SUBMIT.value
CASE_FLOW_PROMOTE_APPROVE = PermissionCode.CASE_FLOW_PROMOTE_APPROVE.value

GATE3_WINDOW_DAYS = 14
_SIMILAR_THRESHOLD = 0.62


# ---------------------------------------------------------------------- #
# 权限与项目边界
# ---------------------------------------------------------------------- #
def _scope_allows(scopes: frozenset[str] | None, permission: str) -> bool:
    if not scopes or "*" in scopes:
        return True
    return any(
        scope == permission or (scope.endswith(":*") and permission.startswith(scope[:-1]))
        for scope in scopes
    )


async def _project_permissions(
    db: AsyncSession, user: CurrentUser, project_id: int
) -> frozenset[str]:
    if user.is_admin:
        return frozenset(ALL_PERMISSION_CODES)
    row = (
        await db.execute(
            select(SysRole.id, SysRole.code, SysRole.status)
            .join(ProjectMember, ProjectMember.role_id == SysRole.id)
            .where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == user.id,
            )
        )
    ).first()
    if row is None or row.status != "ACTIVE":
        return frozenset()
    codes = (
        await db.execute(
            select(SysPermission.code)
            .join(
                sys_role_permission,
                sys_role_permission.c.permission_id == SysPermission.id,
            )
            .where(sys_role_permission.c.role_id == row.id)
        )
    ).scalars().all()
    perms = set(codes) if codes else set(role_default_permissions(row.code))
    perms |= set(user.permissions)
    if user.token_scopes is not None:
        perms = {item for item in perms if _scope_allows(user.token_scopes, item)}
    return frozenset(perms)


async def _require_project_permission(
    db: AsyncSession, user: CurrentUser, project_id: int, code: str
) -> None:
    perms = await _project_permissions(db, user, project_id)
    if code not in perms:
        raise ForbiddenError(f"缺少项目权限 {code}")


async def _require_target_maintainer(
    db: AsyncSession, user: CurrentUser, target_project_id: int
) -> None:
    """晋级评审必须发生在目标 QA 项目，且角色为 PROJECT_MAINTAINER 及以上。"""
    await _require_project_permission(
        db, user, target_project_id, CASE_FLOW_PROMOTE_APPROVE
    )
    if user.is_admin:
        return
    role_code = await db.scalar(
        select(SysRole.code)
        .join(ProjectMember, ProjectMember.role_id == SysRole.id)
        .where(
            ProjectMember.project_id == target_project_id,
            ProjectMember.user_id == user.id,
        )
    )
    if role_code not in {"PROJECT_OWNER", "PROJECT_MAINTAINER"}:
        raise ForbiddenError("仅目标 QA 项目维护者及以上可以评审用例晋级")


async def _require_domain_pair(
    db: AsyncSession, source_project_id: int, target_project_id: int
) -> tuple[Project, Project]:
    source = await db.get(Project, source_project_id)
    target = await db.get(Project, target_project_id)
    if source is None or target is None:
        raise NotFoundError("源项目或目标项目不存在")
    if source.domain_id != target.domain_id:
        raise ForbiddenError("仅允许同一 AgentDomain 内的跨空间用例流转")
    return source, target


async def _qa_project_for(db: AsyncSession, domain_id: int) -> Project:
    project = (
        await db.execute(
            select(Project)
            .where(
                Project.domain_id == domain_id,
                Project.stage == "QA",
                Project.is_active.is_(True),
            )
            .order_by(Project.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if project is None:
        raise ValidationError("当前业务域缺少可用的 QA 项目")
    return project


async def _load_dev_scope(
    db: AsyncSession, dev_project_id: int
) -> tuple[Project, Project]:
    dev = await db.get(Project, dev_project_id)
    if dev is None:
        raise NotFoundError("开发项目不存在")
    if dev.stage != "DEV":
        raise ValidationError("仅 DEV 项目可以拉取或提交晋级")
    qa = await _qa_project_for(db, dev.domain_id)
    await _require_domain_pair(db, dev.id, qa.id)
    return dev, qa


# ---------------------------------------------------------------------- #
# 快照与引用重映射
# ---------------------------------------------------------------------- #
async def _latest_snapshot(db: AsyncSession, case: TestCase) -> dict[str, Any]:
    revision = (
        await db.execute(
            select(TestCaseRevision).where(
                TestCaseRevision.case_id == case.id,
                TestCaseRevision.version == case.current_version,
            )
        )
    ).scalar_one_or_none()
    if revision is not None and isinstance(revision.snapshot, dict):
        return dict(revision.snapshot)
    return build_snapshot(case)


def _ensure_lineage(case: TestCase) -> str:
    if not case.lineage_key:
        case.lineage_key = uuid.uuid4().hex
    return case.lineage_key


async def _unique_case_code(
    db: AsyncSession,
    project_id: int,
    desired: str,
    *,
    exclude_case_id: int | None = None,
) -> str:
    base = (desired or "PULLED-CASE").strip()[:50] or "PULLED-CASE"
    candidate = base
    suffix = 2
    while True:
        stmt = select(TestCase.id).where(
            TestCase.project_id == project_id, TestCase.code == candidate
        )
        if exclude_case_id is not None:
            stmt = stmt.where(TestCase.id != exclude_case_id)
        if await db.scalar(stmt) is None:
            return candidate
        suffix += 1
        candidate = f"{base}-{suffix}"


async def _remap_references(
    db: AsyncSession, snapshot: dict[str, Any], target_project_id: int
) -> dict[str, Any]:
    """把快照中的环境 / Prompt 引用映射到目标空间同 code 资产。"""
    data = dict(snapshot)
    env_id = data.get("environment_id")
    if env_id is not None:
        env = await db.get(Environment, int(env_id))
        target_env = None
        if env is not None:
            target_env = (
                await db.execute(
                    select(Environment)
                    .where(
                        Environment.project_id == target_project_id,
                        Environment.code == env.code,
                        Environment.is_archived.is_(False),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        data["environment_id"] = target_env.id if target_env is not None else None

    for field, strategy_field, version_field in (
        ("simulator_template_id", "simulator_template_strategy", "simulator_template_version"),
        ("judge_template_id", "judge_template_strategy", "judge_template_version"),
    ):
        template_id = data.get(field)
        if template_id is None:
            continue
        template = await db.get(PromptTemplate, int(template_id))
        target_template = None
        if template is not None:
            target_template = (
                await db.execute(
                    select(PromptTemplate)
                    .where(
                        PromptTemplate.code == template.code,
                        or_(
                            PromptTemplate.project_id == target_project_id,
                            and_(
                                PromptTemplate.project_id.is_(None),
                                PromptTemplate.domain_id.is_(None),
                            ),
                            and_(
                                PromptTemplate.project_id.is_(None),
                                PromptTemplate.domain_id
                                == select(Project.domain_id)
                                .where(Project.id == target_project_id)
                                .scalar_subquery(),
                            ),
                        ),
                    )
                    .order_by(
                        case(
                            (PromptTemplate.project_id.is_not(None), 0),
                            (PromptTemplate.domain_id.is_not(None), 1),
                            else_=2,
                        ),
                        PromptTemplate.id.asc(),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        if target_template is None:
            data[field] = None
            data[strategy_field] = "LATEST"
            data[version_field] = None
        else:
            data[field] = target_template.id
    return data


def _apply_snapshot(
    case: TestCase, snapshot: dict[str, Any], *, include_code: bool = False
) -> None:
    for field in SNAPSHOT_FIELDS:
        if field == "code" and not include_code:
            continue
        if field in snapshot and hasattr(case, field):
            setattr(case, field, snapshot[field])


# ---------------------------------------------------------------------- #
# 四道门禁
# ---------------------------------------------------------------------- #
def _gate(
    index: int,
    key: str,
    name: str,
    issues: list[str],
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "index": index,
        "key": key,
        "name": name,
        "passed": not issues,
        "issues": issues,
        "details": details or {},
    }


def _gate_contract(case: TestCase) -> dict[str, Any]:
    issues: list[str] = []
    case_type = str(case.case_type or "SINGLE")
    if case_type == "SINGLE":
        if not (case.query or "").strip():
            issues.append("单轮用例必须填写 query")
    elif case_type == "STATIC_MULTI":
        if not case.turns:
            issues.append("静态多轮用例必须填写至少一轮 turns")
        else:
            for index, turn in enumerate(case.turns, start=1):
                if not isinstance(turn, dict) or not str(turn.get("query") or "").strip():
                    issues.append(f"静态多轮第 {index} 轮缺少 query")
    elif case_type == "DYNAMIC_MULTI":
        if not (case.user_goal or "").strip():
            issues.append("动态多轮用例必须填写 user_goal")
    else:
        issues.append(f"未知用例类型 {case_type}")

    if case.grading_mode == "ANSWER_CONTRACT":
        envelope = case.answer_envelope if isinstance(case.answer_envelope, dict) else {}
        if not envelope.get("must"):
            issues.append("答案契约模式必须至少填写一条 Must 事实")
        if not (case.as_of or "").strip():
            issues.append("答案契约模式必须冻结 as_of")
        if case.input_type and case.input_type != "CLEAR" and not case.response_contract:
            issues.append("非清晰输入必须提供 response_contract")
    elif not any(
        (
            case.expected_answer,
            case.expected_rules,
            case.turns,
            case.user_goal,
        )
    ):
        issues.append(
            "LEGACY 用例至少需要 expected_answer / expected_rules / turns / user_goal 之一"
        )
    return _gate(
        1,
        "CONTRACT",
        "契约完整性",
        issues,
        details={"case_type": case_type, "grading_mode": case.grading_mode},
    )


async def _gate_template_rules(
    db: AsyncSession, case: TestCase, source_project_id: int
) -> dict[str, Any]:
    issues: list[str] = []
    details: dict[str, Any] = {}

    for field, label in (
        ("simulator_template_id", "模拟器模板"),
        ("judge_template_id", "裁判模板"),
    ):
        template_id = getattr(case, field, None)
        if template_id is None:
            continue
        template = await db.get(PromptTemplate, int(template_id))
        if template is None:
            issues.append(f"{label}不存在")
            continue
        expected_type = "USER_SIMULATOR" if field.startswith("simulator") else "LLM_JUDGE"
        if template.template_type != expected_type:
            issues.append(f"{label}类型不匹配（应为 {expected_type}）")
        if template.project_id not in (None, source_project_id):
            issues.append(f"{label}不属于当前空间")
        strategy = getattr(
            case,
            "simulator_template_strategy" if field.startswith("simulator") else "judge_template_strategy",
            "LATEST",
        )
        version = getattr(
            case,
            "simulator_template_version" if field.startswith("simulator") else "judge_template_version",
            None,
        )
        if strategy == "PINNED" and not version:
            issues.append(f"{label}选择 PINNED 策略时必须指定版本号")
        details[label] = {"id": template.id, "code": template.code}

    overrides = case.prompt_overrides
    if overrides is not None:
        if not isinstance(overrides, dict):
            issues.append("prompt_overrides 必须是对象")
        else:
            for key, value in overrides.items():
                if not isinstance(value, str):
                    issues.append(f"prompt_overrides.{key} 必须是字符串")
                    continue
                errors: list[str] = []
                render_text(value, {}, errors=errors)
                if errors:
                    issues.extend(f"prompt_overrides.{key}: {error}" for error in errors)
                    continue
                if "{{" in value:
                    variables = [
                        part.split("}}", 1)[0].strip()
                        for part in value.split("{{")[1:]
                    ]
                    if any(not item for item in variables):
                        issues.append(f"prompt_overrides.{key} 存在空的模板变量")

    rules = case.expected_rules
    if rules is not None:
        if not isinstance(rules, dict):
            issues.append("expected_rules 必须是对象")
        else:
            for key in ("amounts", "counts", "dates"):
                value = rules.get(key)
                if value is None:
                    continue
                if not isinstance(value, list):
                    issues.append(f"expected_rules.{key} 必须是数组")
                    continue
                for index, item in enumerate(value, start=1):
                    if not isinstance(item, dict):
                        issues.append(f"expected_rules.{key}[{index}] 必须是对象")
                    elif item.get("value") is None:
                        issues.append(f"expected_rules.{key}[{index}] 缺少 value")
            for key in ("must_contain", "must_not_contain"):
                value = rules.get(key)
                if value is not None and not isinstance(value, list):
                    issues.append(f"expected_rules.{key} 必须是数组")
            details["expected_rules_keys"] = sorted(rules)

    return _gate(2, "TEMPLATE_RULES", "模板与规则静态自检", issues, details=details)


async def _gate_execution_evidence(
    db: AsyncSession, case: TestCase
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    cutoff = now() - timedelta(days=GATE3_WINDOW_DAYS)
    record = (
        await db.execute(
            select(ExecutionRecord)
            .where(
                ExecutionRecord.project_id == case.project_id,
                ExecutionRecord.case_id == case.id,
                ExecutionRecord.case_version == case.current_version,
                # R3：终态只能是既有 ExecutionStatus.PASS（"PASS"），严禁 "PASSED"。
                ExecutionRecord.status == ExecutionStatus.PASS.value,
                ExecutionRecord.finished_at.is_not(None),
                ExecutionRecord.finished_at >= cutoff,
            )
            .order_by(ExecutionRecord.finished_at.desc(), ExecutionRecord.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if record is None:
        return (
            _gate(
                3,
                "EXECUTION_EVIDENCE",
                "开发执行实证",
                [
                    f"近 {GATE3_WINDOW_DAYS} 天内未找到 case_version={case.current_version} "
                    '且 status="PASS" 的有效执行记录'
                ],
                details={"window_days": GATE3_WINDOW_DAYS, "case_version": case.current_version},
            ),
            None,
        )
    evidence = {
        "execution_id": record.id,
        "trace_uid": record.trace_uid,
        "total_score": record.total_score,
        "turns_used": record.turns_used,
        "latency_ms": record.latency_ms,
        "finished_at": record.finished_at.isoformat() if record.finished_at else None,
        "case_version": record.case_version,
        "status": record.status,
    }
    return (
        _gate(
            3,
            "EXECUTION_EVIDENCE",
            "开发执行实证",
            [],
            details={"window_days": GATE3_WINDOW_DAYS, **evidence},
        ),
        evidence,
    )


def _normalized_text(case: TestCase) -> str:
    parts = [
        case.name or "",
        case.query or "",
        case.expected_answer or "",
        case.user_goal or "",
        " ".join(case.tags or []),
    ]
    return " ".join(" ".join(part.split()).lower() for part in parts if part)


async def _gate_lineage_dedupe(
    db: AsyncSession,
    case: TestCase,
    target_project_id: int,
    *,
    source_project_id: int,
) -> dict[str, Any]:
    await _require_domain_pair(db, source_project_id, target_project_id)
    lineage = _ensure_lineage(case)
    paired = (
        await db.execute(
            select(TestCase)
            .where(
                TestCase.project_id == target_project_id,
                TestCase.lineage_key == lineage,
                TestCase.deleted_at.is_(None),
            )
            .order_by(TestCase.id)
            .limit(1)
        )
    ).scalar_one_or_none()

    issues: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {
        "lineage_key": lineage,
        "action_type": "UPDATE" if paired is not None else "CREATE",
        "target_case_id": paired.id if paired is not None else None,
        "target_version_at_submit": paired.current_version if paired is not None else None,
    }
    if paired is not None:
        return _gate(4, "LINEAGE_DEDUPE", "血缘定位与查重预警", issues, details=details)

    exact = None
    if case.dedupe_hash:
        exact = (
            await db.execute(
                select(TestCase)
                .where(
                    TestCase.project_id == target_project_id,
                    TestCase.deleted_at.is_(None),
                    TestCase.dedupe_hash == case.dedupe_hash,
                )
                .order_by(TestCase.id)
                .limit(1)
            )
        ).scalar_one_or_none()
    if exact is not None:
        issues.append(f"QA 空间已存在同 dedupe_hash 用例 {exact.code}，禁止重复导入")
        details["exact_duplicate"] = {"id": exact.id, "code": exact.code}
    else:
        code_case = (
            await db.execute(
                select(TestCase)
                .where(
                    TestCase.project_id == target_project_id,
                    TestCase.deleted_at.is_(None),
                    TestCase.code == case.code,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if code_case is not None:
            issues.append(
                f"QA 空间已存在同编号用例 {code_case.code}，请调整编号或先建立血缘配对"
            )
            details["code_duplicate"] = {"id": code_case.id, "code": code_case.code}

    candidates_stmt = select(TestCase).where(
        TestCase.project_id == target_project_id,
        TestCase.deleted_at.is_(None),
    )
    # 复用 core/search.py：先用标签关键词收窄疑似重复候选，再算相似度。
    keyword = ";".join(
        split_keywords(";".join(str(tag) for tag in (case.tags or [])))[:6]
    )
    similar_filter = keyword_condition(
        (TestCase.name, TestCase.query, TestCase.expected_answer), keyword
    )
    if similar_filter is not None:
        candidates_stmt = candidates_stmt.where(similar_filter)
    candidates = (
        await db.execute(
            candidates_stmt.order_by(TestCase.updated_at.desc()).limit(300)
        )
    ).scalars().all()
    source_text = _normalized_text(case)
    similar: list[dict[str, Any]] = []
    if source_text:
        for candidate in candidates:
            score = difflib.SequenceMatcher(
                None, source_text, _normalized_text(candidate)
            ).ratio()
            if score >= _SIMILAR_THRESHOLD:
                similar.append(
                    {
                        "id": candidate.id,
                        "code": candidate.code,
                        "name": candidate.name,
                        "score": round(score, 3),
                    }
                )
        similar.sort(key=lambda item: item["score"], reverse=True)
        similar = similar[:5]
    if similar:
        warnings.append(
            "QA 空间存在相似用例，评审时请确认是否应改为 UPDATE：" + "、".join(
                f"{item['code']}({item['score']})" for item in similar
            )
        )
        details["similar_cases"] = similar
    return _gate(4, "LINEAGE_DEDUPE", "血缘定位与查重预警", issues, details=details)


async def _run_gates(
    db: AsyncSession, case: TestCase, target_project_id: int
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    evidence_gate, evidence = await _gate_execution_evidence(db, case)
    gates = [
        _gate_contract(case),
        await _gate_template_rules(db, case, case.project_id),
        evidence_gate,
    ]
    lineage_gate = await _gate_lineage_dedupe(
        db, case, target_project_id, source_project_id=case.project_id
    )
    gates.append(lineage_gate)
    passed = all(gate["passed"] for gate in gates)
    details = lineage_gate["details"]
    warnings = [
        f"相似用例 {item['code']}（相似度 {item['score']}）"
        for item in details.get("similar_cases") or []
    ]
    report = {
        "passed": passed,
        "action_type": details.get("action_type", "CREATE"),
        "target_case_id": details.get("target_case_id"),
        "target_version_at_submit": details.get("target_version_at_submit"),
        "gates": gates,
        "warnings": warnings,
    }
    return report, evidence


# ---------------------------------------------------------------------- #
# 审计
# ---------------------------------------------------------------------- #
def _audit(
    db: AsyncSession,
    *,
    project_id: int,
    user: CurrentUser | None,
    action: str,
    resource: str,
    resource_id: int | str,
    detail: dict[str, Any] | None = None,
) -> None:
    db.add(
        SysAuditLog(
            project_id=project_id,
            actor_id=user.id if user is not None else None,
            actor_username=user.username if user is not None else "system",
            action=action,
            resource=resource,
            resource_id=str(resource_id),
            success=True,
            detail=detail,
        )
    )


# ---------------------------------------------------------------------- #
# 链路 A：QA 全集 → Dev 子集
# ---------------------------------------------------------------------- #
async def list_upstream_qa_cases(
    dev_project_id: int,
    *,
    operator: CurrentUser,
    tag: str | None = None,
    caliber: str | None = None,
    module: str | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> UpstreamCaseList:
    page = max(1, int(page))
    page_size = min(max(1, int(page_size)), 200)
    async with open_bypass_session() as db:
        dev, qa = await _load_dev_scope(db, dev_project_id)
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        # 同域拉取权限（Dev 侧 case_flow:pull）即允许只读同域 QA 基线；
        # 不强制要求 Dev 成员同时是 QA 项目成员。

        conditions: list[Any] = [
            TestCase.project_id == qa.id,
            TestCase.deleted_at.is_(None),
        ]
        tag_filter = json_array_keyword_condition(TestCase.tags, tag)
        if tag_filter is not None:
            conditions.append(tag_filter)
        module_filter = json_array_keyword_condition(TestCase.tags, module)
        if module_filter is not None:
            conditions.append(module_filter)
        if keyword:
            clause = keyword_condition(
                (TestCase.code, TestCase.name, TestCase.description), keyword
            )
            if clause is not None:
                conditions.append(clause)
        if caliber:
            clause = keyword_condition((TestCase.expected_answer,), caliber)
            if clause is not None:
                conditions.append(clause)

        total = int(
            (
                await db.execute(
                    select(func.count()).select_from(TestCase).where(*conditions)
                )
            ).scalar_one()
        )
        rows = (
            await db.execute(
                select(TestCase)
                .where(*conditions)
                .order_by(TestCase.updated_at.desc(), TestCase.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).scalars().all()

        lineage_keys = [row.lineage_key for row in rows if row.lineage_key]
        paired_map: dict[str, TestCase] = {}
        if lineage_keys:
            paired_rows = (
                await db.execute(
                    select(TestCase).where(
                        TestCase.project_id == dev.id,
                        TestCase.lineage_key.in_(lineage_keys),
                        TestCase.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
            paired_map = {row.lineage_key: row for row in paired_rows}

        items = []
        for row in rows:
            paired = paired_map.get(row.lineage_key) if row.lineage_key else None
            items.append(
                UpstreamCaseItem(
                    id=row.id,
                    code=row.code,
                    name=row.name,
                    description=row.description,
                    case_type=row.case_type,
                    priority=row.priority,
                    tags=row.tags,
                    case_tier=row.case_tier or "QA_BASELINE",
                    current_version=row.current_version,
                    updated_at=row.updated_at,
                    dedupe_hash=row.dedupe_hash,
                    paired_dev_case_id=paired.id if paired else None,
                    paired_dev_case_code=paired.code if paired else None,
                )
            )
        return UpstreamCaseList(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            project_id=qa.id,
            project_code=qa.code,
        )


async def pull_subset_from_qa(
    dev_project_id: int,
    qa_case_ids: list[int],
    *,
    operator: CurrentUser,
    conflict_policy: str = "skip",
) -> PullResult:
    if conflict_policy not in {"skip", "overwrite", "new_lineage"}:
        raise ValidationError("conflict_policy 仅支持 skip / overwrite / new_lineage")
    ordered = list(dict.fromkeys(int(cid) for cid in qa_case_ids))
    result = PullResult()
    async with open_bypass_session() as db:
        dev, qa = await _load_dev_scope(db, dev_project_id)
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        # 同域拉取权限（Dev 侧 case_flow:pull）即允许只读同域 QA 基线；
        # 不强制要求 Dev 成员同时是 QA 项目成员。
        for qa_case_id in ordered:
            qa_case = await db.get(TestCase, qa_case_id)
            if (
                qa_case is None
                or qa_case.project_id != qa.id
                or qa_case.deleted_at is not None
            ):
                result.failed += 1
                result.items.append(
                    PullItemResult(
                        qa_case_id=qa_case_id,
                        status="failed",
                        message="QA 用例不存在或已删除",
                    )
                )
                continue
            snapshot = await _latest_snapshot(db, qa_case)
            remapped = await _remap_references(db, snapshot, dev.id)
            lineage = _ensure_lineage(qa_case)
            paired = (
                await db.execute(
                    select(TestCase)
                    .where(
                        TestCase.project_id == dev.id,
                        TestCase.lineage_key == lineage,
                        TestCase.deleted_at.is_(None),
                    )
                    .order_by(TestCase.id)
                    .limit(1)
                )
            ).scalar_one_or_none()

            if paired is not None and conflict_policy == "skip":
                result.skipped += 1
                result.items.append(
                    PullItemResult(
                        qa_case_id=qa_case_id,
                        status="skipped",
                        dev_case_id=paired.id,
                        dev_case_code=paired.code,
                        message="Dev 已存在血缘配对，按 skip 策略跳过",
                    )
                )
                continue

            if paired is not None and conflict_policy == "overwrite":
                _apply_snapshot(paired, remapped, include_code=False)
                paired.origin_type = "PULLED_FROM_QA"
                paired.case_tier = "DEV_WORKING"
                paired.upstream_case_id = qa_case.id
                paired.upstream_revision_version = qa_case.current_version
                paired.updated_by = operator.username
                paired.current_version += 1
                await db.flush()
                db.add(
                    TestCaseRevision(
                        case_id=paired.id,
                        project_id=dev.id,
                        version=paired.current_version,
                        change_type="UPDATE",
                        operator=operator.username,
                        summary=f"从 QA 用例 {qa_case.code} 同步最新快照",
                        snapshot=build_snapshot(paired),
                    )
                )
                result.updated += 1
                result.items.append(
                    PullItemResult(
                        qa_case_id=qa_case_id,
                        status="updated",
                        dev_case_id=paired.id,
                        dev_case_code=paired.code,
                        message="已覆盖 Dev 血缘配对用例",
                    )
                )
                continue

            desired_code = snapshot.get("code") or qa_case.code
            code = await _unique_case_code(db, dev.id, str(desired_code))
            case_fields = {
                key: value
                for key, value in remapped.items()
                if key in TestCase.__table__.columns and key not in {"id", "project_id", "code"}
            }
            case = TestCase(
                **case_fields,
                project_id=dev.id,
                code=code,
                current_version=1,
                created_by=operator.username,
                updated_by=operator.username,
                lineage_key=(
                    uuid.uuid4().hex if conflict_policy == "new_lineage" else lineage
                ),
                upstream_case_id=qa_case.id,
                upstream_revision_version=qa_case.current_version,
                origin_type="PULLED_FROM_QA",
                case_tier="DEV_WORKING",
            )
            db.add(case)
            await db.flush()
            db.add(
                TestCaseRevision(
                    case_id=case.id,
                    project_id=dev.id,
                    version=1,
                    change_type="CREATE",
                    operator=operator.username,
                    summary=f"从 QA 用例 {qa_case.code} 拉取",
                    snapshot=build_snapshot(case),
                )
            )
            result.created += 1
            result.items.append(
                PullItemResult(
                    qa_case_id=qa_case_id,
                    status="created",
                    dev_case_id=case.id,
                    dev_case_code=case.code,
                    message="已复制为新的 Dev 用例",
                )
            )
        await db.commit()
    return result


async def check_upstream_updates(
    dev_project_id: int, *, operator: CurrentUser
) -> list[UpstreamUpdateItem]:
    async with open_bypass_session() as db:
        dev, qa = await _load_dev_scope(db, dev_project_id)
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        rows = (
            await db.execute(
                select(TestCase).where(
                    TestCase.project_id == dev.id,
                    TestCase.upstream_case_id.is_not(None),
                    TestCase.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        if not rows:
            return []
        upstream_ids = {int(row.upstream_case_id) for row in rows if row.upstream_case_id}
        upstream_rows = (
            await db.execute(
                select(TestCase).where(
                    TestCase.project_id == qa.id,
                    TestCase.id.in_(upstream_ids),
                    TestCase.deleted_at.is_(None),
                )
            )
        ).scalars().all()
        upstream_map = {row.id: row for row in upstream_rows}
        updates: list[UpstreamUpdateItem] = []
        for row in rows:
            upstream = upstream_map.get(int(row.upstream_case_id or 0))
            if upstream is None:
                continue
            local_version = int(row.upstream_revision_version or 0)
            if upstream.current_version <= local_version:
                continue
            updates.append(
                UpstreamUpdateItem(
                    dev_case_id=row.id,
                    dev_case_code=row.code,
                    dev_case_name=row.name,
                    upstream_case_id=upstream.id,
                    upstream_case_code=upstream.code,
                    local_version=local_version,
                    upstream_version=upstream.current_version,
                    upstream_updated_at=upstream.updated_at,
                )
            )
        return updates


async def get_upstream_diff(
    dev_case_id: int, *, operator: CurrentUser
) -> UpstreamDiff:
    async with open_bypass_session() as db:
        dev_case = await db.get(TestCase, dev_case_id)
        if dev_case is None or dev_case.deleted_at is not None:
            raise NotFoundError("Dev 用例不存在")
        dev = await db.get(Project, dev_case.project_id)
        if dev is None or dev.stage != "DEV":
            raise ValidationError("仅 DEV 用例支持上游 Diff")
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        if dev_case.upstream_case_id is None:
            raise ValidationError("该用例尚未绑定 QA 上游")
        qa_case = await db.get(TestCase, dev_case.upstream_case_id)
        if qa_case is None or qa_case.deleted_at is not None:
            raise NotFoundError("上游 QA 用例不存在")
        await _require_domain_pair(db, dev.id, qa_case.project_id)
        local_snapshot = await _latest_snapshot(db, dev_case)
        upstream_snapshot = await _latest_snapshot(db, qa_case)
        changes = diff_snapshots(local_snapshot, upstream_snapshot)
        return UpstreamDiff(
            dev_case_id=dev_case.id,
            dev_case_code=dev_case.code,
            upstream_case_id=qa_case.id,
            local_version=int(dev_case.upstream_revision_version or 0),
            upstream_version=qa_case.current_version,
            changes=changes,
            total=len(changes),
        )


async def sync_from_upstream(
    dev_case_id: int, *, operator: CurrentUser
) -> dict[str, Any]:
    async with open_bypass_session() as db:
        dev_case = await db.get(TestCase, dev_case_id)
        if dev_case is None or dev_case.deleted_at is not None:
            raise NotFoundError("Dev 用例不存在")
        dev = await db.get(Project, dev_case.project_id)
        if dev is None or dev.stage != "DEV":
            raise ValidationError("仅 DEV 用例支持上游同步")
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        if dev_case.upstream_case_id is None:
            raise ValidationError("该用例尚未绑定 QA 上游")
        qa_case = await db.get(TestCase, dev_case.upstream_case_id)
        if qa_case is None or qa_case.deleted_at is not None:
            raise NotFoundError("上游 QA 用例不存在")
        await _require_domain_pair(db, dev.id, qa_case.project_id)
        local_snapshot = await _latest_snapshot(db, dev_case)
        upstream_snapshot = await _latest_snapshot(db, qa_case)
        changes = diff_snapshots(local_snapshot, upstream_snapshot)
        remapped = await _remap_references(db, upstream_snapshot, dev.id)
        _apply_snapshot(dev_case, remapped, include_code=False)
        dev_case.origin_type = "PULLED_FROM_QA"
        dev_case.case_tier = "DEV_WORKING"
        dev_case.upstream_revision_version = qa_case.current_version
        dev_case.updated_by = operator.username
        dev_case.current_version += 1
        await db.flush()
        db.add(
            TestCaseRevision(
                case_id=dev_case.id,
                project_id=dev.id,
                version=dev_case.current_version,
                change_type="UPDATE",
                operator=operator.username,
                summary=f"同步 QA 用例 {qa_case.code} v{qa_case.current_version}",
                snapshot=build_snapshot(dev_case),
            )
        )
        await db.commit()
        return {
            "dev_case_id": dev_case.id,
            "dev_case_code": dev_case.code,
            "version": dev_case.current_version,
            "upstream_revision_version": dev_case.upstream_revision_version,
            "changes": changes,
        }


async def ignore_upstream_version(
    dev_case_id: int, *, operator: CurrentUser
) -> dict[str, Any]:
    async with open_bypass_session() as db:
        dev_case = await db.get(TestCase, dev_case_id)
        if dev_case is None or dev_case.deleted_at is not None:
            raise NotFoundError("Dev 用例不存在")
        dev = await db.get(Project, dev_case.project_id)
        if dev is None or dev.stage != "DEV":
            raise ValidationError("仅 DEV 用例支持忽略上游版本")
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PULL)
        if dev_case.upstream_case_id is None:
            raise ValidationError("该用例尚未绑定 QA 上游")
        qa_case = await db.get(TestCase, dev_case.upstream_case_id)
        if qa_case is None or qa_case.deleted_at is not None:
            raise NotFoundError("上游 QA 用例不存在")
        await _require_domain_pair(db, dev.id, qa_case.project_id)
        dev_case.upstream_revision_version = qa_case.current_version
        dev_case.updated_by = operator.username
        await db.commit()
        return {
            "dev_case_id": dev_case.id,
            "ignored_upstream_version": qa_case.current_version,
        }


# ---------------------------------------------------------------------- #
# 链路 B：Dev → QA 四道门禁晋级
# ---------------------------------------------------------------------- #
async def submit_promotion(
    dev_project_id: int,
    source_case_ids: list[int],
    *,
    operator: CurrentUser,
    note: str | None = None,
) -> list[PromotionOut]:
    ordered = list(dict.fromkeys(int(cid) for cid in source_case_ids))
    if not ordered:
        raise ValidationError("至少选择一条 Dev 用例")
    created: list[CasePromotion] = []
    async with open_bypass_session() as db:
        dev, qa = await _load_dev_scope(db, dev_project_id)
        await _require_project_permission(db, operator, dev.id, CASE_FLOW_PROMOTE_SUBMIT)
        for case_id in ordered:
            case = await db.get(TestCase, case_id)
            if (
                case is None
                or case.project_id != dev.id
                or case.deleted_at is not None
            ):
                raise NotFoundError(f"Dev 用例 {case_id} 不存在或不属于当前项目")
            _ensure_lineage(case)
            snapshot = await _latest_snapshot(db, case)
            report, evidence = await _run_gates(db, case, qa.id)
            promotion = CasePromotion(
                domain_id=dev.domain_id,
                source_project_id=dev.id,
                target_project_id=qa.id,
                source_case_id=case.id,
                source_revision_version=case.current_version,
                source_snapshot=snapshot,
                target_case_id=report.get("target_case_id"),
                action_type=report["action_type"],
                status="PENDING_REVIEW" if report["passed"] else "GATE_FAILED",
                gate_report=report,
                evidence_snapshot=evidence,
                submit_note=note,
                submitted_by=operator.username,
            )
            db.add(promotion)
            await db.flush()
            created.append(promotion)
            if report["passed"]:
                _audit(
                    db,
                    project_id=qa.id,
                    user=operator,
                    action="case_promotion:submitted",
                    resource="case_promotion",
                    resource_id=promotion.id,
                    detail={
                        "source_project_id": dev.id,
                        "source_case_id": case.id,
                        "source_case_code": case.code,
                        "action_type": report["action_type"],
                        "gate_report": report,
                    },
                )
        await db.commit()
        return [PromotionOut.model_validate(item) for item in created]


async def _load_promotion_for_update(
    db: AsyncSession, promotion_id: int
) -> CasePromotion:
    promotion = (
        await db.execute(
            select(CasePromotion)
            .where(CasePromotion.id == promotion_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if promotion is None:
        raise NotFoundError("晋级单不存在")
    return promotion


async def approve_promotion(
    promotion_id: int,
    *,
    project_id: int,
    reviewer: CurrentUser,
    comment: str | None = None,
) -> PromotionOut:
    async with open_bypass_session() as db:
        promotion = await _load_promotion_for_update(db, promotion_id)
        if int(project_id) != promotion.target_project_id:
            raise ForbiddenError("只能在目标 QA 项目内评审该晋级单")
        if promotion.status != "PENDING_REVIEW":
            raise ConflictError("仅待评审的晋级单可以批准")
        await _require_target_maintainer(db, reviewer, promotion.target_project_id)
        source_case = await db.get(TestCase, promotion.source_case_id)
        if source_case is None or source_case.deleted_at is not None:
            raise ConflictError("源 Dev 用例已删除，无法晋级")
        target_project = await db.get(Project, promotion.target_project_id)
        if target_project is None:
            raise NotFoundError("目标 QA 项目不存在")
        await _require_domain_pair(
            db, promotion.source_project_id, promotion.target_project_id
        )
        _ensure_lineage(source_case)
        snapshot = await _remap_references(
            db, promotion.source_snapshot, promotion.target_project_id
        )

        if promotion.action_type == "CREATE":
            desired_code = str(snapshot.get("code") or source_case.code)
            exists = await db.scalar(
                select(TestCase.id).where(
                    TestCase.project_id == promotion.target_project_id,
                    TestCase.code == desired_code,
                )
            )
            if exists is not None:
                raise ConflictError(
                    f"QA 空间已存在编号 {desired_code}，请退回开发调整编号后重新提交"
                )
            case_fields = {
                key: value
                for key, value in snapshot.items()
                if key
                in TestCase.__table__.columns
                and key
                not in {
                    "id",
                    "project_id",
                    "code",
                    "current_version",
                    "deleted_at",
                }
            }
            target_case = TestCase(
                **case_fields,
                project_id=promotion.target_project_id,
                code=desired_code,
                current_version=1,
                lineage_key=source_case.lineage_key,
                upstream_case_id=None,
                upstream_revision_version=None,
                origin_type="PROMOTED_FROM_DEV",
                case_tier="QA_BASELINE",
                created_by=reviewer.username,
                updated_by=reviewer.username,
            )
            db.add(target_case)
            try:
                await db.flush()
            except IntegrityError as exc:
                # 并发/期间新增同 code 用例时，唯一索引冲突必须转 409，不能冒泡成 500。
                raise ConflictError(
                    f"QA 空间已存在编号 {desired_code}，请退回开发调整编号后重新提交"
                ) from exc
            db.add(
                TestCaseRevision(
                    case_id=target_case.id,
                    project_id=promotion.target_project_id,
                    version=1,
                    change_type="CREATE",
                    operator=reviewer.username,
                    summary=f"晋级自 Dev 用例 {source_case.code} v{promotion.source_revision_version}",
                    snapshot=build_snapshot(target_case),
                )
            )
            promotion.target_case_id = target_case.id
        else:
            target_case = (
                await db.get(TestCase, promotion.target_case_id)
                if promotion.target_case_id is not None
                else None
            )
            if target_case is None or target_case.project_id != promotion.target_project_id:
                target_case = (
                    await db.execute(
                        select(TestCase)
                        .where(
                            TestCase.project_id == promotion.target_project_id,
                            TestCase.lineage_key == source_case.lineage_key,
                            TestCase.deleted_at.is_(None),
                        )
                        .order_by(TestCase.id)
                        .limit(1)
                    )
                ).scalar_one_or_none()
            if target_case is None or target_case.deleted_at is not None:
                raise ConflictError("目标 QA 用例已不存在，请退回开发后重新提交")
            baseline = (promotion.gate_report or {}).get("target_version_at_submit")
            if baseline is not None and int(target_case.current_version) != int(baseline):
                raise ConflictError(
                    "QA 用例在评审期间已产生新版本（基线冲突），请退回开发重新提交"
                )
            _apply_snapshot(target_case, snapshot, include_code=False)
            target_case.origin_type = "PROMOTED_FROM_DEV"
            target_case.case_tier = "QA_BASELINE"
            target_case.upstream_case_id = None
            target_case.upstream_revision_version = None
            target_case.updated_by = reviewer.username
            target_case.current_version += 1
            await db.flush()
            db.add(
                TestCaseRevision(
                    case_id=target_case.id,
                    project_id=promotion.target_project_id,
                    version=target_case.current_version,
                    change_type="UPDATE",
                    operator=reviewer.username,
                    summary=f"晋级更新自 Dev 用例 {source_case.code} v{promotion.source_revision_version}",
                    snapshot=build_snapshot(target_case),
                )
            )
            promotion.target_case_id = target_case.id

        source_case.upstream_case_id = target_case.id
        source_case.upstream_revision_version = target_case.current_version
        source_case.updated_by = reviewer.username

        promotion.status = "APPROVED"
        promotion.reviewer_id = reviewer.id
        promotion.reviewed_by = reviewer.username
        promotion.review_comment = comment
        promotion.reviewed_at = now()

        detail = {
            "promotion_id": promotion.id,
            "action_type": promotion.action_type,
            "target_case_id": target_case.id,
            "target_case_code": target_case.code,
            "target_version": target_case.current_version,
            "source_case_id": source_case.id,
            "source_case_code": source_case.code,
            "review_comment": comment,
        }
        _audit(
            db,
            project_id=promotion.target_project_id,
            user=reviewer,
            action="case_promotion:approved",
            resource="case_promotion",
            resource_id=promotion.id,
            detail=detail,
        )
        _audit(
            db,
            project_id=promotion.source_project_id,
            user=reviewer,
            action="case_promotion:approved",
            resource="case_promotion",
            resource_id=promotion.id,
            detail=detail,
        )
        await db.commit()
        return PromotionOut.model_validate(promotion)


async def _review_decision(
    promotion_id: int,
    *,
    project_id: int,
    reviewer: CurrentUser,
    comment: str | None,
    status: str,
    action: str,
) -> PromotionOut:
    if status == "CHANGES_REQUESTED" and not (comment or "").strip():
        raise ValidationError("退回修改必须填写评审意见")
    async with open_bypass_session() as db:
        promotion = await _load_promotion_for_update(db, promotion_id)
        if int(project_id) != promotion.target_project_id:
            raise ForbiddenError("只能在目标 QA 项目内评审该晋级单")
        if promotion.status != "PENDING_REVIEW":
            raise ConflictError("仅待评审的晋级单可以评审")
        await _require_target_maintainer(db, reviewer, promotion.target_project_id)
        promotion.status = status
        promotion.reviewer_id = reviewer.id
        promotion.reviewed_by = reviewer.username
        promotion.review_comment = comment
        promotion.reviewed_at = now()
        _audit(
            db,
            project_id=promotion.source_project_id,
            user=reviewer,
            action=action,
            resource="case_promotion",
            resource_id=promotion.id,
            detail={
                "promotion_id": promotion.id,
                "source_case_id": promotion.source_case_id,
                "review_comment": comment,
                "status": status,
            },
        )
        await db.commit()
        return PromotionOut.model_validate(promotion)


async def request_changes_promotion(
    promotion_id: int, *, project_id: int, reviewer: CurrentUser, comment: str
) -> PromotionOut:
    return await _review_decision(
        promotion_id,
        project_id=project_id,
        reviewer=reviewer,
        comment=comment,
        status="CHANGES_REQUESTED",
        action="case_promotion:changes_requested",
    )


async def reject_promotion(
    promotion_id: int,
    *,
    project_id: int,
    reviewer: CurrentUser,
    comment: str | None = None,
) -> PromotionOut:
    return await _review_decision(
        promotion_id,
        project_id=project_id,
        reviewer=reviewer,
        comment=comment,
        status="REJECTED",
        action="case_promotion:rejected",
    )


# ---------------------------------------------------------------------- #
# 查询
# ---------------------------------------------------------------------- #
async def list_promotions(
    db: AsyncSession,
    project_id: int,
    *,
    status: str | None = None,
    direction: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> PromotionList:
    conditions: list[Any] = [
        or_(
            CasePromotion.source_project_id == project_id,
            CasePromotion.target_project_id == project_id,
        )
    ]
    if status:
        conditions.append(CasePromotion.status == status)
    if direction == "submitted":
        conditions.append(CasePromotion.source_project_id == project_id)
    elif direction == "review":
        conditions.append(CasePromotion.target_project_id == project_id)
    total = int(
        (
            await db.execute(
                select(func.count()).select_from(CasePromotion).where(*conditions)
            )
        ).scalar_one()
    )
    rows = (
        await db.execute(
            select(CasePromotion)
            .where(*conditions)
            .order_by(CasePromotion.created_at.desc(), CasePromotion.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()
    return PromotionList(
        items=[PromotionOut.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


async def get_promotion_detail(
    promotion_id: int, *, project_id: int
) -> PromotionDetail:
    async with open_bypass_session() as db:
        promotion = await db.get(CasePromotion, promotion_id)
        if promotion is None:
            raise NotFoundError("晋级单不存在")
        if project_id not in (
            promotion.source_project_id,
            promotion.target_project_id,
        ):
            raise ForbiddenError("无权查看该晋级单")
        target_snapshot: dict[str, Any] | None = None
        diff: list[dict[str, Any]] = []
        if promotion.target_case_id is not None:
            target_case = await db.get(TestCase, promotion.target_case_id)
            if target_case is not None:
                target_snapshot = await _latest_snapshot(db, target_case)
                diff = diff_snapshots(target_snapshot, promotion.source_snapshot)
        detail = PromotionDetail.model_validate(promotion)
        detail.target_snapshot = target_snapshot
        detail.diff = diff
        return detail
