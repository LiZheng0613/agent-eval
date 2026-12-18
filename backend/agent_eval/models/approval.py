"""ARCH-009：全平台唯一审批事实表 ``approval_request``。

全库仅维护这一张审批表；审批操作历史时间线统一复用 ``sys_audit_log``
（``resource='approval_request' AND resource_id=:id``），不另建附表。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, TimestampMixin
from agent_eval.models.enums import ApprovalStatus


class ApprovalRequest(Base, TimestampMixin):
    """ARCH-009 §3.2：单表归一审批事实模型。"""

    __tablename__ = "approval_request"
    __table_args__ = (
        # 全平台唯一待审幂等锁：仅 PENDING 且 dedupe_key 非空时生效
        Index(
            "ux_approval_pending_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=text(
                "status = 'PENDING' AND dedupe_key IS NOT NULL"
            ),
        ),
        Index(
            "ix_approval_target_project",
            "target_project_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_approval_target_domain",
            "target_domain_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_approval_target_scope",
            "target_scope",
            "kind",
            "status",
            "created_at",
        ),
        Index("ix_approval_requester", "requested_by_id", "status", "created_at"),
        Index("ix_approval_resource", "resource_type", "resource_id", "status"),
        Index(
            "ix_approval_expires",
            "expires_at",
            postgresql_where=text(
                "status = 'PENDING' AND expires_at IS NOT NULL"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(
        String(32), nullable=False, comment="11 种审批类型（ApprovalKind）"
    )
    category: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="ASSET / CASE / ACCESS"
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=ApprovalStatus.PENDING.value,
        server_default=ApprovalStatus.PENDING.value,
        comment="8 状态机（ApprovalStatus）",
    )
    target_scope: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="PROJECT / DOMAIN / PLATFORM"
    )
    source_domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="SET NULL"), nullable=True
    )
    source_project_id: Mapped[int | None] = mapped_column(
        ForeignKey("project.id", ondelete="SET NULL"), nullable=True
    )
    target_domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="SET NULL"), nullable=True
    )
    target_project_id: Mapped[int | None] = mapped_column(
        ForeignKey("project.id", ondelete="SET NULL"), nullable=True
    )
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resource_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_resource_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    source_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="源非敏感字段规范化 JSON 的 SHA-256（严禁含密钥）"
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    submit_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail_json: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="按 kind 存放脱敏结构化明细（列表查询 defer）"
    )
    requested_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    requested_by_name: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewer_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    reviewer_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ------------------------------------------------------------------ #
    # CASE_* 兼容视图：审批引擎与既有用例流转领域服务共用同一行数据
    # ------------------------------------------------------------------ #
    def _detail(self) -> dict[str, Any]:
        return self.detail_json if isinstance(self.detail_json, dict) else {}

    def _set_detail(self, **changes: Any) -> None:
        merged = dict(self._detail())
        merged.update(changes)
        self.detail_json = merged

    @property
    def domain_id(self) -> int | None:
        return self.source_domain_id

    @domain_id.setter
    def domain_id(self, value: int | None) -> None:
        self.source_domain_id = value

    @property
    def direction(self) -> str:
        return str(self._detail().get("direction") or "DEV_TO_QA")

    @direction.setter
    def direction(self, value: str) -> None:
        self._set_detail(direction=value)

    @property
    def action_type(self) -> str:
        return str(self._detail().get("action_type") or "CREATE")

    @action_type.setter
    def action_type(self, value: str) -> None:
        self._set_detail(action_type=value)

    @property
    def lineage_key(self) -> str | None:
        value = self._detail().get("lineage_key")
        return str(value) if value else None

    @lineage_key.setter
    def lineage_key(self, value: str | None) -> None:
        self._set_detail(lineage_key=value)

    @property
    def source_case_id(self) -> int | None:
        # P0-01：候选单的 resource_id 是 CaseCandidate.id，绝不能当作 TestCase.id 使用。
        if str(self.resource_type) == "case_candidate":
            return None
        return int(self.resource_id) if self.resource_id is not None else None

    @source_case_id.setter
    def source_case_id(self, value: int | None) -> None:
        self.resource_id = int(value) if value is not None else None
        if value is not None:
            self.resource_type = "test_case"

    @property
    def source_candidate_id(self) -> int | None:
        value = self._detail().get("source_candidate_id")
        return int(value) if value is not None else None

    @source_candidate_id.setter
    def source_candidate_id(self, value: int | None) -> None:
        self._set_detail(source_candidate_id=value)

    @property
    def source_revision_version(self) -> int | None:
        return self.source_version

    @source_revision_version.setter
    def source_revision_version(self, value: int | None) -> None:
        self.source_version = value

    @property
    def source_snapshot(self) -> dict[str, Any]:
        value = self._detail().get("source_snapshot")
        return value if isinstance(value, dict) else {}

    @source_snapshot.setter
    def source_snapshot(self, value: dict[str, Any]) -> None:
        self._set_detail(source_snapshot=value)

    @property
    def gate_report(self) -> dict[str, Any] | None:
        value = self._detail().get("gate_report")
        return value if isinstance(value, dict) else None

    @gate_report.setter
    def gate_report(self, value: dict[str, Any] | None) -> None:
        self._set_detail(gate_report=value)

    @property
    def evidence_snapshot(self) -> dict[str, Any] | None:
        value = self._detail().get("evidence_snapshot")
        return value if isinstance(value, dict) else None

    @evidence_snapshot.setter
    def evidence_snapshot(self, value: dict[str, Any] | None) -> None:
        self._set_detail(evidence_snapshot=value)

    @property
    def attached_trace_uid(self) -> str | None:
        value = self._detail().get("attached_trace_uid")
        return str(value) if value else None

    @attached_trace_uid.setter
    def attached_trace_uid(self, value: str | None) -> None:
        self._set_detail(attached_trace_uid=value)

    @property
    def target_case_id(self) -> int | None:
        value = self._detail().get("target_case_id")
        if value is None:
            value = self.result_resource_id
        return int(value) if value is not None else None

    @target_case_id.setter
    def target_case_id(self, value: int | None) -> None:
        self.result_resource_id = int(value) if value is not None else None
        self._set_detail(target_case_id=value)

    @property
    def submitted_by(self) -> str:
        return self.requested_by_name

    @submitted_by.setter
    def submitted_by(self, value: str) -> None:
        self.requested_by_name = value

    @property
    def reviewed_by(self) -> str | None:
        return self.reviewer_name

    @reviewed_by.setter
    def reviewed_by(self, value: str | None) -> None:
        self.reviewer_name = value


__all__ = ["ApprovalRequest"]
