"""批量任务处理视图服务。

约定：
- 只为**每个用例最近一次执行**的失败/异常结果建立处理记录；
- 建立记录时优先用用例负责人自动承接，负责人不可用才进入待分派；
- 关闭前必须填写问题归属；
- 所有写操作记录时间线与审计日志。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, case, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from agent_eval.core.audit import write_audit
from agent_eval.core.context import CurrentUser
from agent_eval.core.event_bus import event_bus
from agent_eval.core.exceptions import ConflictError, NotFoundError, ValidationError
from agent_eval.core.schedule_time import normalize_local
from agent_eval.core.search import (
    json_array_keyword_condition,
    keyword_condition,
    split_keywords,
)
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
#: R2-A49：与 BatchFailure 一致的时间窗（按 execution.finished_at 归窗）。
_RANGE_DELTAS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}


def _stable_triage_timestamp(execution: Any) -> datetime:
    """R2-A39：虚拟只读视图与物化记录共用的稳定派生时间。

    物化写入与只读派生都取 ``finished_at``（兜底 ``started_at``），避免只读
    ``updated_at`` 随每次 GET 的 ``now()`` 漂移，也消除 viewer / admin 时间线差异。
    """
    return execution.finished_at or execution.started_at


def _resolve_time_window(
    range_key: str | None,
    since: datetime | None,
    until: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    """解析 range/since/until；显式 since/until 优先于 range 推导的边界。"""
    if range_key:
        delta = _RANGE_DELTAS.get(range_key)
        if delta is not None:
            if until is None:
                until = now()
            if since is None:
                since = until - delta
    return since, until


def _resolve_write_scope(
    payload: TriageUpdateIn | TriageBulkIn,
) -> tuple[int | None, datetime | None, datetime | None]:
    """R-02：解析写操作的作用域（环境 + 时间窗），与读路径使用同一口径。"""
    since, until = _resolve_time_window(
        payload.range_key,
        normalize_local(payload.since),
        normalize_local(payload.until),
    )
    return payload.environment_id, since, until


def _execution_in_time_window(
    execution: Any, since: datetime | None, until: datetime | None
) -> bool:
    if since is None and until is None:
        return True
    finished_at = getattr(execution, "finished_at", None)
    if finished_at is None:
        return False
    if since is not None and finished_at < since:
        return False
    return not (until is not None and finished_at > until)


def _latest_exec_subquery(
    task_id: int,
    *,
    environment_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    failure_only: bool = False,
):
    """按筛选范围求每个用例最新一次终态执行（R4-A09 / R5-A16）。

    R4-A09：环境（含 ``0``=UNBOUND）与时间窗必须与 BatchFailure 同口径下推到
    子查询内部，先过滤再按 case 取 max(id)，避免同一用例跨环境重试时先取全局
    最新再外层过滤导致漏用例/与 BatchFailure 聚类不一致。
    R5-A16：带时间窗（BatchFailure 下钻口径）时 ``failure_only=True``，候选状态
    收敛为 ``TRIAGE_STATUSES``，即使同环境后续 PASS/ABORTED 也保留最新失败执行；
    默认无时间窗队列保持 ``FINISHED_STATUSES`` 以隐藏已修复 PASS 用例。
    """
    statuses = TRIAGE_STATUSES if failure_only else FINISHED_STATUSES
    conditions = [
        ExecutionRecord.task_id == task_id,
        ExecutionRecord.status.in_(statuses),
    ]
    if environment_id is not None:
        if int(environment_id) == 0:
            conditions.append(ExecutionRecord.environment_id.is_(None))
        else:
            conditions.append(ExecutionRecord.environment_id == int(environment_id))
    if since is not None or until is not None:
        conditions.append(ExecutionRecord.finished_at.is_not(None))
        if since is not None:
            conditions.append(ExecutionRecord.finished_at >= since)
        if until is not None:
            conditions.append(ExecutionRecord.finished_at <= until)
    return (
        select(func.max(ExecutionRecord.id))
        .where(*conditions)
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


@dataclass
class _VirtualTriage:
    """只读角色动态派生的 triage 视图对象（不落库，字段口径与物化记录一致）。"""

    id: int
    task_id: int
    execution_id: int
    case_id: int
    stage: str
    assignee: str | None
    case_owner: str | None
    assign_source: str
    auto_assigned: bool
    priority: str
    issue_type: str | None
    root_cause: str | None
    note: str | None
    due_at: datetime | None
    closed_at: datetime | None
    version: int
    updated_at: datetime
    initial_note: str | None = None


@dataclass
class _TriageEntry:
    execution: Any
    triage: Any
    case: dict[str, Any]
    is_virtual: bool = False


def _derive_initial_triage(
    task: BatchTask,
    execution: Any,
    owner: str | None,
    members: dict[str, dict],
    timestamp: datetime,
) -> tuple[dict[str, Any], str]:
    owner_username = _resolve_owner_username(owner, members)
    owner_available = bool(owner_username)
    issue_type = (
        execution.manual_issue_type
        if execution.manual_issue_type in VALID_ISSUE_TYPES
        else None
    )
    priority = _priority_for(str(execution.status), execution.total_score)
    values = {
        "project_id": int(task.project_id),
        "task_id": int(task.id),
        "execution_id": int(execution.id),
        "case_id": int(execution.case_id),
        "stage": "IN_PROGRESS" if owner_available else "UNASSIGNED",
        "assignee": owner_username if owner_available else None,
        "case_owner": owner,
        "assign_source": "OWNER" if owner_available else "NONE",
        "auto_assigned": owner_available,
        "priority": priority,
        "issue_type": issue_type,
        "root_cause": execution.manual_root_cause,
        "note": execution.manual_note,
        "due_at": _due_at(execution.finished_at, priority, base=timestamp)
        if execution.finished_at is None
        else _due_at(execution.finished_at, priority),
        "version": 1,
        "created_by": "system",
        "updated_by": "system",
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    note = (
        f"按用例负责人 {owner_username} 自动承接"
        if owner_available
        else "用例负责人缺失或不可用，进入待分派"
    )
    return values, note


def _build_virtual_triage(
    task: BatchTask,
    execution: Any,
    owner: str | None,
    members: dict[str, dict],
    timestamp: datetime,
) -> _VirtualTriage:
    values, note = _derive_initial_triage(
        task, execution, owner, members, timestamp
    )
    return _VirtualTriage(
        id=-int(execution.id),
        task_id=int(task.id),
        execution_id=int(execution.id),
        case_id=int(execution.case_id),
        stage=str(values["stage"]),
        assignee=values["assignee"],
        case_owner=values["case_owner"],
        assign_source=str(values["assign_source"]),
        auto_assigned=bool(values["auto_assigned"]),
        priority=str(values["priority"]),
        issue_type=values["issue_type"],
        root_cause=values["root_cause"],
        note=values["note"],
        due_at=values["due_at"],
        closed_at=None,
        version=1,
        updated_at=timestamp,
        initial_note=note,
    )


async def _ensure_triage_rows(
    db: AsyncSession,
    task: BatchTask,
    *,
    allow_write: bool = True,
    since: datetime | None = None,
    until: datetime | None = None,
    environment_id: int | None = None,
    failure_only: bool = False,
    execution_ids: set[int] | None = None,
) -> None:
    """幂等补齐当前任务最新失败执行的 triage 记录。

    - 只读权限（``allow_write=False``）不触发任何写操作；
    - 使用 ``INSERT ... ON CONFLICT DO NOTHING``，并发请求不会互相报错；
    - 按 1000 条分批提交，避免一次 GET 持锁过久。
    """
    if not allow_write:
        return
    task_id = int(task.id)
    latest = _latest_exec_subquery(
        task_id,
        environment_id=environment_id,
        since=since,
        until=until,
        failure_only=failure_only,
    )
    stmt = (
        select(
            ExecutionRecord.id,
            ExecutionRecord.case_id,
            ExecutionRecord.status,
            ExecutionRecord.total_score,
            ExecutionRecord.manual_issue_type,
            ExecutionRecord.manual_root_cause,
            ExecutionRecord.manual_note,
            ExecutionRecord.started_at,
            ExecutionRecord.finished_at,
        )
        .where(
            ExecutionRecord.task_id == task_id,
            ExecutionRecord.status.in_(TRIAGE_STATUSES),
            ExecutionRecord.id.in_(latest),
        )
        .order_by(ExecutionRecord.id)
    )
    if execution_ids is not None:
        stmt = stmt.where(ExecutionRecord.id.in_(execution_ids))
    if since is not None:
        stmt = stmt.where(
            ExecutionRecord.finished_at.is_not(None),
            ExecutionRecord.finished_at >= since,
        )
    if until is not None:
        stmt = stmt.where(
            ExecutionRecord.finished_at.is_not(None),
            ExecutionRecord.finished_at <= until,
        )
    executions = (await db.execute(stmt)).all()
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
    total_created = 0
    for start in range(0, len(pending), 1000):
        chunk = pending[start : start + 1000]
        values: list[dict] = []
        notes: dict[int, str] = {}
        created_times: dict[int, datetime] = {}
        for row in chunk:
            owner = owners.get(int(row.case_id))
            row_timestamp = _stable_triage_timestamp(row)
            row_values, note = _derive_initial_triage(
                task, row, owner, members, row_timestamp
            )
            values.append(row_values)
            notes[int(row.id)] = note
            created_times[int(row.id)] = row_timestamp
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
                    created_at=created_times.get(int(execution_id)),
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


def _case_dict(row: Any) -> dict[str, Any]:
    return {
        "code": row.code,
        "name": row.name,
        "description": row.description,
        "tags": list(row.tags or []),
        "owner": row.owner,
    }


# --------------------------------------------------------------------------- #
# A3-07：Triage 查询/统计 SQL 下推（与虚拟只读派生口径 100% 等价）
# --------------------------------------------------------------------------- #
@dataclass
class _TriageSQLExpressions:
    """过滤/排序/聚合共用的 Triage 有效字段 SQL 表达式。"""

    stage: Any
    assignee: Any
    auto_assigned: Any
    priority: Any
    due_at: Any
    issue_type: Any
    triage_root_cause: Any
    triage_note: Any
    first_tag: Any
    error_kind: Any
    error_code: Any


def _sql_trimmed(expr: Any) -> Any:
    """等价 Python ``str(value or \"\").strip()``。"""
    return func.regexp_replace(
        func.coalesce(expr, ""),
        r"^\s+|\s+$",
        "",
        "g",
    )


def _sql_norm_upper(expr: Any) -> Any:
    """等价 Python ``str(value or \"\").strip().upper()``。"""
    return func.upper(_sql_trimmed(expr))


def _resolve_owner_username_sql(members: dict[str, dict]) -> Any:
    """把 ``_resolve_owner_username`` 的负责人解析规则下推为 SQL CASE。"""
    owner_value = _sql_trimmed(TestCase.owner)
    whens: list[tuple[Any, str]] = []
    # 1) 直接命中 username 优先。
    for username in members:
        whens.append((owner_value == username, username))
    display_counts: dict[str, list[str]] = {}
    for username, info in members.items():
        display_counts.setdefault(str(info.get("display_name") or ""), []).append(username)
    unique_display = {
        display: usernames[0]
        for display, usernames in display_counts.items()
        if len(usernames) == 1
    }
    # 2) 唯一 display_name 精确匹配。
    for display, username in unique_display.items():
        if display:
            whens.append((owner_value == display, username))
    # 3) 去掉最后一个 '-' 前缀后的唯一 display_name 尾段匹配。
    tail_expr = _sql_trimmed(func.regexp_replace(owner_value, r"^.*-", ""))
    for display, username in unique_display.items():
        if display:
            whens.append(
                (and_(tail_expr != "", tail_expr == display), username)
            )
    if not whens:
        return cast(literal(None), String)
    return case(*whens, else_=cast(literal(None), String))


def _build_triage_expressions(
    members: dict[str, dict], timestamp: datetime
) -> _TriageSQLExpressions:
    """构造物化 CaseTriage 与只读虚拟默认值的统一有效字段表达式。"""
    triage_exists = CaseTriage.id.is_not(None)
    owner_username = _resolve_owner_username_sql(members)
    virtual_priority = case(
        (ExecutionRecord.status == ExecutionStatus.ERROR.value, "P0"),
        (
            and_(
                ExecutionRecord.total_score.is_not(None),
                ExecutionRecord.total_score < 60,
            ),
            "P1",
        ),
        else_="P2",
    )
    virtual_hours = case(
        (ExecutionRecord.status == ExecutionStatus.ERROR.value, 8),
        (
            and_(
                ExecutionRecord.total_score.is_not(None),
                ExecutionRecord.total_score < 60,
            ),
            24,
        ),
        else_=72,
    )
    virtual_due_at = func.coalesce(
        ExecutionRecord.finished_at, ExecutionRecord.started_at, timestamp
    ) + func.make_interval(0, 0, 0, 0, virtual_hours)
    virtual_stage = case(
        (owner_username.is_not(None), "IN_PROGRESS"), else_="UNASSIGNED"
    )
    stage = case((triage_exists, CaseTriage.stage), else_=virtual_stage)
    assignee = case((triage_exists, CaseTriage.assignee), else_=owner_username)
    auto_assigned = case(
        (triage_exists, CaseTriage.auto_assigned),
        else_=owner_username.is_not(None),
    )
    priority = case((triage_exists, CaseTriage.priority), else_=virtual_priority)
    due_at = case((triage_exists, CaseTriage.due_at), else_=virtual_due_at)
    triage_root_cause = case(
        (
            and_(
                ExecutionRecord.manual_root_cause.is_not(None),
                _sql_trimmed(ExecutionRecord.manual_root_cause) != "",
            ),
            ExecutionRecord.manual_root_cause,
        ),
        else_=CaseTriage.root_cause,
    )
    triage_note = case(
        (
            and_(
                ExecutionRecord.manual_note.is_not(None),
                _sql_trimmed(ExecutionRecord.manual_note) != "",
            ),
            ExecutionRecord.manual_note,
        ),
        else_=CaseTriage.note,
    )
    manual_issue_raw = case(
        (
            and_(
                ExecutionRecord.manual_issue_type.is_not(None),
                _sql_trimmed(ExecutionRecord.manual_issue_type) != "",
            ),
            ExecutionRecord.manual_issue_type,
        ),
        (
            and_(
                triage_exists,
                CaseTriage.issue_type.is_not(None),
                _sql_trimmed(CaseTriage.issue_type) != "",
            ),
            CaseTriage.issue_type,
        ),
        else_=literal(""),
    )
    issue_type = _sql_norm_upper(manual_issue_raw)
    tags_json = cast(TestCase.tags, JSONB)
    safe_tags = case(
        (func.jsonb_typeof(tags_json) == "array", tags_json),
        else_=cast(literal("[]"), JSONB),
    )
    first_tag = func.nullif(
        _sql_trimmed(func.jsonb_extract_path_text(safe_tags, "0")), ""
    )
    error_kind = _sql_norm_upper(ExecutionRecord.error_kind)
    error_code_raw = case(
        (
            and_(
                ExecutionRecord.error_kind.is_not(None),
                _sql_trimmed(ExecutionRecord.error_kind) != "",
            ),
            ExecutionRecord.error_kind,
        ),
        (
            and_(
                ExecutionRecord.status.is_not(None),
                _sql_trimmed(ExecutionRecord.status) != "",
            ),
            ExecutionRecord.status,
        ),
        else_=literal(""),
    )
    error_code = _sql_norm_upper(error_code_raw)
    return _TriageSQLExpressions(
        stage=stage,
        assignee=assignee,
        auto_assigned=auto_assigned,
        priority=priority,
        due_at=due_at,
        issue_type=issue_type,
        triage_root_cause=triage_root_cause,
        triage_note=triage_note,
        first_tag=first_tag,
        error_kind=error_kind,
        error_code=error_code,
    )


def _triage_joined(stmt: Any) -> Any:
    return (
        stmt.select_from(ExecutionRecord)
        .outerjoin(CaseTriage, CaseTriage.execution_id == ExecutionRecord.id)
        .join(TestCase, TestCase.id == ExecutionRecord.case_id)
    )


def _triage_exec_conditions(
    task_id: int,
    *,
    since: datetime | None,
    until: datetime | None,
    environment_id: int | None,
) -> list[Any]:
    has_time_window = since is not None or until is not None
    conditions = [
        ExecutionRecord.task_id == task_id,
        ExecutionRecord.status.in_(TRIAGE_STATUSES),
        ExecutionRecord.id.in_(
            _latest_exec_subquery(
                task_id,
                environment_id=environment_id,
                since=since,
                until=until,
                failure_only=has_time_window,
            )
        ),
    ]
    if environment_id is not None:
        if int(environment_id) == 0:
            conditions.append(ExecutionRecord.environment_id.is_(None))
        else:
            conditions.append(
                ExecutionRecord.environment_id == int(environment_id)
            )
    return conditions


def _triage_filter_conditions(
    task: BatchTask,
    exprs: _TriageSQLExpressions,
    *,
    scope: str,
    stage: str | None,
    assignee: str | None,
    issue_type: str | None,
    issue_type_unset: bool,
    tag: str | None,
    tag_unset: bool,
    priority: str | None,
    keyword: str | None,
    error_code: str | None,
    error_kind: str | None,
    mine: bool,
    actor_username: str | None,
) -> list[Any]:
    conditions: list[Any] = []
    # actionable（默认）= 全部需处理项（含已关闭）；其他 scope = 仅未关闭。
    if scope != "actionable":
        conditions.append(exprs.stage.in_(OPEN_STAGES))
    if stage:
        conditions.append(exprs.stage == stage)
    if assignee == "unassigned":
        conditions.append(exprs.assignee.is_(None))
    elif assignee:
        conditions.append(exprs.assignee == assignee)
    wanted_issue = issue_type.strip().upper() if issue_type else None
    if issue_type_unset:
        conditions.append(exprs.issue_type.in_(("", "UNKNOWN")))
    elif wanted_issue:
        if wanted_issue == "UNKNOWN":
            conditions.append(exprs.issue_type.in_(("", "UNKNOWN")))
        else:
            conditions.append(exprs.issue_type == wanted_issue)
    if tag_unset:
        conditions.append(exprs.first_tag.is_(None))
    elif tag:
        conditions.append(exprs.first_tag == tag)
    if priority:
        conditions.append(exprs.priority == priority)
    if mine and actor_username:
        conditions.append(exprs.assignee == actor_username)
    if keyword:
        columns: list[Any] = [
            ExecutionRecord.error_kind,
            ExecutionRecord.error_message,
            ExecutionRecord.manual_issue_type,
            ExecutionRecord.manual_root_cause,
            ExecutionRecord.manual_note,
            exprs.triage_root_cause,
            exprs.triage_note,
            TestCase.code,
            TestCase.name,
            TestCase.description,
            TestCase.owner,
        ]
        for value in (task.code, task.name):
            if value is not None and str(value) != "":
                columns.append(literal(str(value)))
        keyword_cond = keyword_condition(columns, keyword)
        if keyword_cond is not None:
            tag_cond = json_array_keyword_condition(TestCase.tags, keyword)
            conditions.append(
                or_(keyword_cond, tag_cond) if tag_cond is not None else keyword_cond
            )
    wanted_error_kind = error_kind.strip().upper() if error_kind else None
    if wanted_error_kind:
        conditions.append(exprs.error_kind == wanted_error_kind)
    wanted_error_code = error_code.strip().upper() if error_code else None
    if wanted_error_code:
        conditions.append(exprs.error_code == wanted_error_code)
    return conditions


def _triage_order_by(exprs: _TriageSQLExpressions) -> list[Any]:
    stage_order = case(
        *[(exprs.stage == key, value) for key, value in STAGE_ORDER.items()],
        else_=9,
    )
    priority_order = case(
        *[(exprs.priority == key, value) for key, value in PRIORITY_ORDER.items()],
        else_=9,
    )
    due_flag = case((exprs.due_at.is_not(None), 0), else_=1)
    tie = func.coalesce(CaseTriage.id, ExecutionRecord.id)
    return [
        stage_order.asc(),
        priority_order.asc(),
        due_flag.asc(),
        exprs.due_at.asc().nulls_last(),
        tie.asc(),
        ExecutionRecord.id.asc(),
    ]


def _triage_open_overdue_conditions(
    exprs: _TriageSQLExpressions, timestamp: datetime
) -> tuple[Any, Any]:
    open_cond = exprs.stage.in_(OPEN_STAGES)
    overdue_cond = and_(
        open_cond,
        exprs.due_at.is_not(None),
        exprs.due_at < timestamp,
    )
    return open_cond, overdue_cond


async def _load_triage_entries(
    db: AsyncSession,
    task: BatchTask,
    *,
    allow_write: bool = True,
    range_key: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    environment_id: int | None = None,
    defer_self_check: bool = False,
) -> list[_TriageEntry]:
    """加载任务最新失败执行的 triage 视图（只读用户不写库，缺失行动态派生）。

    - 有写权限（``allow_write=True``）：先幂等物化 ``case_triage`` 行，再读取真实行；
    - 只读权限（``allow_write=False``）：零写入，基于 ``execution_record LEFT JOIN
      case_triage`` + ``test_case`` 动态派生完整只读视图，字段口径与物化结果一致。
    R3-A17：``environment_id`` 与 BatchFailure 同口径（0 表示未绑定 UNBOUND）。
    """
    task_id = int(task.id)
    effective_since, effective_until = _resolve_time_window(range_key, since, until)
    has_time_window = effective_since is not None or effective_until is not None
    await _ensure_triage_rows(
        db,
        task,
        allow_write=allow_write,
        since=effective_since,
        until=effective_until,
        environment_id=environment_id,
        failure_only=has_time_window,
    )
    exec_conditions = [
        ExecutionRecord.task_id == task_id,
        ExecutionRecord.status.in_(TRIAGE_STATUSES),
        ExecutionRecord.id.in_(
            _latest_exec_subquery(
                task_id,
                environment_id=environment_id,
                since=effective_since,
                until=effective_until,
                failure_only=has_time_window,
            )
        ),
    ]
    if environment_id is not None:
        if int(environment_id) == 0:
            exec_conditions.append(ExecutionRecord.environment_id.is_(None))
        else:
            exec_conditions.append(
                ExecutionRecord.environment_id == int(environment_id)
            )
    # SR-15：triage 视图不使用的大 JSONB 列按需 defer，显著降低全任务加载内存。
    deferred_columns = [
        defer(ExecutionRecord.case_snapshot),
        defer(ExecutionRecord.rule_result),
        defer(ExecutionRecord.judge_result),
        defer(ExecutionRecord.answer_grading),
        defer(ExecutionRecord.fact_results),
        defer(ExecutionRecord.diagnostics),
    ]
    if defer_self_check:
        deferred_columns.append(defer(ExecutionRecord.self_check))
    rows = (
        await db.execute(
            select(ExecutionRecord, CaseTriage, TestCase)
            .outerjoin(CaseTriage, CaseTriage.execution_id == ExecutionRecord.id)
            .join(TestCase, TestCase.id == ExecutionRecord.case_id)
            .where(*exec_conditions)
            .order_by(ExecutionRecord.id)
            .options(*deferred_columns)
        )
    ).all()
    needs_virtual = any(triage is None for _exec, triage, _case in rows)
    members = (
        await _active_members(db, task.project_id) if needs_virtual else {}
    )
    entries: list[_TriageEntry] = []
    for execution, triage, case_row in rows:
        if not _execution_in_time_window(
            execution, effective_since, effective_until
        ):
            continue
        case_info = _case_dict(case_row)
        if triage is None:
            virtual = _build_virtual_triage(
                task,
                execution,
                case_row.owner,
                members,
                _stable_triage_timestamp(execution),
            )
            entries.append(
                _TriageEntry(
                    execution=execution,
                    triage=virtual,
                    case=case_info,
                    is_virtual=True,
                )
            )
        else:
            entries.append(
                _TriageEntry(
                    execution=execution,
                    triage=triage,
                    case=case_info,
                    is_virtual=False,
                )
            )
    return entries


def _effective_issue_type(entry: _TriageEntry) -> str:
    # 与 BatchFailure 口径一致：coalesce(execution.manual_issue_type, case_triage.issue_type)。
    value = entry.execution.manual_issue_type or entry.triage.issue_type or ""
    return str(value).strip().upper()


def _first_tag(entry: _TriageEntry) -> str | None:
    tags = entry.case.get("tags") or []
    if not tags:
        return None
    first = tags[0]
    text = str(first).strip() if first is not None else ""
    return text or None


def _keyword_matches(
    entry: _TriageEntry, task: BatchTask, keyword: str
) -> bool:
    terms = split_keywords(keyword)
    if not terms:
        return True
    execution = entry.execution
    values: list[Any] = [
        execution.error_kind,
        execution.error_message,
        execution.manual_issue_type,
        execution.manual_root_cause,
        execution.manual_note,
        entry.triage.root_cause,
        entry.triage.note,
        entry.case.get("code"),
        entry.case.get("name"),
        entry.case.get("description"),
        entry.case.get("owner"),
        task.code,
        task.name,
        *(entry.case.get("tags") or []),
    ]
    haystacks = [
        str(value).casefold()
        for value in values
        if value is not None and str(value) != ""
    ]
    return any(
        term.casefold() in haystack
        for term in terms
        for haystack in haystacks
    )


def _entry_sort_key(entry: _TriageEntry) -> tuple[Any, ...]:
    triage = entry.triage
    due_at = triage.due_at
    tie = (
        int(entry.execution.id)
        if entry.is_virtual
        else int(triage.id or entry.execution.id)
    )
    return (
        STAGE_ORDER.get(str(triage.stage), 9),
        PRIORITY_ORDER.get(str(triage.priority), 9),
        0 if due_at is not None else 1,
        due_at or datetime.max,
        tie,
        int(entry.execution.id),
    )


def _item(
    execution: ExecutionRecord, triage: CaseTriage | _VirtualTriage, case: dict, attempt_count: int = 1
) -> TriageItemOut:
    self_check_status = None
    if isinstance(execution.self_check, dict):
        status = execution.self_check.get("status")
        if status:
            self_check_status = str(status)
    triage_info = TriageInfo.model_validate(triage)
    # C-01：返回字段与 SQL 过滤表达式统一采用 coalesce(人工标注, 物化行) 有效值，
    # 历史不同步数据也不会在抽屉中显示旧值并回写覆盖新标注。
    manual_issue = (
        execution.manual_issue_type
        if str(execution.manual_issue_type or "").strip()
        else triage_info.issue_type
    )
    effective_issue = (
        str(manual_issue).strip().upper() if manual_issue else manual_issue
    )
    effective_root = (
        execution.manual_root_cause
        if str(execution.manual_root_cause or "").strip()
        else triage_info.root_cause
    )
    effective_note = (
        execution.manual_note
        if str(execution.manual_note or "").strip()
        else triage_info.note
    )
    triage_info = triage_info.model_copy(
        update={
            "issue_type": effective_issue,
            "root_cause": effective_root,
            "note": effective_note,
        }
    )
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
        triage=triage_info,
    )


