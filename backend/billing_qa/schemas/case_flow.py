"""Phase 4 用例流转（拉取 / Diff / 晋级 / 评审）Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from billing_qa.schemas.common import ORMModel


class UpstreamCaseItem(BaseModel):
    id: int
    code: str
    name: str
    description: str | None = None
    case_type: str
    priority: str | None = None
    tags: list[Any] | None = None
    case_tier: str
    current_version: int
    updated_at: datetime | None = None
    dedupe_hash: str | None = None
    paired_dev_case_id: int | None = None
    paired_dev_case_code: str | None = None


class UpstreamCaseList(BaseModel):
    items: list[UpstreamCaseItem]
    total: int
    page: int = 1
    page_size: int = 20
    project_id: int
    project_code: str


class PullRequest(BaseModel):
    qa_case_ids: list[int] = Field(min_length=1)
    conflict_policy: Literal["skip", "overwrite", "new_lineage"] = "skip"


class PullItemResult(BaseModel):
    qa_case_id: int
    status: Literal["created", "updated", "skipped", "failed"]
    dev_case_id: int | None = None
    dev_case_code: str | None = None
    message: str | None = None


class PullResult(BaseModel):
    created: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0
    items: list[PullItemResult] = Field(default_factory=list)


class UpstreamUpdateItem(BaseModel):
    dev_case_id: int
    dev_case_code: str
    dev_case_name: str
    upstream_case_id: int
    upstream_case_code: str
    local_version: int
    upstream_version: int
    upstream_updated_at: datetime | None = None


class UpstreamDiff(BaseModel):
    dev_case_id: int
    dev_case_code: str
    upstream_case_id: int
    local_version: int
    upstream_version: int
    changes: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0


class SyncUpstreamResult(BaseModel):
    dev_case_id: int
    dev_case_code: str
    version: int
    upstream_revision_version: int
    changes: list[dict[str, Any]] = Field(default_factory=list)


class PromotionSubmitRequest(BaseModel):
    source_case_ids: list[int] = Field(min_length=1)
    note: str | None = Field(default=None, max_length=4000)
    attached_trace_uid: str | None = Field(default=None, max_length=64)


class CandidateTransferRequest(BaseModel):
    note: str | None = Field(default=None, max_length=4000)
    attached_trace_uid: str | None = Field(default=None, max_length=64)


class CandidateTransferResult(BaseModel):
    promotion_id: int
    direction: str
    status: str
    target_project_id: int
    source_candidate_id: int


class PromotionReviewRequest(BaseModel):
    comment: str | None = Field(default=None, max_length=4000)
    # ARCH-001 §9.4：仅在 DEV_TO_QA 更新既有 QA_GOLDEN 且审批人具 case:tier_golden 时生效
    preserve_golden: bool = False


class PromotionOut(ORMModel):
    id: int
    domain_id: int
    source_project_id: int
    target_project_id: int
    source_case_id: int | None
    source_candidate_id: int | None = None
    lineage_key: str | None = None
    direction: str = "DEV_TO_QA"
    attached_trace_uid: str | None = None
    source_revision_version: int
    target_case_id: int | None
    action_type: str
    status: str
    submit_note: str | None
    submitted_by: str
    reviewer_id: int | None
    reviewed_by: str | None
    review_comment: str | None
    reviewed_at: datetime | None
    created_at: datetime
    updated_at: datetime
    gate_report: dict[str, Any] | None = None
    evidence_snapshot: dict[str, Any] | None = None


class PromotionDetail(PromotionOut):
    source_snapshot: dict[str, Any]
    target_snapshot: dict[str, Any] | None = None
    diff: list[dict[str, Any]] = Field(default_factory=list)
    #: 目标用例层级（如 QA_GOLDEN）；仅对具备目标项目用例读权的调用方返回，支撑前端黄金集保护勾选
    target_case_tier: str | None = None
    semantic_diff: list[dict[str, Any]] | None = None
    #: 目标用例为黄金集且调用方无读权时为 True：仅返回变更布尔态，不返回快照与字段级 Diff
    target_snapshot_redacted: bool = False
    has_diff: bool | None = None
    has_semantic_diff: bool | None = None


class PromotionEvidenceTrace(BaseModel):
    """受控代理回读的流转单附带 Trace（跨阶段审批人无需对方空间权限）。"""

    promotion_id: int
    execution_id: int | None = None
    project_id: int | None = None
    project_code: str | None = None
    trace_uid: str | None = None
    trace_expired: bool = False
    case_code: str | None = None
    case_name: str | None = None
    status: str | None = None
    pass_flag: bool | None = None
    total_score: float | None = None
    error_message: str | None = None
    turns: list[dict[str, Any]] = Field(default_factory=list)
    note: str | None = None


class PromotionList(BaseModel):
    items: list[PromotionOut]
    total: int
    page: int = 1
    page_size: int = 20
