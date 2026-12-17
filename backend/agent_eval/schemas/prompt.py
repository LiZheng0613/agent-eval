"""Prompt 资产中心 Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from agent_eval.models.enums import TemplateType
from agent_eval.schemas.common import CollaborationOutMixin, ORMModel
from agent_eval.schemas.ops import AssetScope


class PromptVersionCreate(BaseModel):
    content: str = Field(min_length=10)
    changelog: str | None = Field(default=None, max_length=512)


class PromptRollbackRequest(BaseModel):
    """R2-D06：回滚 Prompt 到指定历史版本（生成新的递增版本号）。"""

    target_version: int | None = Field(default=None, ge=1)
    version: int | None = Field(default=None, ge=1)
    changelog: str | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def _require_target_version(self) -> PromptRollbackRequest:
        if self.target_version is None and self.version is None:
            raise ValueError("必须指定目标版本 target_version")
        return self

    @property
    def resolved_version(self) -> int:
        target = self.target_version if self.target_version is not None else self.version
        assert target is not None
        return int(target)


class PromptCreate(BaseModel):
    code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    name: str = Field(min_length=1, max_length=128)
    template_type: TemplateType
    description: str | None = None
    content: str = Field(min_length=10)
    changelog: str | None = "初始版本"
    scope: AssetScope = "STAGE"


class PromptForkRequest(BaseModel):
    """共享 Prompt 派生为本阶段私有副本。"""

    code: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$"
    )
    name: str | None = Field(default=None, min_length=1, max_length=128)
    version: int | None = Field(default=None, ge=1)


class PromptPublishRequest(BaseModel):
    """STAGE 私有 Prompt 沉淀发布至 DOMAIN 共享层。"""

    overwrite_existing: bool = False
    changelog: str | None = Field(default=None, max_length=512)


class PromptDefaultOut(BaseModel):
    template_type: str
    default: PromptListItem | None = None
    candidates: list[PromptListItem] = Field(default_factory=list)


class PromptUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = None
    is_active: bool | None = None
    scope: AssetScope | None = None


class PromptVersionOut(ORMModel):
    id: int
    version: int
    content: str
    variables: list[str] | None
    changelog: str | None
    created_by: str | None
    created_at: datetime


class PromptOut(ORMModel, CollaborationOutMixin):
    id: int
    code: str
    name: str
    template_type: str
    description: str | None
    current_version: int
    ref_count: int
    is_builtin: bool
    is_active: bool
    scope_type: str
    project_id: int | None
    domain_id: int | None
    forked_from_id: int | None = None
    created_by: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    versions: list[PromptVersionOut] = Field(default_factory=list)


class PromptListItem(ORMModel, CollaborationOutMixin):
    id: int
    code: str
    name: str
    template_type: str
    description: str | None
    current_version: int
    ref_count: int
    is_builtin: bool
    is_active: bool
    scope_type: str
    project_id: int | None
    domain_id: int | None
    forked_from_id: int | None = None
    created_at: datetime
    updated_at: datetime


class PromptDomainCandidate(PromptListItem):
    """同业务域其他阶段（通常是 DEV）的私有模板，供 QA 采纳沉淀。

    跨阶段候选不在当前项目的 RLS 可见范围内，由服务端在受控 bypass 下读取，
    因此额外回传来源项目信息，方便前端明确「采纳的是哪个团队调优稿」。
    """

    project_code: str | None = None
    project_name: str | None = None
    project_stage: str | None = None


class PromptUsageCase(BaseModel):
    id: int
    code: str
    name: str
    strategy: str
    pinned_version: int | None = None


class PromptUsage(BaseModel):
    template_id: int
    ref_count: int
    cases: list[PromptUsageCase]
    can_delete: bool
    delete_blockers: list[str]


class SandboxRequest(BaseModel):
    mode: Literal["SIMULATOR", "JUDGE", "CASE_AUTHOR", "SELF_CHECK"]
    execution_id: int | None = Field(default=None, description="历史执行快照 id")
    variables: dict[str, Any] | None = Field(default=None, description="额外/覆盖变量")
    model_id: int | None = Field(default=None, description="指定模型；缺省用角色默认模型")
    content_override: str | None = Field(default=None, description="临时覆写模板正文")
    temperature: float | None = Field(default=None, ge=0, le=2)


class SandboxResponse(BaseModel):
    rendered_prompt: str
    output: dict[str, Any] | None
    raw_content: str
    missing_variables: list[str]
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    model_name: str