async def triage_summary(
    db: AsyncSession,
    task: BatchTask,
    *,
    allow_write: bool = True,
    range_key: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    environment_id: int | None = None,
) -> TriageSummaryOut:
    task_id = int(task.id)
    effective_since, effective_until = _resolve_time_window(range_key, since, until)
    has_time_window = effective_since is not None or effective_until is not None
    await _ensure_triage_rows(
        db,
        task,
        allow_write=allow_write,
        since=effective_since,
        until=effective_until,
        environment_id=environment_id,
        failure_only=has_time_window,
    )
    timestamp = now()
    members = await _active_members(db, int(task.project_id))
    exprs = _build_triage_expressions(members, timestamp)
    _open_cond, overdue_cond = _triage_open_overdue_conditions(exprs, timestamp)
    stmt = _triage_joined(
        select(
            exprs.stage.label("stage"),
            func.count().label("total"),
            func.sum(case((exprs.auto_assigned.is_(True), 1), else_=0)).label(
                "auto_assigned"
            ),
            func.sum(case((overdue_cond, 1), else_=0)).label("overdue"),
        )
    ).where(
        *_triage_exec_conditions(
            task_id,
            since=effective_since,
            until=effective_until,
            environment_id=environment_id,
        )
    ).group_by(exprs.stage)
    rows = (await db.execute(stmt)).all()
    counts = TriageStageCounts()
    auto_assigned = 0
    overdue = 0
    total = 0
    for stage, count, auto_count, overdue_count in rows:
        row_count = int(count or 0)
        total += row_count
        auto_assigned += int(auto_count or 0)
        overdue += int(overdue_count or 0)
        key = str(stage).lower()
        if hasattr(counts, key):
            setattr(counts, key, getattr(counts, key) + row_count)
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
        window_since=effective_since,
        window_until=effective_until,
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
    error_code: str | None = None,
    error_kind: str | None = None,
    mine: bool = False,
    actor_username: str | None = None,
    page: int = 1,
    page_size: int = 50,
    allow_write: bool = True,
    range_key: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    environment_id: int | None = None,
) -> tuple[list[TriageItemOut], int]:
    task_id = int(task.id)
    effective_since, effective_until = _resolve_time_window(range_key, since, until)
    has_time_window = effective_since is not None or effective_until is not None
    await _ensure_triage_rows(
        db,
        task,
        allow_write=allow_write,
        since=effective_since,
        until=effective_until,
        environment_id=environment_id,
        failure_only=has_time_window,
    )
    timestamp = now()
    members = await _active_members(db, int(task.project_id))
    exprs = _build_triage_expressions(members, timestamp)
    base_conditions = [
        *_triage_exec_conditions(
            task_id,
            since=effective_since,
            until=effective_until,
            environment_id=environment_id,
        ),
        *_triage_filter_conditions(
            task,
            exprs,
            scope=scope,
            stage=stage,
            assignee=assignee,
            issue_type=issue_type,
            issue_type_unset=issue_type_unset,
            tag=tag,
            tag_unset=tag_unset,
            priority=priority,
            keyword=keyword,
            error_code=error_code,
            error_kind=error_kind,
            mine=mine,
            actor_username=actor_username,
        ),
    ]
    total = int(
        await db.scalar(
            _triage_joined(select(func.count())).where(*base_conditions)
        )
        or 0
    )
    offset = max(0, (int(page) - 1) * int(page_size))
    limit = max(0, int(page_size))
    # SR-15：triage 视图不使用的大 JSONB 列按需 defer，显著降低当前页加载内存。
    deferred_columns = [
        defer(ExecutionRecord.case_snapshot),
        defer(ExecutionRecord.rule_result),
        defer(ExecutionRecord.judge_result),
        defer(ExecutionRecord.answer_grading),
        defer(ExecutionRecord.fact_results),
        defer(ExecutionRecord.diagnostics),
    ]
    page_stmt = (
        _triage_joined(select(ExecutionRecord, CaseTriage, TestCase))
        .where(*base_conditions)
        .order_by(*_triage_order_by(exprs))
        .limit(limit)
        .offset(offset)
        .options(*deferred_columns)
    )
    rows = (await db.execute(page_stmt)).all() if total > 0 and limit > 0 else []
    entries: list[_TriageEntry] = []
    for execution, triage, case_row in rows:
        case_info = _case_dict(case_row)
        if triage is None:
            virtual = _build_virtual_triage(
                task,
                execution,
                case_row.owner,
                members,
                _stable_triage_timestamp(execution),
            )
            entries.append(
                _TriageEntry(
                    execution=execution,
                    triage=virtual,
                    case=case_info,
                    is_virtual=True,
                )
            )
        else:
            entries.append(
                _TriageEntry(
                    execution=execution,
                    triage=triage,
                    case=case_info,
                    is_virtual=False,
                )
            )
    case_ids = {int(entry.triage.case_id) for entry in entries}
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
            entry.execution,
            entry.triage,
            entry.case,
            attempt_counts.get(int(entry.triage.case_id), 1),
        )
        for entry in entries
    ]
    return items, total


