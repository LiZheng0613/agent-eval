"""ARCH-009 唯一规范审批 API Schema。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from agent_eval.models.enums import ApprovalKind

#: AUDIT-012：审批补密只允许凭据键（具体资源允许的子集由 asset_collaboration 再校验）
_CREDENTIAL_PATCH_KEYS = frozenset({"api_key", "serve_password", "auth_config"})


class ApprovalSubmitRequest(BaseModel):
    """统一提交请求体：``kind`` + 业务字段（可平铺或放在 ``payload``）。"""

    kind: ApprovalKind
    payload: dict[str, Any] = Field(default_factory=dict)
    note: str | None = Field(default=None, max_length=4000)

    resource_type: str | None = None
    resource_id: int | None = None
    project_id: int | None = None
    domain_id: int | None = None
    domain_ids: list[int] | None = None
    requested_role_id: int | None = None
    case_ids: list[int] | None = None
    candidate_id: int | None = None
    attached_trace_uid: str | None = Field(default=None, max_length=64)
    env_id: int | None = None
    overwrite_existing: bool = False
    changelog: str | None = Field(default=None, max_length=512)
    domain_code: str | None = None
    domain_name: str | None = None
    description: str | None = None
    stages: list[str] | None = None

    def merged_payload(self) -> dict[str, Any]:
        data = dict(self.payload)
        for key, value in self.model_dump(exclude={"kind", "payload"}).items():
            if value is not None:
                data[key] = value
        return data


class ApprovalDecisionRequest(BaseModel):
    comment: str | None = Field(default=None, max_length=4000)
    break_glass: bool = False
    approved_role_id: int | None = None
    preserve_golden: bool = False
    overwrite_existing: bool = False
    # AUDIT-012：仅允许凭据键，禁止借补密之名覆写 base_url / code 等任意列
    credential_patch: dict[str, Any] | None = None
    confirm_no_auth: bool = False

    @field_validator("credential_patch")
    @classmethod
    def _credential_patch_keys_whitelisted(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        illegal = sorted(str(key) for key in value if str(key) not in _CREDENTIAL_PATCH_KEYS)
        if illegal:
            raise ValueError(f"credential_patch 仅允许凭据字段，拒绝字段: {', '.join(illegal)}")
        return value


class ApprovalRejectRequest(BaseModel):
    # R2-D04：内容必填校验下移到服务层，确保项目锁 / 可见性校验先于内容校验，
    # 不给跨项目受限令牌提供 422 vs 403 的状态/内容探测差异。
    comment: str | None = Field(default=None, max_length=4000)


class ApprovalCommentRequest(BaseModel):
    # R2-D04：同上，退回修改意见必填校验在可见性通过后执行。
    comment: str | None = Field(default=None, max_length=4000)


class ApprovalResubmitRequest(BaseModel):
    comment: str | None = Field(default=None, max_length=4000)


class ApprovalPendingMapQuery(BaseModel):
    resource_type: str
    resource_ids: list[int] = Field(default_factory=list)


__all__ = [
    "ApprovalCommentRequest",
    "ApprovalDecisionRequest",
    "ApprovalPendingMapQuery",
    "ApprovalRejectRequest",
    "ApprovalResubmitRequest",
    "ApprovalSubmitRequest",
]
