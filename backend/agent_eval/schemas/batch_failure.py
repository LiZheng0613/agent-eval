"""测试大盘：跨批量任务失败聚合分析 DTO。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class BatchFailureDeltas(BaseModel):
    failures: float = 0.0
    cases: float = 0.0
    tasks: float = 0.0
    failure_rate: float = 0.0
    pending: float = 0.0
    recurring: float = 0.0


class BatchFailureSummary(BaseModel):
    failures: int = 0
    cases: int = 0
    tasks: int = 0
    failure_rate: float = 0.0
    pending: int = 0
    unassigned: int = 0
    recurring: int = 0
    mttr_hours: float | None = None
    deltas: BatchFailureDeltas = Field(default_factory=BatchFailureDeltas)


class BatchFailureNewVsRecurring(BaseModel):
    new: int = 0
    recurring: int = 0


class BatchFailureTrendPoint(BaseModel):
    label: str
    bucket: datetime
    failures: int = 0
    executions: int = 0
    failure_rate: float = 0.0
    by_issue: dict[str, int] = Field(default_factory=dict)


class BatchFailureCompositionItem(BaseModel):
    issue_type: str
    count: int
    ratio: float


class BatchFailureCaseSample(BaseModel):
    execution_id: int
    case_id: int
    case_code: str | None = None
    case_name: str | None = None
    task_id: int | None = None
    task_code: str | None = None
    task_name: str | None = None
    owner: str | None = None
    failures: int = 1
    last_failed_at: datetime | None = None
    stage: str = "UNASSIGNED"


class BatchFailureCluster(BaseModel):
    id: str
    issue_type: str
    tag: str | None = None
    title: str
    signature: str
    error_code: str | None = None
    failures: int = 0
    cases: int = 0
    tasks: int = 0
    open: int = 0
    unassigned: int = 0
    owners: list[str] = Field(default_factory=list)
    trend: list[int] = Field(default_factory=list)
    trend_pct: float = 0.0
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    samples: list[BatchFailureCaseSample] = Field(default_factory=list)


class BatchFailureTask(BaseModel):
    id: int
    code: str
    name: str
    status: str
    environment_id: int | None = None
    environment_name: str | None = None
    failures: int = 0
    executions: int = 0
    failure_rate: float = 0.0
    top_issue_type: str = "UNKNOWN"
    owner: str | None = None
    last_failed_at: datetime | None = None


class BatchFailureOwner(BaseModel):
    username: str
    display_name: str
    open: int = 0
    pending_verify: int = 0
    done: int = 0
    overdue: int = 0
    total: int = 0


class BatchFailureEnvironmentOption(BaseModel):
    id: int
    name: str


class BatchFailureAnalyticsOut(BaseModel):
    generated_at: datetime
    range: str
    environment_id: int | None = None
    issue_types: list[str] = Field(default_factory=list)
    summary: BatchFailureSummary
    new_vs_recurring: BatchFailureNewVsRecurring
    trend: list[BatchFailureTrendPoint]
    composition: list[BatchFailureCompositionItem]
    clusters: list[BatchFailureCluster]
    tasks: list[BatchFailureTask]
    owners: list[BatchFailureOwner]
    environments: list[BatchFailureEnvironmentOption] = Field(default_factory=list)