async def triage_assignees(
    db: AsyncSession, task: BatchTask, *, allow_write: bool = True
) -> list[TriageAssigneeOut]:
    task_id = int(task.id)
    project_id = int(task.project_id)
    await _ensure_triage_rows(db, task, allow_write=allow_write)
    members = await _active_members(db, project_id)
    timestamp = now()
    exprs = _build_triage_expressions(members, timestamp)
    open_cond, overdue_cond = _triage_open_overdue_conditions(exprs, timestamp)
    stmt = _triage_joined(
        select(
            exprs.assignee.label("assignee"),
            func.count().label("total"),
            func.sum(case((open_cond, 1), else_=0)).label("open"),
            func.sum(
                case((exprs.stage == "IN_PROGRESS", 1), else_=0)
            ).label("in_progress"),
            func.sum(
                case((exprs.stage == "PENDING_VERIFY", 1), else_=0)
            ).label("pending_verify"),
            func.sum(case((exprs.stage == "DONE", 1), else_=0)).label("done"),
            func.sum(case((exprs.stage == "IGNORED", 1), else_=0)).label("ignored"),
            func.sum(case((overdue_cond, 1), else_=0)).label("overdue"),
        )
    ).where(
        *_triage_exec_conditions(
            task_id, since=None, until=None, environment_id=None
        ),
        exprs.assignee.is_not(None),
        exprs.assignee != "",
    ).group_by(exprs.assignee)
    rows = (await db.execute(stmt)).all()
    stats: dict[str, dict[str, int]] = defaultdict(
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
    for row in rows:
        username = str(row.assignee)
        stats[username] = {
            "open": int(row.open or 0),
            "in_progress": int(row.in_progress or 0),
            "pending_verify": int(row.pending_verify or 0),
            "done": int(row.done or 0),
            "ignored": int(row.ignored or 0),
            "overdue": int(row.overdue or 0),
            "total": int(row.total or 0),
        }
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
    db: AsyncSession,
    task: BatchTask,
    execution_id: int,
    *,
    allow_write: bool = True,
    range_key: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    environment_id: int | None = None,
) -> list[TriageEventOut]:
    task_id = int(task.id)
    effective_since, effective_until = _resolve_time_window(range_key, since, until)
    has_time_window = effective_since is not None or effective_until is not None
    if allow_write:
        # 与既有写路径口径一致：单条详情请求仅补齐该执行对应 triage 行（若在最新失败集合内）。
        await _ensure_triage_rows(
            db,
            task,
            allow_write=True,
            since=effective_since,
            until=effective_until,
            environment_id=environment_id,
            failure_only=has_time_window,
            execution_ids={int(execution_id)},
        )
    row = (
        await db.execute(
            select(ExecutionRecord, CaseTriage, TestCase)
            .outerjoin(CaseTriage, CaseTriage.execution_id == ExecutionRecord.id)
            .join(TestCase, TestCase.id == ExecutionRecord.case_id)
            .where(
                ExecutionRecord.id == int(execution_id),
                ExecutionRecord.task_id == task_id,
            )
        )
    ).first()
    if row is not None:
        execution, triage, case_row = row
        if triage is None:
            if str(execution.status) not in TRIAGE_STATUSES:
                raise NotFoundError("处理记录不存在")
            # C-03：虚拟 CREATE 事件仅在目标执行仍属当前作用域最新失败执行时生成，
            # 与 _load_triage / bulk_triage 的写作用域校验保持一致。
            latest_sub = _latest_exec_subquery(
                task_id,
                environment_id=environment_id,
                since=effective_since,
                until=effective_until,
                failure_only=has_time_window,
            )
            in_scope = await db.scalar(
                select(ExecutionRecord.id)
                .where(
                    ExecutionRecord.task_id == task_id,
                    ExecutionRecord.id == int(execution_id),
                    ExecutionRecord.id.in_(latest_sub),
                )
                .limit(1)
            )
            if in_scope is None:
                raise NotFoundError("处理记录不存在或该执行已不是最新失败结果")
            members = await _active_members(db, task.project_id)
            virtual = _build_virtual_triage(
                task,
                execution,
                case_row.owner,
                members,
                _stable_triage_timestamp(execution),
            )
            return [
                TriageEventOut(
                    # R2-A39：稳定负值虚拟事件 id，不与真实自增序列冲突；时间取与物化
                    # CREATE 事件相同的稳定派生时间，兼容无真实事件行的只读时间线。
                    id=-int(execution.id),
                    from_stage=None,
                    to_stage=virtual.stage,
                    action="CREATE",
                    actor="system",
                    note=virtual.initial_note,
                    created_at=virtual.updated_at,
                )
            ]
        rows = (
            await db.execute(
                select(CaseTriageEvent)
                .where(CaseTriageEvent.triage_id == triage.id)
                .order_by(CaseTriageEvent.created_at.asc(), CaseTriageEvent.id.asc())
                .limit(200)
            )
        ).scalars().all()
        return [TriageEventOut.model_validate(item) for item in rows]
    # 兼容历史已物化的非最新失败记录时间线（保持既有只读语义）。
    legacy = (
        await db.execute(
            select(CaseTriage).where(
                CaseTriage.task_id == task.id,
                CaseTriage.execution_id == execution_id,
            )
        )
    ).scalar_one_or_none()
    if legacy is None:
        raise NotFoundError("处理记录不存在")
    legacy_rows = (
        await db.execute(
            select(CaseTriageEvent)
            .where(CaseTriageEvent.triage_id == legacy.id)
            .order_by(CaseTriageEvent.created_at.asc(), CaseTriageEvent.id.asc())
            .limit(200)
        )
    ).scalars().all()
    return [TriageEventOut.model_validate(item) for item in legacy_rows]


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
    db: AsyncSession,
    task: BatchTask,
    execution_id: int,
    *,
    lock: bool = False,
    environment_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[CaseTriage, ExecutionRecord]:
    task_id = int(task.id)
    failure_only = since is not None or until is not None
    latest_sub = _latest_exec_subquery(
        task_id,
        environment_id=environment_id,
        since=since,
        until=until,
        failure_only=failure_only,
    )
    stmt = (
        select(CaseTriage, ExecutionRecord)
        .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
        .where(
            CaseTriage.task_id == task_id,
            CaseTriage.execution_id == execution_id,
            ExecutionRecord.status.in_(TRIAGE_STATUSES),
            # R-02：写路径与读路径共用 _latest_exec_subquery（含环境/时间窗作用域）。
            CaseTriage.execution_id.in_(latest_sub),
        )
    )
    if lock:
        stmt = stmt.with_for_update(of=CaseTriage)
    row = (await db.execute(stmt)).first()
    if row is None:
        execution = await db.scalar(
            select(ExecutionRecord).where(
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.id == execution_id,
                ExecutionRecord.status.in_(TRIAGE_STATUSES),
            )
        )
        if execution is not None:
            await _ensure_triage_rows(
                db,
                task,
                environment_id=environment_id,
                since=since,
                until=until,
                failure_only=failure_only,
                execution_ids={int(execution_id)},
            )
            row = (await db.execute(stmt)).first()
        if row is None:
            await _ensure_triage_rows(
                db,
                task,
                environment_id=environment_id,
                since=since,
                until=until,
                failure_only=failure_only,
            )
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
    environment_id, since, until = _resolve_write_scope(payload)
    triage, execution = await _load_triage(
        db,
        task,
        execution_id,
        lock=True,
        environment_id=environment_id,
        since=since,
        until=until,
    )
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
    # C-01：写路径与读路径 coalesce(execution.manual_*, triage.*) 保持单源一致，
    # 仅把本次真正变更的分诊字段同步到执行表，禁止用陈旧 triage 字段覆盖其他人工标注。
    manual_fields_changed = any(
        field in changed_fields for field in ("issue_type", "root_cause", "note")
    )
    if "issue_type" in changed_fields:
        execution.manual_issue_type = triage.issue_type
    if "root_cause" in changed_fields:
        execution.manual_root_cause = triage.root_cause
    if "note" in changed_fields:
        execution.manual_note = triage.note
    if manual_fields_changed:
        if any(
            (
                execution.manual_issue_type,
                execution.manual_root_cause,
                execution.manual_note,
                triage.issue_type,
                triage.root_cause,
                triage.note,
            )
        ):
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
    case_info = await _case_info(db, {int(execution.case_id)})
    await db.refresh(triage)
    await db.refresh(execution)
    item = _item(execution, triage, case_info.get(int(execution.case_id), {}))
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
    # D6-07：任务级事件必须携带完整 execution 载荷——前端 TaskDetailView 只认
    # `event.execution`（与 PATCH /executions/{id}/annotation 同一契约），否则直接丢弃。
    await event_bus.publish(
        task_id,
        {
            "type": "execution_annotation",
            "task_id": task_id,
            "execution_id": execution_id,
            "execution": item.execution.model_dump(mode="json"),
        },
        project_id,
    )
    return item


