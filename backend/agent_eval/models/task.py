"""批量测试任务。"""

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
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, StrictProjectScopedMixin, TimestampMixin

PLAN_SCHEDULE_TYPES = {"SCHEDULED", "DAILY", "WEEKLY"}


class BatchTask(Base, TimestampMixin, StrictProjectScopedMixin):
    """一次批量回归任务。"""

    __tablename__ = "batch_task"
    __table_args__ = (
        Index("ix_batch_task_status", "status"),
        Index("ix_batch_task_role_status", "task_role", "status"),
        Index("ix_batch_task_created", "created_at"),
        # 数据清理按最近变更时间筛选已停止的历史计划
        Index("ix_batch_task_updated", "updated_at"),
        Index("ix_batch_task_next_run", "schedule_type", "next_run_at"),
        # 周期计划的历次执行、派生统计与调度器派发前检查都按此列过滤
        Index("ix_batch_task_schedule_source", "schedule_source_id"),
        Index("ix_batch_task_env", "environment_id"),
        # 多租户 1 级/2 级空间：项目内编号唯一 + 「项目 + 状态 + 创建时间」列表扫描
        # （迁移 b7d1f4a2c9e8 引入，ORM 必须同步声明，否则 autogenerate 会误生成 drop_index）
        Index("uq_batch_task_project_code", "project_id", "code", unique=True),
        Index(
            "ix_batch_task_project_status_created",
            "project_id",
            "status",
            "created_at",
        ),
        # 同一轮的上一轮只能派生一个下一轮，保证自愈/重试幂等
        Index(
            "ux_batch_task_round_prev",
            "round_prev_id",
            unique=True,
            postgresql_where=text("round_prev_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, comment="任务编号")
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    # PLAN：调度配置行，永不执行；RUN：可执行批次（含计划派生批次与每一轮）。
    task_role: Mapped[str] = mapped_column(
        String(8), default="RUN", server_default="RUN", nullable=False,
        comment="PLAN / RUN",
    )
    control_state: Mapped[str] = mapped_column(
        String(16), default="RUNNING", comment="RUNNING/ABORTING/ABORTED"
    )
    # 已请求启动的时间：用于区分「用户故意暂不启动」与「启动请求已发出但进程崩溃」。
    start_requested_at: Mapped[datetime | None] = mapped_column(DateTime)
    # 数据库级运行租约：防止多 loop/多实例同时进入同一任务的执行器。
    run_token: Mapped[str | None] = mapped_column(String(32))
    run_lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    environment_id: Mapped[int | None] = mapped_column(
        ForeignKey("environment.id", ondelete="SET NULL"), nullable=True
    )
    case_ids: Mapped[list] = mapped_column(JSON, nullable=False, comment="用例 id 列表")
    total_cases: Mapped[int] = mapped_column(Integer, default=0)
    finished_cases: Mapped[int] = mapped_column(Integer, default=0)
    pass_count: Mapped[int] = mapped_column(Integer, default=0)
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    max_turns_count: Mapped[int] = mapped_column(Integer, default=0)
    concurrency: Mapped[int] = mapped_column(Integer, default=3)
    qps_limit: Mapped[float] = mapped_column(Float, default=5.0)
    retry_on_env_error: Mapped[bool] = mapped_column(
        Boolean, default=True, comment="环境类失败是否自动重试"
    )
    max_env_retries: Mapped[int] = mapped_column(
        Integer, default=2, comment="环境类失败最大自动重试次数"
    )
    retry_backoff_seconds: Mapped[float] = mapped_column(
        Float, default=3.0, comment="失败重试基础退避秒数（指数递增）"
    )
    retry_on_error: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", comment="执行异常是否自动重试（含非环境异常）"
    )
    max_error_retries: Mapped[int] = mapped_column(
        Integer, default=2, server_default="2", comment="执行异常最大自动重试次数"
    )
    enable_self_check: Mapped[bool] = mapped_column(
        Boolean, default=False, comment="LLM 裁决失败时在同一会话追问被测 Agent 自检"
    )
    # ---------- 执行方式：立即 / 指定时间 / 每日 / 每周 ----------
    schedule_type: Mapped[str] = mapped_column(
        String(16), default="IMMEDIATE", comment="IMMEDIATE / SCHEDULED / DAILY / WEEKLY"
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="指定时间执行的一次性触发时间"
    )
    schedule_time: Mapped[str | None] = mapped_column(
        String(5), comment="周期执行的时刻，HH:MM"
    )
    schedule_weekdays: Mapped[list | None] = mapped_column(
        JSON, comment="每周执行的星期（1=周一 … 7=周日）"
    )
    schedule_timezone: Mapped[str | None] = mapped_column(
        String(64), comment="schedule_time 所在的 IANA 时区；为空按服务器本地时间"
    )
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, comment="下次触发时间")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, comment="最近一次触发时间")
    schedule_active: Mapped[bool] = mapped_column(
        Boolean, default=True, comment="定时计划是否继续触发"
    )
    schedule_source_id: Mapped[int | None] = mapped_column(
        ForeignKey("batch_task.id", ondelete="SET NULL"),
        comment="由哪个定时计划触发（周期任务每次生成新任务）",
    )
    repeat_rounds: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", comment="连续执行轮数（含第一轮）"
    )
    round_index: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", comment="当前任务属于第几轮"
    )
    round_prev_id: Mapped[int | None] = mapped_column(
        ForeignKey("batch_task.id", ondelete="SET NULL"),
        comment="连续轮次上一轮任务 id（用于幂等与自愈）",
    )

    created_by: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    summary: Mapped[dict | None] = mapped_column(JSON, comment="指标汇总快照")
    error_message: Mapped[str | None] = mapped_column(Text)


@event.listens_for(BatchTask, "before_insert")
def _derive_task_role(mapper, connection, target: BatchTask) -> None:
    """插入前按执行方式兜底推导身份，避免历史/测试写入 NULL 或错误角色。"""
    schedule_type = str(target.schedule_type or "IMMEDIATE")
    target.task_role = "PLAN" if schedule_type in PLAN_SCHEDULE_TYPES else "RUN"
