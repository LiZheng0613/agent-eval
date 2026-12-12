"""批量任务处理视图服务。

约定：
- 只为**每个用例最近一次执行**的失败/异常结果建立处理记录；
- 建立记录时优先用用例负责人自动承接，负责人不可用才进入待分派；
- 关闭前必须填写问题归属；
- 所有写操作记录时间线与审计日志。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.audit import write_audit
from agent_eval.core.context import CurrentUser
from agent_eval.core.event_bus import event_bus
from agent_eval.core.exceptions import ConflictError, NotFoundError, ValidationError
from agent_eval.core.search import json_array_keyword_condition, keyword_condition
from agent_eval.db.base import now
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.enums import ExecutionIssueType, ExecutionStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysRole, SysUser
from agent_eval.models.workspace import ProjectMember
from agent_eval.schemas.case import CaseExecutionItem
from agent_eval.schemas.triage import (
    TriageAssigneeOut,
    TriageBulkIn,
    TriageBulkOut,
    TriageClusterOut,
    TriageEventOut,
    TriageInfo,
    TriageItemOut,
    TriageStageCounts,
    TriageSummaryOut,
    TriageUpdateIn,
)

TRIAGE_STATUSES = (
    ExecutionStatus.FAIL.value,
    ExecutionStatus.ERROR.value,
    ExecutionStatus.MAX_TURNS_EXCEEDED.value,
    ExecutionStatus.REPETITION_ABORT.value,
)
FINISHED_STATUSES = (
    *TRIAGE_STATUSES,
    ExecutionStatus.PASS.value,
    ExecutionStatus.ABORTED.value,
)
OPEN_STAGES = ("UNASSIGNED", "IN_PROGRESS", "PENDING_VERIFY")
STAGE_ORDER = {"UNASSIGNED": 0, "IN_PROGRESS": 1, "PENDING_VERIFY": 2, "DONE": 3, "IGNORED": 4}
PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2}
SLA_HOURS = {"P0": 8, "P1": 24, "P2": 72}
VALID_ISSUE_TYPES = {item.value for item in ExecutionIssueType}


def _latest_exec_subquery(task_id: int):
    return (
        select(func.max(ExecutionRecord.id))
        .where(
            ExecutionRecord.task_id == task_id,
            ExecutionRecord.status.in_(FINISHED_STATUSES),
        )
        .group_by(ExecutionRecord.case_id)
        .scalar_subquery()
    )


async def _active_members(db: AsyncSession, project_id: int) -> dict[str, dict]:
    rows = (
        await db.execute(
            select(
                SysUser.username,
                SysUser.display_name,
                SysRole.id,
                SysRole.code,
                SysRole.name,
            )
            .join(ProjectMember, ProjectMember.user_id == SysUser.id)
            .join(SysRole, SysRole.id == ProjectMember.role_id)
            .where(
                ProjectMember.project_id == project_id,
                SysUser.status == "ACTIVE",
                SysRole.status == "ACTIVE",
            )
            .order_by(SysUser.username)
        )
    ).all()
    # 只有具备处理权限的角色才能被自动承接或手动分派。
    role_permissions: dict[int, frozenset[str]] = {}
    allowed_roles: set[int] = set()
    for _username, _display_name, role_id, role_code, _role_name in rows:
        role_id = int(role_id)
        if role_id not in role_permissions:
            from agent_eval.core.project_scope import _role_permissions

            role_permissions[role_id] = await _role_permissions(db, role_id, str(role_code))
        if role_permissions[role_id] & {"task:triage", "execution:annotate"}:
            allowed_roles.add(role_id)
    return {
        str(username): {
            "display_name": str(display_name or username),
            "role_code": role_code,
            "role_name": role_name,
        }
        for username, display_name, role_id, role_code, role_name in rows
        if int(role_id) in allowed_roles
    }


def _resolve_owner_username(owner: str | None, members: dict[str, dict]) -> str | None:
    """用例负责人字段历史上是自由文本，优先按 username，再按显示名/“部门-姓名”后缀匹配。

    只有唯一命中时才自动承接；重名或歧义时留给人工分派，避免把用例派给错误的人。
    """
    if not owner:
        return None
    value = str(owner).strip()
    if value in members:
        return value

    def _unique(candidates: list[str]) -> str | None:
        return candidates[0] if len(candidates) == 1 else None

    exact = [username for username, info in members.items() if info["display_name"] == value]
    matched = _unique(exact)
    if matched:
        return matched
    tail = value.rsplit("-", 1)[-1].strip()
    if tail:
        suffix = [username for username, info in members.items() if info["display_name"] == tail]
        return _unique(suffix)
    return None


def _priority_for(status: str, score: float | None) -> str:
    if status == ExecutionStatus.ERROR.value:
        return "P0"
    if score is not None and score < 60:
        return "P1"
    return "P2"


def _due_at(
    finished_at: datetime | None, priority: str, *, base: datetime | None = None
) -> datetime:
    start = base or finished_at or now()
    return start + timedelta(hours=SLA_HOURS.get(priority, 24))


async def _ensure_triage_rows(
    db: AsyncSession, task: BatchTask, *, allow_write: bool = True
) -> None:
    """幂等补齐当前任务最新失败执行的 triage 记录。

    - 只读权限（``allow_write=False``）不触发任何写操作；
    - 使用 ``INSERT ... ON CONFLICT DO NOTHING``，并发请求不会互相报错；
    - 按 1000 条分批提交，避免一次 GET 持锁过久。
    """
    if not allow_write:
        return
    task_id = int(task.id)
    latest = _latest_exec_subquery(task_id)
    executions = (
        await db.execute(
            select(
                ExecutionRecord.id,
                ExecutionRecord.case_id,
                ExecutionRecord.status,
                ExecutionRecord.total_score,
                ExecutionRecord.manual_issue_type,
                ExecutionRecord.manual_root_cause,
                ExecutionRecord.manual_note,
                ExecutionRecord.finished_at,
            )
            .where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status.in_(TRIAGE_STATUSES),
                ExecutionRecord.id.in_(latest),
            )
            .order_by(ExecutionRecord.id)
        )
    ).all()
    if not executions:
        return
    existing = set(
        (
            await db.execute(
                select(CaseTriage.execution_id).where(CaseTriage.task_id == task_id)
            )
        ).scalars()
    )
    pending = [row for row in executions if row.id not in existing]
    if not pending:
        return
    case_ids = {int(row.case_id) for row in pending}
    case_rows = (
        await db.execute(
            select(TestCase.id, TestCase.owner).where(TestCase.id.in_(case_ids))
        )
    ).all()
    owners = {int(case_id): owner for case_id, owner in case_rows}
    members = await _active_members(db, task.project_id)
    timestamp = now()
    total_created = 0
    for start in range(0, len(pending), 1000):
        chunk = pending[start : start + 1000]
        values: list[dict] = []
        notes: dict[int, str] = {}
        for row in chunk:
            owner = owners.get(int(row.case_id))
            owner_username = _resolve_owner_username(owner, members)
            owner_available = bool(owner_username)
            issue_type = (
                row.manual_issue_type if row.manual_issue_type in VALID_ISSUE_TYPES else None
            )
            priority = _priority_for(str(row.status), row.total_score)
            values.append(
                {
                    "project_id": task.project_id,
                    "task_id": task_id,
                    "execution_id": int(row.id),
                    "case_id": int(row.case_id),
                    "stage": "IN_PROGRESS" if owner_available else "UNASSIGNED",
                    "assignee": owner_username if owner_available else None,
                    "case_owner": owner,
                    "assign_source": "OWNER" if owner_available else "NONE",
                    "auto_assigned": owner_available,
                    "priority": priority,
                    "issue_type": issue_type,
                    "root_cause": row.manual_root_cause,
                    "note": row.manual_note,
                    "due_at": _due_at(row.finished_at, priority),
                    "version": 1,
                    "created_by": "system",
                    "updated_by": "system",
                    "created_at": timestamp,
                    "updated_at": timestamp,
                }
            )
            notes[int(row.id)] = (
                f"按用例负责人 {owner_username} 自动承接"
                if owner_available
                else "用例负责人缺失或不可用，进入待分派"
            )
        inserted = (
            await db.execute(
                pg_insert(CaseTriage)
                .values(values)
                .on_conflict_do_nothing(index_elements=["execution_id"])
                .returning(
                    CaseTriage.id,
                    CaseTriage.execution_id,
                    CaseTriage.stage,
                )
            )
        ).all()
        for triage_id, execution_id, stage in inserted:
            db.add(
                CaseTriageEvent(
                    project_id=task.project_id,
                    triage_id=int(triage_id),
                    to_stage=stage,
                    action="CREATE",
                    actor="system",
                    note=notes.get(int(execution_id)),
                )
            )
        total_created += len(inserted)
        await db.flush()
        await db.commit()
    if total_created:
        write_audit(
            db,
            project_id=task.project_id,
            user=None,
            action="task.triage.materialize",
            resource="task",
            resource_id=task_id,
            detail={"created": total_created},
            actor_username="system",
        )
        await db.commit()


def _case_info_map(rows) -> dict[int, dict]:
    return {
        int(row.id): {
            "code": row.code,
            "name": row.name,
            "description": row.description,
            "tags": list(row.tags or []),
            "owner": row.owner,
        }
        for row in rows
    }


async def _case_info(db: AsyncSession, case_ids: set[int]) -> dict[int, dict]:
    if not case_ids:
        return {}
    rows = (
        await db.execute(
            select(
                TestCase.id,
                TestCase.code,
                TestCase.name,
                TestCase.description,
                TestCase.tags,
                TestCase.owner,
            ).where(TestCase.id.in_(case_ids))
        )
    ).all()
    return _case_info_map(rows)


def _item(
    execution: ExecutionRecord, triage: CaseTriage, case: dict, attempt_count: int = 1
) -> TriageItemOut:
    self_check_status = None
    if isinstance(execution.self_check, dict):
        status = execution.self_check.get("status")
        if status:
            self_check_status = str(status)
    return TriageItemOut(
        execution=CaseExecutionItem(
            id=execution.id,
            task_id=execution.task_id,
            case_id=execution.case_id,
            case_code=case.get("code"),
            case_name=case.get("name"),
            case_description=case.get("description"),
            case_tags=case.get("tags") or [],
            owner=case.get("owner"),
            source=execution.source,
            status=execution.status,
            attempt_no=execution.attempt_no,
            attempt_count=attempt_count,
            error_kind=execution.error_kind,
            pass_flag=execution.pass_flag,
            total_score=execution.total_score,
            case_version=execution.case_version,
            turns_used=execution.turns_used,
            latency_ms=execution.latency_ms,
            ttft_ms=execution.ttft_ms,
            started_at=execution.started_at,
            finished_at=execution.finished_at,
            self_check_status=self_check_status,
            manual_issue_type=execution.manual_issue_type,
            manual_root_cause=execution.manual_root_cause,
            marked_at=execution.marked_at,
        ),
        triage=TriageInfo.model_validate(triage),
    )


async def triage_summary(
    db: AsyncSession, task: BatchTask, *, allow_write: bool = True
) -> TriageSummaryOut:
    task_id = int(task.id)
    await _ensure_triage_rows(db, task, allow_write=allow_write)
    latest = _latest_exec_subquery(task_id)
    timestamp = now()
    rows = (
        await db.execute(
            select(
                CaseTriage.stage,
                func.count().label("total"),
                func.count().filter(CaseTriage.auto_assigned.is_(True)).label("auto_assigned"),
                func.count()
                .filter(
                    and_(
                        CaseTriage.stage.in_(OPEN_STAGES),
                        CaseTriage.due_at.is_not(None),
                        CaseTriage.due_at < timestamp,
                    )
                )
                .label("overdue"),
            )
            .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
            .where(
                CaseTriage.task_id == task_id,
                ExecutionRecord.status.in_(TRIAGE_STATUSES),
                CaseTriage.execution_id.in_(latest),
            )
            .group_by(CaseTriage.stage)
        )
    ).all()
    counts = TriageStageCounts()
    auto_assigned = 0
    overdue = 0
    total = 0
    for stage, count, auto, late in rows:
        total += int(count)
        auto_assigned += int(auto or 0)
        overdue += int(late or 0)
        key = str(stage).lower()
        if hasattr(counts, key):
            setattr(counts, key, int(count))
    closed = counts.done + counts.ignored
    return TriageSummaryOut(
        task_id=task_id,
        total=total,
        counts=counts,
        closed=closed,
        closure_rate=(closed / total) if total else 0.0,
        overdue=overdue,
        auto_assigned=auto_assigned,
        unassigned=counts.unassigned,
    )


async def triage_items(
    db: AsyncSession,
    task: BatchTask,
    *,
    scope: str = "actionable",
    stage: str | None = None,
    assignee: str | None = None,
    issue_type: str | None = None,
    issue_type_unset: bool = False,
    tag: str | None = None,
    tag_unset: bool = False,
    priority: str | None = None,
    keyword: str | None = None,
    mine: bool = False,
    actor_username: str | None = None,
    page: int = 1,
    page_size: int = 50,
    allow_write: bool = True,
) -> tuple[list[TriageItemOut], int]:
    task_id = int(task.id)
    await _ensure_triage_rows(db, task, allow_write=allow_write)
    latest = _latest_exec_subquery(task_id)
    conditions = [
        CaseTriage.task_id == task_id,
        ExecutionRecord.status.in_(TRIAGE_STATUSES),
        CaseTriage.execution_id.in_(latest),
    ]
    timestamp = now()
    if scope == "queue":
        conditions.append(
            and_(
                CaseTriage.stage.in_(OPEN_STAGES),
                or_(
                    CaseTriage.assignee.is_(None),
                    CaseTriage.due_at < timestamp,
                    CaseTriage.assignee == actor_username,
                ),
            )
        )
    elif scope != "actionable":
        conditions.append(CaseTriage.stage.in_(OPEN_STAGES))
    if stage:
        conditions.append(CaseTriage.stage == stage)
    if assignee == "unassigned":
        conditions.append(CaseTriage.assignee.is_(None))
    elif assignee:
        conditions.append(CaseTriage.assignee == assignee)
    if issue_type_unset:
        conditions.append(CaseTriage.issue_type.is_(None))
    elif issue_type:
        conditions.append(CaseTriage.issue_type == issue_type)
    if tag_unset:
        conditions.append(
            CaseTriage.case_id.in_(
                select(TestCase.id).where(
                    or_(
                        TestCase.tags.is_(None),
                        func.jsonb_array_length(cast(TestCase.tags, JSONB)) == 0,
                    )
                )
            )
        )
    elif tag:
        # 聚类的 tag 取首个标签，下钻时同样按首个标签精确匹配，保证数量一致。
        conditions.append(
            CaseTriage.case_id.in_(
                select(TestCase.id).where(
                    cast(TestCase.tags, JSONB)[0].astext == tag
                )
            )
        )
    if priority:
        conditions.append(CaseTriage.priority == priority)
    if mine and actor_username:
        conditions.append(CaseTriage.assignee == actor_username)
    if keyword:
        keyword_conditions = [
            clause
            for clause in (
                keyword_condition(
                    (TestCase.code, TestCase.name, TestCase.description, TestCase.owner),
                    keyword,
                ),
                json_array_keyword_condition(TestCase.tags, keyword),
            )
            if clause is not None
        ]
        if keyword_conditions:
            conditions.append(
                CaseTriage.case_id.in_(select(TestCase.id).where(or_(*keyword_conditions)))
            )
    total = (
        await db.execute(
            select(func.count())
            .select_from(CaseTriage)
            .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
            .where(*conditions)
        )
    ).scalar_one()
    stage_case = STAGE_ORDER
    priority_case = PRIORITY_ORDER
    order_by = [
        case(stage_case, value=CaseTriage.stage, else_=9),
        case(priority_case, value=CaseTriage.priority, else_=9),
        CaseTriage.due_at.asc().nulls_last(),
        CaseTriage.id.asc(),
    ]
    rows = (
        await db.execute(
            select(CaseTriage, ExecutionRecord)
            .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
            .where(*conditions)
            .order_by(*order_by)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    case_info = await _case_info(db, {int(triage.case_id) for triage, _ in rows})
    case_ids = {int(triage.case_id) for triage, _ in rows}
    attempt_counts: dict[int, int] = {}
    if case_ids:
        attempt_counts = {
            int(case_id): int(count)
            for case_id, count in (
                await db.execute(
                    select(ExecutionRecord.case_id, func.count())
                    .where(
                        ExecutionRecord.task_id == task_id,
                        ExecutionRecord.case_id.in_(case_ids),
                    )
                    .group_by(ExecutionRecord.case_id)
                )
            ).all()
        }
    items = [
        _item(
            execution,
            triage,
            case_info.get(int(triage.case_id), {}),
            attempt_counts.get(int(triage.case_id), 1),
        )
        for triage, execution in rows
    ]
    return items, int(total)


async def triage_assignees(
    db: AsyncSession, task: BatchTask, *, allow_write: bool = True
) -> list[TriageAssigneeOut]:
    task_id = int(task.id)
    project_id = int(task.project_id)
    await _ensure_triage_rows(db, task, allow_write=allow_write)
    members = await _active_members(db, project_id)
    timestamp = now()
    rows = (
        await db.execute(
            select(
                CaseTriage.assignee,
                CaseTriage.stage,
                func.count().label("total"),
                func.count()
                .filter(
                    and_(
                        CaseTriage.stage.in_(OPEN_STAGES),
                        CaseTriage.due_at.is_not(None),
                        CaseTriage.due_at < timestamp,
                    )
                )
                .label("overdue"),
            )
            .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
            .where(
                CaseTriage.task_id == task_id,
                CaseTriage.assignee.is_not(None),
                ExecutionRecord.status.in_(TRIAGE_STATUSES),
                CaseTriage.execution_id.in_(_latest_exec_subquery(task_id)),
            )
            .group_by(CaseTriage.assignee, CaseTriage.stage)
        )
    ).all()
    stats: dict[str, dict] = defaultdict(
        lambda: {
            "open": 0,
            "in_progress": 0,
            "pending_verify": 0,
            "done": 0,
            "ignored": 0,
            "overdue": 0,
            "total": 0,
        }
    )
    for assignee, stage, count, overdue in rows:
        if not assignee:
            continue
        bucket = stats[str(assignee)]
        bucket["total"] += int(count)
        bucket["overdue"] += int(overdue or 0)
        if stage in OPEN_STAGES:
            bucket["open"] += int(count)
        if stage == "IN_PROGRESS":
            bucket["in_progress"] += int(count)
        elif stage == "PENDING_VERIFY":
            bucket["pending_verify"] += int(count)
        elif stage == "DONE":
            bucket["done"] += int(count)
        elif stage == "IGNORED":
            bucket["ignored"] += int(count)
    result = []
    for username, member in members.items():
        bucket = stats.get(username, {})
        result.append(
            TriageAssigneeOut(
                username=username,
                display_name=member["display_name"],
                role_code=member.get("role_code"),
                role_name=member.get("role_name"),
                available=True,
                open=int(bucket.get("open", 0)),
                in_progress=int(bucket.get("in_progress", 0)),
                pending_verify=int(bucket.get("pending_verify", 0)),
                done=int(bucket.get("done", 0)),
                ignored=int(bucket.get("ignored", 0)),
                overdue=int(bucket.get("overdue", 0)),
                total=int(bucket.get("total", 0)),
            )
        )
    ghost_names = sorted(set(stats) - set(members))
    if ghost_names:
        ghost_profiles = {
            str(username): display_name
            for username, display_name in (
                await db.execute(
                    select(SysUser.username, SysUser.display_name).where(
                        SysUser.username.in_(ghost_names)
                    )
                )
            ).all()
        }
        for username in ghost_names:
            bucket = stats[username]
            result.append(
                TriageAssigneeOut(
                    username=username,
                    display_name=ghost_profiles.get(username) or username,
                    available=False,
                    open=int(bucket.get("open", 0)),
                    in_progress=int(bucket.get("in_progress", 0)),
                    pending_verify=int(bucket.get("pending_verify", 0)),
                    done=int(bucket.get("done", 0)),
                    ignored=int(bucket.get("ignored", 0)),
                    overdue=int(bucket.get("overdue", 0)),
                    total=int(bucket.get("total", 0)),
                )
            )
    result.sort(key=lambda item: (-item.open, not item.available, item.username))
    return result


async def triage_events(
    db: AsyncSession, task: BatchTask, execution_id: int, *, allow_write: bool = True
) -> list[TriageEventOut]:
    await _ensure_triage_rows(db, task, allow_write=allow_write)
    triage = (
        await db.execute(
            select(CaseTriage).where(
                CaseTriage.task_id == task.id,
                CaseTriage.execution_id == execution_id,
            )
        )
    ).scalar_one_or_none()
    if triage is None:
        raise NotFoundError("处理记录不存在")
    rows = (
        await db.execute(
            select(CaseTriageEvent)
            .where(CaseTriageEvent.triage_id == triage.id)
            .order_by(CaseTriageEvent.created_at.asc(), CaseTriageEvent.id.asc())
            .limit(200)
        )
    ).scalars().all()
    return [TriageEventOut.model_validate(row) for row in rows]


async def _add_event(
    db: AsyncSession,
    triage: CaseTriage,
    *,
    actor: str,
    action: str,
    from_stage: str | None,
    to_stage: str | None,
    note: str | None = None,
) -> None:
    db.add(
        CaseTriageEvent(
            project_id=triage.project_id,
            triage_id=triage.id,
            from_stage=from_stage,
            to_stage=to_stage,
            action=action,
            actor=actor,
            note=note,
        )
    )


async def _load_triage(
    db: AsyncSession, task: BatchTask, execution_id: int, *, lock: bool = False
) -> tuple[CaseTriage, ExecutionRecord]:
    task_id = int(task.id)
    stmt = (
        select(CaseTriage, ExecutionRecord)
        .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
        .where(
            CaseTriage.task_id == task_id,
            CaseTriage.execution_id == execution_id,
            ExecutionRecord.status.in_(TRIAGE_STATUSES),
            CaseTriage.execution_id.in_(_latest_exec_subquery(task_id)),
        )
    )
    if lock:
        stmt = stmt.with_for_update(of=CaseTriage)
    row = (await db.execute(stmt)).first()
    if row is None:
        await _ensure_triage_rows(db, task)
        row = (await db.execute(stmt)).first()
    if row is None:
        raise NotFoundError("处理记录不存在或该执行已不是最新失败结果")
    return row[0], row[1]


def _validate_issue_type(value: str | None) -> str | None:
    if value in (None, ""):
        return None
    normalized = value.strip().upper()
    if normalized not in VALID_ISSUE_TYPES:
        raise ValidationError("问题归属不合法")
    return normalized


async def update_triage(
    db: AsyncSession,
    task: BatchTask,
    execution_id: int,
    payload: TriageUpdateIn,
    user: CurrentUser,
) -> TriageItemOut:
    project_id = int(task.project_id)
    task_id = int(task.id)
    triage, execution = await _load_triage(db, task, execution_id, lock=True)
    if payload.version != triage.version:
        raise ConflictError("处理记录已被其他用户更新，请刷新后重试")
    members = await _active_members(db, project_id)
    owner_username = _resolve_owner_username(triage.case_owner, members)
    from_stage = triage.stage
    changed_fields = payload.model_fields_set
    assignee_cleared = "assignee" in changed_fields and not payload.assignee
    if "assignee" in changed_fields:
        new_assignee = payload.assignee or None
        # 允许保留已离开项目成员的历史处理人；只有改派给新的非成员才拒绝。
        if new_assignee and new_assignee != triage.assignee and new_assignee not in members:
            raise ValidationError("处理人不是当前项目的有效成员")
        triage.assignee = new_assignee
        triage.assign_source = (
            "OWNER"
            if new_assignee and new_assignee == owner_username
            else "MANUAL" if new_assignee else "NONE"
        )
        triage.auto_assigned = bool(new_assignee and new_assignee == owner_username)
        if new_assignee and triage.stage == "UNASSIGNED" and "stage" not in changed_fields:
            triage.stage = "IN_PROGRESS"
            triage.closed_at = None
    if "priority" in changed_fields and payload.priority:
        triage.priority = payload.priority
        triage.due_at = _due_at(None, payload.priority, base=now())
    if "issue_type" in changed_fields:
        triage.issue_type = _validate_issue_type(payload.issue_type)
    if "root_cause" in changed_fields:
        triage.root_cause = (payload.root_cause or "").strip() or None
    if "note" in changed_fields:
        triage.note = payload.note
    if payload.stage:
        triage.stage = payload.stage
    if triage.stage == "UNASSIGNED":
        if "stage" in changed_fields or assignee_cleared:
            triage.assignee = None
            triage.assign_source = "NONE"
            triage.auto_assigned = False
    elif triage.stage in ("IN_PROGRESS", "PENDING_VERIFY") and not triage.assignee:
        if assignee_cleared:
            triage.stage = "UNASSIGNED"
            triage.assign_source = "NONE"
            triage.auto_assigned = False
        else:
            triage.assignee = user.username
            triage.assign_source = "MANUAL"
            triage.auto_assigned = False
    if triage.stage == "DONE" and not triage.issue_type:
        raise ValidationError("关闭前必须填写问题归属")
    if triage.stage in ("DONE", "IGNORED"):
        if triage.closed_at is None:
            triage.closed_at = now()
    else:
        triage.closed_at = None
    triage.updated_by = user.username
    triage.version += 1
    if "issue_type" in changed_fields or "root_cause" in changed_fields or "note" in changed_fields:
        execution.manual_issue_type = triage.issue_type
        execution.manual_root_cause = triage.root_cause
        execution.manual_note = triage.note
        if triage.issue_type or triage.root_cause or triage.note:
            execution.marked_by = user.username
            execution.marked_at = now()
        else:
            execution.marked_by = None
            execution.marked_at = None
    action = "UPDATE"
    if from_stage != triage.stage:
        action = {
            "UNASSIGNED": "REOPEN",
            "IN_PROGRESS": "START",
            "PENDING_VERIFY": "SUBMIT",
            "DONE": "CLOSE",
            "IGNORED": "IGNORE",
        }.get(triage.stage, "UPDATE")
    await _add_event(
        db,
        triage,
        actor=user.username,
        action=action,
        from_stage=from_stage,
        to_stage=triage.stage,
        note=payload.note,
    )
    write_audit(
        db,
        project_id=project_id,
        user=user,
        action="task.triage.update",
        resource="execution",
        resource_id=execution_id,
        detail={"stage": triage.stage, "assignee": triage.assignee},
    )
    await db.commit()
    await event_bus.publish_execution(
        execution_id,
        {
            "type": "annotation",
            "execution_id": execution_id,
            "task_id": task_id,
            "manual_issue_type": execution.manual_issue_type,
        },
        project_id,
    )
    await event_bus.publish(
        task_id,
        {
            "type": "execution_annotation",
            "task_id": task_id,
            "execution_id": execution_id,
        },
        project_id,
    )
    case_info = await _case_info(db, {int(execution.case_id)})
    await db.refresh(triage)
    await db.refresh(execution)
    return _item(execution, triage, case_info.get(int(execution.case_id), {}))


async def bulk_triage(
    db: AsyncSession,
    task: BatchTask,
    payload: TriageBulkIn,
    user: CurrentUser,
) -> TriageBulkOut:
    task_id = int(task.id)
    project_id = int(task.project_id)
    await _ensure_triage_rows(db, task)
    rows = (
        await db.execute(
            select(CaseTriage, ExecutionRecord)
            .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
            .where(
                CaseTriage.task_id == task_id,
                CaseTriage.execution_id.in_(payload.execution_ids),
                CaseTriage.stage.in_(OPEN_STAGES),
                ExecutionRecord.status.in_(TRIAGE_STATUSES),
                CaseTriage.execution_id.in_(_latest_exec_subquery(task_id)),
            )
            .order_by(CaseTriage.id)
            .with_for_update(of=CaseTriage)
        )
    ).all()
    if not rows:
        return TriageBulkOut(
            updated=0,
            skipped=len(set(payload.execution_ids)),
            message="没有可处理的未关闭用例",
        )
    members = await _active_members(db, project_id)
    if payload.assignee and payload.assignee not in members:
        raise ValidationError("处理人不是当前项目的有效成员")
    if payload.action == "close" and not payload.issue_type:
        raise ValidationError("关闭前必须填写问题归属")
    issue_type = _validate_issue_type(payload.issue_type) if payload.issue_type else None
    target_ids = {int(triage.execution_id) for triage, _ in rows}
    skipped = len(set(payload.execution_ids) - target_ids)
    if payload.action == "assign":
        if payload.strategy == "BALANCE":
            load = {username: 0 for username in members}
            current = (
                await db.execute(
                    select(CaseTriage.assignee, func.count())
                    .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
                    .where(
                        CaseTriage.task_id == task_id,
                        CaseTriage.stage.in_(OPEN_STAGES),
                        CaseTriage.assignee.is_not(None),
                        ExecutionRecord.status.in_(TRIAGE_STATUSES),
                        CaseTriage.execution_id.in_(_latest_exec_subquery(task_id)),
                    )
                    .group_by(CaseTriage.assignee)
                )
            ).all()
            for username, count in current:
                if username in load:
                    load[str(username)] = int(count)
            candidates = sorted(members, key=lambda username: (load.get(username, 0), username))
            if not candidates:
                raise ValidationError("当前项目没有可分配成员")
            targets = []
            for _row in rows:
                target = min(candidates, key=lambda username: (load[username], username))
                targets.append(target)
                load[target] += 1
        else:
            if not payload.assignee:
                raise ValidationError("请选择处理人")
            targets = [payload.assignee] * len(rows)
    else:
        targets = []
    updated = 0
    for index, (triage, execution) in enumerate(rows):
        from_stage = triage.stage
        owner_username = _resolve_owner_username(triage.case_owner, members)
        if payload.action == "assign":
            triage.assignee = targets[index]
            is_owner = bool(triage.assignee and triage.assignee == owner_username)
            triage.assign_source = (
                "OWNER"
                if is_owner
                else "BALANCE" if payload.strategy == "BALANCE" else "MANUAL"
            )
            triage.auto_assigned = is_owner
            if triage.stage == "UNASSIGNED":
                triage.stage = "IN_PROGRESS"
        elif payload.action == "progress":
            triage.stage = "IN_PROGRESS"
            triage.assignee = triage.assignee or user.username
            triage.assign_source = triage.assign_source if triage.assignee != user.username else "MANUAL"
            triage.auto_assigned = False
        elif payload.action == "verify":
            triage.stage = "PENDING_VERIFY"
            triage.assignee = triage.assignee or user.username
            triage.auto_assigned = False
        elif payload.action == "close":
            triage.stage = "DONE"
            triage.issue_type = issue_type
            triage.assignee = triage.assignee or user.username
            triage.closed_at = now()
        elif payload.action == "skip":
            triage.stage = "IGNORED"
            triage.closed_at = now()
        if triage.stage in ("DONE", "IGNORED"):
            triage.closed_at = triage.closed_at or now()
        else:
            triage.closed_at = None
        if issue_type:
            triage.issue_type = issue_type
        if payload.note:
            triage.note = payload.note
        triage.updated_by = user.username
        triage.version += 1
        if issue_type or payload.note:
            execution.manual_issue_type = triage.issue_type
            execution.manual_root_cause = triage.root_cause
            execution.manual_note = triage.note
            if triage.issue_type or triage.root_cause or triage.note:
                execution.marked_by = user.username
                execution.marked_at = now()
            else:
                execution.marked_by = None
                execution.marked_at = None
        await _add_event(
            db,
            triage,
            actor=user.username,
            action=payload.action.upper(),
            from_stage=from_stage,
            to_stage=triage.stage,
            note=payload.note,
        )
        updated += 1
    write_audit(
        db,
        project_id=project_id,
        user=user,
        action=f"task.triage.bulk_{payload.action}",
        resource="task",
        resource_id=task_id,
        detail={"updated": updated, "skipped": skipped},
    )
    await db.commit()
    await event_bus.publish(
        task_id,
        {
            "type": "triage_bulk",
            "task_id": task_id,
            "action": payload.action,
            "updated": updated,
        },
        project_id,
    )
    return TriageBulkOut(
        updated=updated,
        skipped=skipped,
        message=f"已更新 {updated} 条" + (f"，跳过 {skipped} 条" if skipped else ""),
    )


async def triage_clusters(
    db: AsyncSession, task: BatchTask, *, allow_write: bool = True
) -> list[TriageClusterOut]:
    task_id = int(task.id)
    await _ensure_triage_rows(db, task, allow_write=allow_write)
    latest = _latest_exec_subquery(task_id)
    rows = (
        await db.execute(
            select(CaseTriage, TestCase.tags)
            .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
            .join(TestCase, TestCase.id == CaseTriage.case_id)
            .where(
                CaseTriage.task_id == task_id,
                ExecutionRecord.status.in_(TRIAGE_STATUSES),
                CaseTriage.execution_id.in_(latest),
            )
        )
    ).all()
    timestamp = now()
    groups: dict[tuple[str, str | None], dict] = {}
    for triage, tags in rows:
        issue = triage.issue_type or ""
        tag = (list(tags or []) or [None])[0]
        key = (issue, str(tag) if tag else None)
        group = groups.setdefault(
            key,
            {
                "issue_type": triage.issue_type,
                "tag": str(tag) if tag else None,
                "total": 0,
                "open": 0,
                "closed": 0,
                "unassigned": 0,
                "overdue": 0,
                "owners": set(),
            },
        )
        group["total"] += 1
        if triage.stage in OPEN_STAGES:
            group["open"] += 1
            if not triage.assignee:
                group["unassigned"] += 1
            if triage.due_at and triage.due_at < timestamp:
                group["overdue"] += 1
        else:
            group["closed"] += 1
        if triage.assignee:
            group["owners"].add(triage.assignee)
    result = [
        TriageClusterOut(
            key=f"{issue}|{tag or ''}",
            issue_type=group["issue_type"],
            tag=group["tag"],
            total=group["total"],
            open=group["open"],
            closed=group["closed"],
            unassigned=group["unassigned"],
            overdue=group["overdue"],
            owners=sorted(group["owners"]),
        )
        for (issue, tag), group in groups.items()
    ]
    result.sort(key=lambda item: (-item.total, item.key))
    return result
