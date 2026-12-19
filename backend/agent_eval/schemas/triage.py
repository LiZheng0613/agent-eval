"""批量任务处理视图 DTO。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_eval.core.schedule_time import normalize_local
from agent_eval.schemas.case import CaseExecutionItem
from agent_eval.schemas.common import ORMModel

TriageStage = Literal["UNASSIGNED", "IN_PROGRESS", "PENDING_VERIFY", "DONE", "IGNORED"]
TriagePriority = Literal["P0", "P1", "P2"]


class TriageInfo(ORMModel):
    id: int
    stage: TriageStage
    assignee: str | None = None
    case_owner: str | None = None
    assign_source: Literal["OWNER", "MANUAL", "BALANCE", "NONE"]
    auto_assigned: bool
    priority: TriagePriority
    issue_type: str | None = None
    root_cause: str | None = None
    note: str | None = None
    due_at: datetime | None = None
    closed_at: datetime | None = None
    version: int
    updated_at: datetime


class TriageItemOut(BaseModel):
    execution: CaseExecutionItem
    triage: TriageInfo


class TriageStageCounts(BaseModel):
    unassigned: int = 0
    in_progress: int = 0
    pending_verify: int = 0
    done: int = 0
    ignored: int = 0


class TriageSummaryOut(BaseModel):
    task_id: int
    total: int
    counts: TriageStageCounts
    closed: int
    closure_rate: float
    overdue: int
    auto_assigned: int
    unassigned: int
    # E-04：读接口返回解析后的实际时间窗锚点（无时间筛选时为 None），
    # 前端写操作可冻结并回传该显式边界，避免相对 range 跨边界漂移。
    window_since: datetime | None = None
    window_until: datetime | None = None


class TriageAssigneeOut(BaseModel):
    username: str
    display_name: str
    role_code: str | None = None
    role_name: str | None = None
    available: bool = True
    open: int = 0
    in_progress: int = 0
    pending_verify: int = 0
    done: int = 0
    ignored: int = 0
    overdue: int = 0
    total: int = 0


class TriageEventOut(ORMModel):
    id: int
    from_stage: str | None = None
    to_stage: str | None = None
    action: str
    actor: str
    note: str | None = None
    created_at: datetime


class _TriageScopeIn(BaseModel):
    """R-02：分诊写操作携带与读路径一致的筛选作用域。"""

    model_config = ConfigDict(populate_by_name=True)

    environment_id: int | None = Field(default=None, ge=0)
    range_key: Literal["24h", "7d", "30d"] | None = Field(default=None, alias="range")
    since: datetime | None = None
    until: datetime | None = None

    @field_validator("since", "until", mode="after")
    @classmethod
    def _normalize_scope_datetime(cls, value: datetime | None) -> datetime | None:
        return normalize_local(value)


class TriageUpdateIn(_TriageScopeIn):
    stage: TriageStage | None = None
    assignee: str | None = None
    priority: TriagePriority | None = None
    issue_type: str | None = None
    root_cause: str | None = Field(default=None, max_length=300)
    note: str | None = None
    version: int = Field(ge=1)


class TriageBulkIn(_TriageScopeIn):
    execution_ids: list[int] = Field(min_length=1, max_length=5000)
    action: Literal["assign", "progress", "verify", "close", "skip"]
    assignee: str | None = None
    strategy: Literal["SPECIFIC", "BALANCE"] = "SPECIFIC"
    issue_type: str | None = None
    note: str | None = None


class TriageBulkOut(BaseModel):
    updated: int
    skipped: int
    message: str


class TriageClusterOut(BaseModel):
    key: str
    issue_type: str | None = None
    tag: str | None = None
    total: int
    open: int
    closed: int
    unassigned: int
    overdue: int
    owners: list[str] = Field(default_factory=list)
