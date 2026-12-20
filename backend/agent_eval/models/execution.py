"""执行记录、轮次轨迹与裁判结果。"""

from __future__ import annotations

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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from agent_eval.db.base import Base, StrictProjectScopedMixin, now


class ExecutionRecord(Base, StrictProjectScopedMixin):
    """单条用例的一次执行（绑定执行时的 case_version 快照）。"""

    __tablename__ = "execution_record"
    __table_args__ = (
        Index("ix_execution_case_started", "case_id", "started_at"),
        Index("ix_execution_case_id", "case_id", "id"),
        Index("ix_execution_task_status", "task_id", "status"),
        Index("ix_execution_trace_uid", "trace_uid", unique=True),
        # 「每用例最新一次」（max(id) GROUP BY case_id）与单用例 top-1 的
        # 覆盖索引：尾列 id 让聚合与 ORDER BY id DESC 走 index-only scan
        Index("ix_execution_task_case", "task_id", "case_id", "id"),
        # 处理视图按“任务 + 状态 + 用例”取每个用例的最新一次失败执行
        Index("ix_execution_triage_latest", "task_id", "status", "case_id", "id"),
        # 大盘通过率 / 时延 / 趋势等全窗口聚合按时间窗过滤
        Index("ix_execution_started", "started_at"),
        # 数据清理按完成时间筛选过期执行
        Index("ix_execution_finished", "finished_at"),
        # Phase 3：用例级抢占队列与租约扫描（部分索引，避免整表膨胀）
        Index(
            "ix_exec_claim_queue",
            "project_stage",
            "id",
            postgresql_where=text("status = 'QUEUED'"),
        ),
        # R2 FINAL-19：按项目 LATERAL 限流抢占（迁移 c3f7a9e1d5b2，CONCURRENTLY 创建）
        Index(
            "ix_exec_claim_queue_project",
            "project_id",
            "id",
            postgresql_where=text("status = 'QUEUED'"),
        ),
        Index(
            "ix_exec_lease_scan",
            "status",
            "lease_until",
            postgresql_where=text("status = 'RUNNING'"),
        ),
        # ARCH-006 §4.2：异步回填秒级扫描的极轻部分索引
        Index(
            "ix_execution_telemetry_due",
            "telemetry_status",
            "telemetry_next_retry_at",
            postgresql_where=text("telemetry_status IN ('PENDING', 'PARTIAL')"),
        ),
        # 多租户阶段空间：项目维度执行列表 / 任务看板 / 用例时间线
        # （迁移 b7d1f4a2c9e8 引入，ORM 必须同步声明，否则 autogenerate 会误生成 drop_index）
        Index(
            "ix_execution_project_task_status",
            "project_id",
            "task_id",
            "status",
        ),
        Index(
            "ix_execution_project_case_started",
            "project_id",
            "case_id",
            "started_at",
        ),
        Index("ix_execution_project_finished", "project_id", "finished_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trace_uid: Mapped[str] = mapped_column(String(36), nullable=False, comment="追踪 UUID")
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("batch_task.id", ondelete="CASCADE"), nullable=True
    )
    case_id: Mapped[int] = mapped_column(
        ForeignKey("test_case.id", ondelete="CASCADE"), nullable=False
    )
    case_version: Mapped[int] = mapped_column(Integer, nullable=False, comment="执行时的用例版本")
    case_snapshot: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True),
        nullable=True,
        comment="执行时用例全量快照（新数据落 .json.zst，PG 保留 NULL 供版本表回查）",
    )
    environment_id: Mapped[int | None] = mapped_column(
        ForeignKey("environment.id", ondelete="SET NULL"), nullable=True
    )
    source: Mapped[str] = mapped_column(String(16), default="BATCH")
    status: Mapped[str] = mapped_column(String(32), default="ERROR")
    attempt_no: Mapped[int] = mapped_column(
        Integer, default=1, comment="第几次尝试（环境类失败自动重试时递增）"
    )
    error_kind: Mapped[str | None] = mapped_column(
        String(64), comment="错误分类：ENV/LLM/BUSINESS/GRADING_UNVERIFIED/CONTRACT_UNVERIFIED/JUDGE_UNAVAILABLE，空表示无异常"
    )
    pass_flag: Mapped[bool | None] = mapped_column(Boolean)
    total_score: Mapped[float | None] = mapped_column(Float)
    termination_status: Mapped[str | None] = mapped_column(String(32))
    turns_used: Mapped[int] = mapped_column(Integer, default=0)
    max_turns: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[float | None] = mapped_column(Float, comment="整体耗时")
    ttft_ms: Mapped[float | None] = mapped_column(Float, comment="平均首字延迟")
    simulator_tokens: Mapped[int] = mapped_column(Integer, default=0)
    judge_tokens: Mapped[int] = mapped_column(Integer, default=0)
    simulator_template_version: Mapped[int | None] = mapped_column(Integer)
    judge_template_version: Mapped[int | None] = mapped_column(Integer)
    rule_result: Mapped[dict | None] = mapped_column(JSON, comment="规则硬校验结果")
    judge_result: Mapped[dict | None] = mapped_column(JSON, comment="聚合裁决结果")
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    # ---- 答案契约判分结果（P0）----
    grading_mode: Mapped[str | None] = mapped_column(String(16), comment="执行时的判分模式")
    answer_grading: Mapped[dict | None] = mapped_column(JSON, comment="答案契约判分明细")
    fact_results: Mapped[list | None] = mapped_column(JSON, comment="事实级结果冗余副本")
    diagnostics: Mapped[dict | None] = mapped_column(JSON, comment="轨迹诊断（0 权重）")
    lucky_pass: Mapped[bool | None] = mapped_column(Boolean, comment="答案对但路径无效")
    root_cause: Mapped[str | None] = mapped_column(String(32), comment="失败根因（仅诊断）")
    first_error_turn: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="多轮首次失守轮次（1..N）"
    )
    trajectory_flags: Mapped[list | None] = mapped_column(
        JSON,
        nullable=True,
        comment="冷盘异步轨迹审计产出的风险标列表（如 STALE_CACHE_SUSPECT）",
    )
    grader_version: Mapped[str | None] = mapped_column(String(32), comment="判分器版本")
    as_of: Mapped[str | None] = mapped_column(String(32), comment="执行时冻结时间")
    # ---- 失败追问自检（LLM 裁决失败后追问被测 Agent 的自检结论）----
    self_check: Mapped[dict | None] = mapped_column(
        JSON, comment="追问自检结果（状态/触发原因/会话/Prompt/结论）"
    )
    # ---- 人工标记（执行完成后由人工补充根因 / 问题归属，供复盘与导出）----
    manual_issue_type: Mapped[str | None] = mapped_column(
        String(16), comment="人工问题归属：CASE/SYSTEM/ENVIRONMENT/DATA/PROMPT/UNKNOWN"
    )
    manual_root_cause: Mapped[str | None] = mapped_column(
        String(300), comment="人工根因（自由文本）"
    )
    manual_note: Mapped[str | None] = mapped_column(Text, comment="人工标记说明")
    marked_by: Mapped[str | None] = mapped_column(String(64), comment="最近标记人")
    marked_at: Mapped[datetime | None] = mapped_column(DateTime, comment="最近标记时间")
    trace_blob_ref: Mapped[str | None] = mapped_column(
        String(512), comment="执行轨迹 .json.zst 相对路径（冷数据）"
    )
    # ---- Phase 3 用例级抢占与租约（R13：与 batch_task.run_token 解耦叠加）----
    claimed_by_worker_id: Mapped[str | None] = mapped_column(
        String(64), comment="当前抢占该用例的 Worker ID"
    )
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime, comment="用例级租约到期时间（naive，R14）"
    )
    reclaim_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
        comment="孤儿回收次数；达到上限收口 WORKER_LOST",
    )
    not_before: Mapped[datetime | None] = mapped_column(
        DateTime,
        comment="最早可认领时间（自动重试退避），NULL 表示立即可认领",
    )
    project_stage: Mapped[str | None] = mapped_column(
        String(16), comment="冗余项目阶段 DEV/QA，支持单表抢占免 JOIN"
    )
    # ---- ARCH-006 §4.2：外部调用链异步回填的 3 个极轻调度列（明细全入 .json.zst）----
    telemetry_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="NONE",
        server_default="NONE",
        comment="NONE / PENDING / PARTIAL / ENRICHED / FAILED",
    )
    telemetry_attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="异步回填已尝试次数",
    )
    telemetry_next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="下一次异步回填时间"
    )
    # 冷盘根键 telemetry 解压后挂载的临时属性（非数据库列）
    telemetry = None

    turns: Mapped[list[TurnTrace]] = relationship(
        back_populates="execution",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="TurnTrace.turn_index",
    )
    judges: Mapped[list[JudgeResult]] = relationship(
        back_populates="execution",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class TurnTrace(Base, StrictProjectScopedMixin):
    """轮次级全链路轨迹（输入/白盒/回复/校验）。"""

    __tablename__ = "turn_trace"
    __table_args__ = (
        Index("ix_turn_trace_exec_turn", "execution_id", "turn_index"),
        # 多租户阶段空间：按「项目 + 执行 + 轮次」回放轨迹（迁移 b7d1f4a2c9e8）
        Index(
            "ix_turn_trace_project_execution",
            "project_id",
            "execution_id",
            "turn_index",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    execution_id: Mapped[int] = mapped_column(
        ForeignKey("execution_record.id", ondelete="CASCADE"), nullable=False
    )
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)

    # ---- 输入层 ----
    query: Mapped[str] = mapped_column(Text, nullable=False, comment="本轮发送给被测系统的输入")
    input_source: Mapped[str] = mapped_column(String(16), default="STATIC", comment="STATIC/SIMULATOR/INITIAL")
    simulator_thought: Mapped[str | None] = mapped_column(Text, comment="模拟器思考轨迹")
    simulator_status: Mapped[str | None] = mapped_column(String(16), comment="CONTINUE/GOAL_ACHIEVED/GIVE_UP")
    hidden_context_released: Mapped[list | None] = mapped_column(JSON, comment="本轮释放的隐藏信息")
    rendered_prompt: Mapped[str | None] = mapped_column(Text, comment="渲染后的模拟器 Prompt")

    # ---- 请求/响应 ----
    request_payload: Mapped[dict | None] = mapped_column(JSON, comment="最终请求报文")
    response_raw: Mapped[dict | None] = mapped_column(JSON, comment="原始响应报文")
    final_answer: Mapped[str | None] = mapped_column(Text, comment="被测系统最终回复")
    session_id: Mapped[str | None] = mapped_column(String(128))

    # ---- 白盒 ----
    intent: Mapped[str | None] = mapped_column(String(256), comment="识别意图")
    generated_sql: Mapped[str | None] = mapped_column(Text, comment="生成 SQL")
    api_params: Mapped[dict | None] = mapped_column(JSON, comment="业务接口入参")
    raw_db_data: Mapped[dict | None] = mapped_column(JSON, comment="底层原始取数结果")
    tool_calls: Mapped[list | None] = mapped_column(
        JSON, comment="本轮全部工具调用（Cypher/SQL/API），仅诊断用途"
    )
    evidence: Mapped[list | None] = mapped_column(
        JSON, comment="事实账本：fact → value → 调用引用"
    )

    # ---- 性能与校验 ----
    ttft_ms: Mapped[float | None] = mapped_column(Float)
    latency_ms: Mapped[float | None] = mapped_column(Float)
    rule_check: Mapped[dict | None] = mapped_column(JSON, comment="单轮规则校验结果")
    simulator_prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    simulator_completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # ---- 轮次级判分（静态多轮逐轮裁决落库；单轮/动态多轮为 NULL）----
    judge_score: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="轮次级裁判总分（0-100）"
    )
    judge_pass: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, comment="轮次级综合通过判定（规则+裁判+红线）"
    )
    dimension_scores: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="轮次级四维评分"
    )
    error_tags: Mapped[list | None] = mapped_column(
        JSON, nullable=True, comment="轮次级错误归因标签"
    )
    judge_reason: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="轮次级裁判归因说明"
    )
    checkpoint_result: Mapped[dict | None] = mapped_column(
        JSON,
        nullable=True,
        comment="本轮在线检查点与冷盘异步轨迹审计结果",
    )
    # ---- 冷热剥离（Phase 2）：重型字段落 .json.zst，PG 仅保留轻量检索列 ----
    trace_blob_ref: Mapped[str | None] = mapped_column(
        String(512), comment="轮次重型字段所在执行轨迹相对路径"
    )
    payload_size_bytes: Mapped[int | None] = mapped_column(
        Integer, comment="执行轨迹压缩文件字节数"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    # ARCH-006：多轨数据仅存冷盘，hydrate 时挂载到内存临时属性（非数据库列）
    telemetry_tracks = None

    execution: Mapped[ExecutionRecord] = relationship(back_populates="turns")


class JudgeResult(Base, StrictProjectScopedMixin):
    """单裁判评分明细（支持多裁判交叉裁决）。"""

    __tablename__ = "judge_result"
    __table_args__ = (
        Index("ix_judge_result_execution", "execution_id"),
        # 多租户阶段空间：按「项目 + 执行」加载裁判明细（迁移 b7d1f4a2c9e8）
        Index("ix_judge_result_project_execution", "project_id", "execution_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    execution_id: Mapped[int] = mapped_column(
        ForeignKey("execution_record.id", ondelete="CASCADE"), nullable=False
    )
    model_config_id: Mapped[int | None] = mapped_column(
        ForeignKey("model_config.id", ondelete="SET NULL"), nullable=True
    )
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    pass_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    total_score: Mapped[float] = mapped_column(Float, default=0)
    dimension_scores: Mapped[dict | None] = mapped_column(JSON)
    error_tags: Mapped[list | None] = mapped_column(JSON)
    reason: Mapped[str | None] = mapped_column(Text, comment="裁判归因说明（CoT）")
    raw_response: Mapped[dict | None] = mapped_column(JSON)
    judge_prompt: Mapped[str | None] = mapped_column(Text, comment="渲染后的裁判 Prompt")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    turn_index: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="归属轮次（静态多轮逐轮裁决时为 1..N；会话级/单轮为 NULL）",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)

    execution: Mapped[ExecutionRecord] = relationship(back_populates="judges")
