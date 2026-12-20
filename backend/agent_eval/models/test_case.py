"""测试用例与变更审计快照。"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from agent_eval.db.base import Base, StrictProjectScopedMixin, TimestampMixin, now


class TestCase(Base, TimestampMixin, StrictProjectScopedMixin):
    """多形态测试用例。"""

    __tablename__ = "test_case"
    __table_args__ = (
        # AUDIT-047：与迁移 b7d1f4a2c9e8 对齐——用例编号只在项目内唯一。
        Index("uq_test_case_project_code", "project_id", "code", unique=True),
        Index("ix_test_case_type_status", "case_type", "status"),
        Index("ix_test_case_env", "environment_id"),
        Index("ix_test_case_grading", "grading_mode", "input_type", "review_status"),
        Index("ix_test_case_active_updated", "deleted_at", "updated_at", "id"),
        Index("ix_test_case_sim_tpl", "simulator_template_id"),
        Index("ix_test_case_judge_tpl", "judge_template_id"),
        # Phase 4：同域 Dev/QA 配对锚点；按项目内唯一性检索。
        Index("ix_test_case_project_lineage", "project_id", "lineage_key"),
        # 多租户阶段空间：用例列表按「项目 + 未删除 + 更新时间 + id」翻页
        # （迁移 b7d1f4a2c9e8 引入，ORM 必须同步声明，否则 autogenerate 会误生成 drop_index）
        Index(
            "ix_test_case_project_active_updated",
            "project_id",
            "deleted_at",
            "updated_at",
            "id",
        ),
        # 多租户阶段空间：导入去重按「项目 + 去重指纹」
        Index("ix_test_case_project_dedupe", "project_id", "dedupe_hash"),
        # ARCH-010：自定义字段 JSONB 检索（多选 @> 命中 GIN）。
        Index(
            "ix_test_case_custom_fields_gin",
            "custom_fields",
            postgresql_using="gin",
            postgresql_ops={"custom_fields": "jsonb_path_ops"},
        ),
        # 多轮治理：按项目 + 套件轨道 / 成对设防组快速过滤与聚合
        Index("ix_test_case_project_mt_track", "project_id", "suite_track", "mt_domain"),
        Index("ix_test_case_project_pair_group", "project_id", "pair_group_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, comment="用例编号")
    name: Mapped[str] = mapped_column(String(200), nullable=False, comment="用例名称")
    description: Mapped[str | None] = mapped_column(Text)
    case_type: Mapped[str] = mapped_column(String(32), nullable=False, default="SINGLE")
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    priority: Mapped[str] = mapped_column(String(16), default="P1")
    tags: Mapped[list | None] = mapped_column(JSON, comment="业务域标签")

    environment_id: Mapped[int | None] = mapped_column(
        ForeignKey("environment.id", ondelete="SET NULL"), nullable=True
    )
    # ---- ARCH-010：团队自由定义扩展字段字典 ----
    custom_fields: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
        server_default="{}",
        comment="自定义字段值字典（key 来自 case_field_definition）",
    )

    # ---- 请求变量 ----
    request_variables: Mapped[dict | None] = mapped_column(
        JSON, comment='用例级请求变量，如 {"user_id":"13800138000"}'
    )
    session_mode: Mapped[str] = mapped_column(
        String(24),
        default="INHERIT",
        comment="已废弃：会话方式统一由执行环境决定，保留列兼容历史数据",
    )

    # ---- 单轮 ----
    query: Mapped[str | None] = mapped_column(Text, comment="固定输入问题")
    expected_answer: Mapped[str | None] = mapped_column(Text, comment="预期口径/数值")
    expected_rules: Mapped[dict | None] = mapped_column(JSON, comment="规则硬校验配置")

    # ---- 静态多轮 ----
    turns: Mapped[list | None] = mapped_column(
        JSON, comment='[{"index":1,"query":"...","expected_rules":{...}}]'
    )
    session_expected: Mapped[dict | None] = mapped_column(JSON, comment="会话级最终预期")
    fail_fast: Mapped[bool] = mapped_column(Boolean, default=False, comment="单轮失败立即中断")

    # ---- 动态多轮 ----
    user_goal: Mapped[str | None] = mapped_column(Text, comment="核心测试目标")
    initial_query: Mapped[str | None] = mapped_column(Text, comment="首轮破冰问题")
    persona_description: Mapped[str | None] = mapped_column(Text, comment="用户画像")
    hidden_context: Mapped[list | None] = mapped_column(
        JSON, comment='[{"key":"order_no","content":"...","release_hint":"..."}]'
    )
    max_turns: Mapped[int] = mapped_column(Integer, default=5, comment="最大交互轮次")
    terminate_conditions: Mapped[dict | None] = mapped_column(JSON, comment="提前终止条件")

    # ---- Prompt 引用 ----
    simulator_template_id: Mapped[int | None] = mapped_column(
        ForeignKey("prompt_template.id", ondelete="SET NULL"), nullable=True
    )
    simulator_template_strategy: Mapped[str] = mapped_column(String(16), default="LATEST")
    simulator_template_version: Mapped[int | None] = mapped_column(Integer)
    judge_template_id: Mapped[int | None] = mapped_column(
        ForeignKey("prompt_template.id", ondelete="SET NULL"), nullable=True
    )
    judge_template_strategy: Mapped[str] = mapped_column(String(16), default="LATEST")
    judge_template_version: Mapped[int | None] = mapped_column(Integer)
    prompt_overrides: Mapped[dict | None] = mapped_column(JSON, comment="单用例局部覆写正文")

    # ---- 模型与裁决 ----
    judge_model_ids: Mapped[list | None] = mapped_column(JSON, comment="多裁判模型 id 列表")
    judge_strategy: Mapped[str] = mapped_column(String(16), default="AVG")
    pass_threshold: Mapped[float | None] = mapped_column(Float, comment="通过分数线")

    # ---- 版本 ----
    current_version: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[str | None] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    # R-02：软删除前的原状态，恢复时还原；历史数据为空时按 ACTIVE 兜底。
    deleted_from_status: Mapped[str | None] = mapped_column(
        String(16), comment="软删除前的原状态（DRAFT/ACTIVE/DISABLED）"
    )

    # ---- 答案契约判分（P0）----
    grading_mode: Mapped[str] = mapped_column(
        String(16), default="LEGACY", comment="LEGACY / ANSWER_CONTRACT"
    )
    input_type: Mapped[str] = mapped_column(
        String(24), default="CLEAR", comment="输入形态，见 InputType"
    )
    as_of: Mapped[str | None] = mapped_column(
        String(32), comment="冻结时间（账期/日期），保证时间相关问题可复现"
    )
    snapshot_id: Mapped[str | None] = mapped_column(String(64), comment="数据快照标识")
    answer_envelope: Mapped[dict | None] = mapped_column(
        JSON, comment="Must / May / MustNot 答案接受包络"
    )
    response_contract: Mapped[dict | None] = mapped_column(
        JSON, comment="非清晰输入的允许行为契约"
    )
    plan_spec: Mapped[dict | None] = mapped_column(JSON, comment="能力集合与预算（仅诊断）")
    risk_level: Mapped[str] = mapped_column(String(8), default="LOW", comment="LOW / HIGH")
    owner: Mapped[str | None] = mapped_column(String(64), comment="用例负责人")
    review_status: Mapped[str] = mapped_column(
        String(16), default="NOT_REQUIRED", comment="审核状态"
    )
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    dataset_version: Mapped[str | None] = mapped_column(String(32), default="v1")
    dedupe_hash: Mapped[str | None] = mapped_column(String(64), comment="去重指纹")

    # ---- Phase 4：开发/测试用例血缘与层级 ----
    lineage_key: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
        default=lambda: uuid.uuid4().hex,
        comment="同 AgentDomain 内 Dev/QA 配对锚点（UUIDv4）",
    )
    upstream_case_id: Mapped[int | None] = mapped_column(
        ForeignKey("test_case.id", ondelete="SET NULL"),
        nullable=True,
        comment="Dev 用例指向的 QA 对应用例 ID",
    )
    upstream_revision_version: Mapped[int | None] = mapped_column(
        Integer, comment="已同步/晋级对齐的 QA TestCaseRevision.version"
    )
    case_tier: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="DEV_WORKING",
        server_default="DEV_WORKING",
        comment="DEV_WORKING / QA_BASELINE / QA_GOLDEN",
    )
    origin_type: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="MANUAL",
        server_default="MANUAL",
        comment="MANUAL / PULLED_FROM_QA / PROMOTED_FROM_DEV / MINED_FROM_TRACE",
    )

    # ---- 多轮评测治理（只读客服多轮 Phase 1）----
    mt_domain: Mapped[str | None] = mapped_column(
        String(24),
        nullable=True,
        comment="多轮能力域：CONVERGENCE / CONTEXT_KNOWLEDGE / STANCE_POLICY / TOOL_RETRIEVAL",
    )
    suite_track: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        comment="双轨套件：REGRESSION（回归守门）/ CAPABILITY（能力爬坡）",
    )
    pair_group_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="成对防偏科组标识（同组关联正/反两条用例）",
    )
    pair_polarity: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        comment="成对极性：POSITIVE（正向该做）/ NEGATIVE（反向不该做）",
    )

    revisions: Mapped[list[TestCaseRevision]] = relationship(
        back_populates="case", cascade="all, delete-orphan", lazy="noload"
    )


class TestCaseRevision(Base, StrictProjectScopedMixin):
    """用例不可变版本快照（创建/编辑/导入/回滚）。"""

    __tablename__ = "test_case_revision"
    __table_args__ = (
        UniqueConstraint("case_id", "version", name="uq_test_case_revision_version"),
        Index("ix_revision_case_created", "case_id", "created_at"),
        # 多租户阶段空间：版本回查按「项目 + 用例 + 创建时间」（迁移 b7d1f4a2c9e8）
        Index(
            "ix_test_case_revision_project_case",
            "project_id",
            "case_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[int] = mapped_column(
        ForeignKey("test_case.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    change_type: Mapped[str] = mapped_column(String(16), nullable=False, default="UPDATE")
    operator: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    summary: Mapped[str | None] = mapped_column(String(512), comment="变更摘要")
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False, comment="完整用例配置快照")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)

    case: Mapped[TestCase] = relationship(back_populates="revisions")