async def bulk_triage(
    db: AsyncSession,
    task: BatchTask,
    payload: TriageBulkIn,
    user: CurrentUser,
) -> TriageBulkOut:
    task_id = int(task.id)
    project_id = int(task.project_id)
    environment_id, since, until = _resolve_write_scope(payload)
    has_time_window = since is not None or until is not None
    requested_ids = set(payload.execution_ids)
    # R-02：按与读路径一致的作用域（环境 + 时间窗）物化并过滤，避免陈旧失败被再次处理。
    await _ensure_triage_rows(
        db,
        task,
        environment_id=environment_id,
        since=since,
        until=until,
        failure_only=has_time_window,
        execution_ids=requested_ids,
    )
    latest_sub = _latest_exec_subquery(
        task_id,
        environment_id=environment_id,
        since=since,
        until=until,
        failure_only=has_time_window,
    )
    row_conditions: list[Any] = [
        CaseTriage.task_id == task_id,
        CaseTriage.execution_id.in_(payload.execution_ids),
        CaseTriage.stage.in_(OPEN_STAGES),
        ExecutionRecord.status.in_(TRIAGE_STATUSES),
        CaseTriage.execution_id.in_(latest_sub),
    ]
    if environment_id is not None:
        if int(environment_id) == 0:
            row_conditions.append(ExecutionRecord.environment_id.is_(None))
        else:
            row_conditions.append(
                ExecutionRecord.environment_id == int(environment_id)
            )
    rows = (
        await db.execute(
            select(CaseTriage, ExecutionRecord)
            .join(ExecutionRecord, ExecutionRecord.id == CaseTriage.execution_id)
            .where(*row_conditions)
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
            # 统一使用 LEFT JOIN + 虚拟自动分派口径（同 triage_assignees），
            # 避免尚未物化 case_triage 的自动分派失败项在 BALANCE 中被低估为 0 负载。
            # R-02：BALANCE 负载与读路径共用 _latest_exec_subquery（含环境/时间窗口径）。
            expr = _build_triage_expressions(members, now())
            load_conditions: list[Any] = [
                ExecutionRecord.task_id == task_id,
                ExecutionRecord.status.in_(TRIAGE_STATUSES),
                ExecutionRecord.id.in_(latest_sub),
                expr.stage.in_(OPEN_STAGES),
                expr.assignee.is_not(None),
            ]
            if environment_id is not None:
                if int(environment_id) == 0:
                    load_conditions.append(ExecutionRecord.environment_id.is_(None))
                else:
                    load_conditions.append(
                        ExecutionRecord.environment_id == int(environment_id)
                    )
            current = (
                await db.execute(
                    _triage_joined(select(expr.assignee, func.count()))
                    .where(*load_conditions)
                    .group_by(expr.assignee)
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
        # C-01：批量处理只同步本次实际写入的分诊字段，保留其他执行表人工标注。
        synced_issue = bool(issue_type)
        synced_note = bool(payload.note)
        if synced_issue:
            execution.manual_issue_type = triage.issue_type
        if synced_note:
            execution.manual_note = triage.note
        if synced_issue or synced_note:
            if any(
                (
                    execution.manual_issue_type,
                    execution.manual_root_cause,
                    execution.manual_note,
                    triage.issue_type,
                    triage.root_cause,
                    triage.note,
                )
            ):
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
    db: AsyncSession,
    task: BatchTask,
    *,
    allow_write: bool = True,
    range_key: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    environment_id: int | None = None,
) -> list[TriageClusterOut]:
    task_id = int(task.id)
    effective_since, effective_until = _resolve_time_window(range_key, since, until)
    has_time_window = effective_since is not None or effective_until is not None
    await _ensure_triage_rows(
        db,
        task,
        allow_write=allow_write,
        since=effective_since,
        until=effective_until,
        environment_id=environment_id,
        failure_only=has_time_window,
    )
    timestamp = now()
    members = await _active_members(db, int(task.project_id))
    exprs = _build_triage_expressions(members, timestamp)
    issue_expr = case(
        (or_(exprs.issue_type.is_(None), exprs.issue_type == ""), "UNKNOWN"),
        else_=exprs.issue_type,
    )
    tag_expr = exprs.first_tag
    open_cond, overdue_cond = _triage_open_overdue_conditions(exprs, timestamp)
    closed_cond = or_(
        exprs.stage.is_(None), exprs.stage.not_in(OPEN_STAGES)
    )
    unassigned_cond = and_(
        open_cond,
        or_(exprs.assignee.is_(None), exprs.assignee == ""),
    )
    owner_filter = and_(exprs.assignee.is_not(None), exprs.assignee != "")
    owners_agg = func.array_agg(exprs.assignee.distinct()).filter(owner_filter)
    stmt = _triage_joined(
        select(
            issue_expr.label("issue_type"),
            tag_expr.label("tag"),
            func.count().label("total"),
            func.sum(case((open_cond, 1), else_=0)).label("open"),
            func.sum(case((closed_cond, 1), else_=0)).label("closed"),
            func.sum(case((unassigned_cond, 1), else_=0)).label("unassigned"),
            func.sum(case((overdue_cond, 1), else_=0)).label("overdue"),
            owners_agg.label("owners"),
        )
    ).where(
        *_triage_exec_conditions(
            task_id,
            since=effective_since,
            until=effective_until,
            environment_id=environment_id,
        )
    ).group_by(issue_expr, tag_expr)
    rows = (await db.execute(stmt)).all()
    result = []
    for row in rows:
        issue = str(row.issue_type)
        tag = row.tag
        owners = sorted({str(item) for item in (row.owners or []) if item})
        result.append(
            TriageClusterOut(
                key=f"{issue}|{tag or ''}",
                issue_type=issue,
                tag=tag,
                total=int(row.total or 0),
                open=int(row.open or 0),
                closed=int(row.closed or 0),
                unassigned=int(row.unassigned or 0),
                overdue=int(row.overdue or 0),
                owners=owners,
            )
        )
    result.sort(key=lambda item: (-item.total, item.key))
    return result
