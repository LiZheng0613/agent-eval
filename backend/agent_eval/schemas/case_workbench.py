"""ARCH-010 用例资产工作台 Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from agent_eval.schemas.common import ORMModel

ViewScope = Literal["PERSONAL", "TEAM"]
DeleteStrategy = Literal["uncategorize", "move_parent", "move_target"]
SortDirection = Literal["asc", "desc"]


class CaseExecStatOut(ORMModel):
    """执行态读模型；无历史执行时接口返回 ``null``。"""

    id: int | None = None
    case_id: int | None = None
    environment_id: int | None = None
    env_scope_key: int = 0
    last_execution_id: int | None = None
    last_status: str | None = None
    last_pass_flag: bool | None = None
    last_lucky_pass: bool = False
    last_finished_at: datetime | None = None
    last_latency_ms: float | None = None
    last_ttft_ms: float | None = None
    last_operator: str | None = None
    last_task_id: int | None = None
    last_failure_root: str | None = None
    last_gates_json: dict[str, Any] | None = None
    pass_rate_20: float | None = None
    pass_rate_50: float | None = None
    sample_count_20: int = 0
    fail_streak: int = 0
    flaky_score: float | None = None
    avg_latency_ms: float | None = None
    coverage_30d: int = 0
    trend: list[str] | None = None


class CategoryOut(BaseModel):
    id: int
    parent_id: int | None = None
    name: str
    path: str
    depth: int
    sort_order: int
    color: str | None = None
    case_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CategoryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    parent_id: int | None = None
    color: str | None = Field(default=None, max_length=16)
    sort_order: int | None = None


class CategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    color: str | None = Field(default=None, max_length=16)
    sort_order: int | None = None


class CategoryMoveRequest(BaseModel):
    target_parent_id: int | None = None


class CategoryDeleteRequest(BaseModel):
    strategy: DeleteStrategy | None = None
    target_category_id: int | None = None


class CategoryDeleteResult(BaseModel):
    id: int
    moved_cases: int = 0
    moved_children: int = 0


class BatchCategorizeRequest(BaseModel):
    case_ids: list[int] = Field(min_length=1, max_length=10000)
    category_id: int | None = None


class BatchCategorizeResult(BaseModel):
    moved: int
    category_id: int | None = None


class FieldDefinitionOut(ORMModel):
    id: int
    key: str
    label: str
    field_type: str
    options: list | None = None
    required: bool = False
    default_value: Any = None
    applies_to: str = "ALL"
    show_in_list: bool = False
    sort_order: int = 0
    is_system: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None


class FieldDefinitionCreate(BaseModel):
    key: str = Field(min_length=2, max_length=40)
    label: str = Field(min_length=1, max_length=80)
    field_type: Literal[
        "TEXT",
        "TEXTAREA",
        "NUMBER",
        "SELECT",
        "MULTI_SELECT",
        "DATE",
        "DATETIME",
        "USER",
        "URL",
        "BOOLEAN",
    ] = "TEXT"
    options: list[dict[str, Any]] | None = None
    required: bool = False
    default_value: Any = None
    applies_to: Literal["ALL", "SINGLE", "STATIC_MULTI", "DYNAMIC_MULTI"] = "ALL"
    show_in_list: bool = False
    sort_order: int | None = None


class FieldDefinitionUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=80)
    field_type: str | None = None
    options: list[dict[str, Any]] | None = None
    required: bool | None = None
    default_value: Any = None
    applies_to: Literal["ALL", "SINGLE", "STATIC_MULTI", "DYNAMIC_MULTI"] | None = None
    show_in_list: bool | None = None
    sort_order: int | None = None


class SavedViewOut(ORMModel):
    id: int
    owner_user_id: int | None = None
    scope: str
    name: str
    description: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    created_by: str | None = None
    updated_by: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_default: bool = False


class SavedViewCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=512)
    scope: ViewScope = "PERSONAL"
    config: dict[str, Any] = Field(default_factory=dict)


class SavedViewUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=512)
    scope: ViewScope | None = None
    config: dict[str, Any] | None = None


class ViewDefaultUpdate(BaseModel):
    view_id: int | None = None


class ViewImportRequest(BaseModel):
    payload: dict[str, Any]


class ViewExportOut(BaseModel):
    schema_version: str = "agent-eval.case-view/v1"
    payload: dict[str, Any]