"""Dev → QA 用例晋级单（域级跨项目血缘表）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, TimestampMixin


class CasePromotion(Base, TimestampMixin):
    """一次 Dev → QA 晋级申请，固化提单快照、门禁报告与评审结论。

    该表不属于普通 L3 单项目表：同域 Dev/QA 双方都必须能读取同一条晋级单。
    RLS 策略允许 ``source_project_id`` 或 ``target_project_id`` 匹配当前项目。
    """

    __tablename__ = "case_promotion"
    __table_args__ = (
        Index("ix_case_promotion_source_status", "source_project_id", "status", "created_at"),
        Index("ix_case_promotion_target_status", "target_project_id", "status", "created_at"),
        Index("ix_case_promotion_source_case", "source_case_id"),
        Index(
            "ix_case_promotion_domain_dir_status",
            "domain_id",
            "direction",
            "status",
        ),
        Index(
            "uq_case_promotion_pending_case",
            "source_project_id",
            "target_project_id",
            "source_case_id",
            unique=True,
            postgresql_where=text(
                "status = 'PENDING_REVIEW' AND source_case_id IS NOT NULL"
            ),
        ),
        Index(
            "uq_case_promotion_pending_candidate",
            "source_project_id",
            "target_project_id",
            "source_candidate_id",
            unique=True,
            postgresql_where=text(
                "status = 'PENDING_REVIEW' AND source_candidate_id IS NOT NULL"
            ),
        ),
        # ARCH-001 §4.3 防线 3：同血缘同一时刻仅允许 1 张在途流转单（不分方向）
        Index(
            "uq_case_promotion_domain_lineage_pending",
            "domain_id",
            "lineage_key",
            unique=True,
            postgresql_where=text(
                "status = 'PENDING_REVIEW' AND lineage_key IS NOT NULL"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    domain_id: Mapped[int] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    source_project_id: Mapped[int] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True
    )
    target_project_id: Mapped[int] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_case_id: Mapped[int | None] = mapped_column(
        ForeignKey("test_case.id", ondelete="CASCADE"), nullable=True
    )
    source_candidate_id: Mapped[int | None] = mapped_column(
        ForeignKey("case_candidate.id", ondelete="SET NULL"), nullable=True
    )
    direction: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="DEV_TO_QA",
        server_default="DEV_TO_QA",
        comment="DEV_TO_QA / QA_TO_DEV",
    )
    attached_trace_uid: Mapped[str | None] = mapped_column(
        String(64), comment="QA_TO_DEV 附带的失败调用链 trace_uid"
    )
    source_revision_version: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="提单时锁死的源版本号"
    )
    source_snapshot: Mapped[dict] = mapped_column(
        JSON, nullable=False, comment="提单瞬间完整用例快照（不可变）"
    )
    target_case_id: Mapped[int | None] = mapped_column(
        ForeignKey("test_case.id", ondelete="SET NULL"), nullable=True
    )
    action_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="CREATE", comment="CREATE / UPDATE"
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="PENDING_REVIEW",
        comment="GATE_FAILED / PENDING_REVIEW / APPROVED / CHANGES_REQUESTED / REJECTED / WITHDRAWN",
    )
    gate_report: Mapped[dict | None] = mapped_column(JSON, comment="四道门禁结构化报告")
    evidence_snapshot: Mapped[dict | None] = mapped_column(
        JSON, comment="提单时固化的开发侧最近通过执行摘要"
    )
    submit_note: Mapped[str | None] = mapped_column(Text)
    submitted_by: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewer_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    review_comment: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, comment="评审时间（naive，R14）")
    # ARCH-001 §4.3：同血缘双向单在途锁；首次流转落值，往返流转沿用同一血缘
    lineage_key: Mapped[str | None] = mapped_column(
        String(64), comment="与 test_case.lineage_key 对齐的流转血缘键"
    )
