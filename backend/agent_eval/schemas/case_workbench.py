"""ARCH-010 v2.0 用例资产工作台 Schema。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from agent_eval.schemas.common import ORMModel

ViewScope = Literal["PERSONAL", "TEAM"]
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
    # 仅当用户显式修改共享范围时置 true，避免 TEAM 视图被静默降级。
    allow_scope_change: bool = False


class ViewDefaultUpdate(BaseModel):
    view_id: int | None = None


class ViewImportRequest(BaseModel):
    payload: dict[str, Any]


class ViewExportOut(BaseModel):
    schema_version: str = "agent-eval.case-view/v1"
    payload: dict[str, Any]


class FacetItem(BaseModel):
    value: str
    count: int


class FacetTagItem(BaseModel):
    tag: str
    count: int


class CaseFacetsOut(BaseModel):
    facet_field: str
    items: list[FacetItem] = Field(default_factory=list)
    tags: list[FacetTagItem] = Field(default_factory=list)
    total: int = 0


class BatchFieldsRequest(BaseModel):
    case_ids: list[int] = Field(min_length=1, max_length=10000)
    add_tags: list[str] = Field(default_factory=list, max_length=50)
    remove_tags: list[str] = Field(default_factory=list, max_length=50)
    custom_fields: dict[str, Any] | None = None

    @field_validator("add_tags", "remove_tags")
    @classmethod
    def _normalize_tags(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if not text:
                continue
            if len(text) > 64:
                raise ValueError("单个标签不能超过 64 个字符")
            if text not in cleaned:
                cleaned.append(text)
        return cleaned


class BatchFieldsResult(BaseModel):
    updated: int
    tags_added: int = 0
    tags_removed: int = 0
    fields_set: list[str] = Field(default_factory=list)


class CustomFiltersPayload(BaseModel):
    """占位类型，便于 OpenAPI 描述 ``custom_filters`` JSON 字符串。"""

    filters: dict[str, Any] = Field(default_factory=dict)

    @field_validator("filters")
    @classmethod
    def _non_empty(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("custom_filters 不能为空对象")
        json.dumps(value)
        return value
