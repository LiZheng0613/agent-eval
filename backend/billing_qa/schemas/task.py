"""任务与执行 Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from billing_qa.core.schedule_time import (
    normalize_local,
    normalize_weekdays,
    parse_time_text,
)
from billing_qa.models.enums import ExecutionIssueType, TaskScheduleType
from billing_qa.schemas.case import CaseExecutionItem
from billing_qa.schemas.common import ORMModel


class TaskCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    environment_id: int | None = None
    # SELECTED：按 case_ids 执行；ALL_ACTIVE：忽略 case_ids，跨分页执行用例库全部启用用例
    case_scope: Literal["SELECTED", "ALL_ACTIVE"] = "SELECTED"
    case_ids: list[int] = Field(default_factory=list)
    concurrency: int = Field(default=3, ge=1, le=20)
    qps_limit: float = Field(default=5.0, gt=0, le=100)
    retry_on_env_error: bool = True
    max_env_retries: int = Field(default=2, ge=0, le=10)
    retry_backoff_seconds: float = Field(default=3.0, ge=0, le=60)
    # 执行异常自动重试：覆盖环境故障与平台内部异常；业务失败（FAIL/轮次超限等）不重试。
    # 未传时回退到旧的 retry_on_env_error / max_env_retries，兼容旧客户端。
    retry_on_error: bool | None = None
    max_error_retries: int | None = Field(default=None, ge=0, le=10)
    # LLM 裁决判失败时，在同一会话内追问被测 Agent 自检原因（追问自检）
    enable_self_check: bool = False
    # 执行方式：立即 / 指定时间一次 / 每天 / 每周
    schedule_type: TaskScheduleType = TaskScheduleType.IMMEDIATE
    scheduled_at: datetime | None = Field(default=None, description="指定时间执行的时间点")
    schedule_time: str | None = Field(default=None, max_length=5, description="周期时刻 HH:MM")
    schedule_weekdays: list[int] = Field(
        default_factory=list, description="每周执行的星期，1=周一 … 7=周日"
    )
    repeat_rounds: int = Field(
        default=1, ge=1, le=20, description="连续执行轮数（含第一轮），上一轮结束后自动开始下一轮"
    )
    auto_start: bool = True

    @model_validator(mode="after")
    def _validate_schedule(self) -> TaskCreate:
        if self.schedule_type == TaskScheduleType.SCHEDULED:
            moment = normalize_local(self.scheduled_at)
            if moment is None:
                raise ValueError("指定时间执行必须填写执行时间")
            if moment <= datetime.now():
                raise ValueError("指定执行时间必须晚于当前时间")
            self.scheduled_at = moment
            self.schedule_time = None
            self.schedule_weekdays = []
        elif self.schedule_type in {TaskScheduleType.DAILY, TaskScheduleType.WEEKLY}:
            if not self.schedule_time:
                raise ValueError("周期执行必须填写执行时刻")
            try:
                parse_time_text(self.schedule_time)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            self.scheduled_at = None
            if self.schedule_type == TaskScheduleType.WEEKLY:
                try:
                    self.schedule_weekdays = normalize_weekdays(self.schedule_weekdays)
                except ValueError as exc:
                    raise ValueError(str(exc)) from exc
            else:
                self.schedule_weekdays = []
        else:
            self.scheduled_at = None
            self.schedule_time = None
            self.schedule_weekdays = []
        return self


class TaskScheduleUpdate(BaseModel):
    """调整定时计划：执行方式、时间点、星期与启停。"""

    schedule_type: TaskScheduleType | None = None
    scheduled_at: datetime | None = None
    schedule_time: str | None = Field(default=None, max_length=5)
    schedule_weekdays: list[int] | None = None
    active: bool | None = None


class TaskOut(ORMModel):
    id: int
    code: str
    name: str
    description: str | None
    status: str
    control_state: str
    environment_id: int | None
    case_ids: list
    total_cases: int
    finished_cases: int
    pass_count: int
    fail_count: int
    error_count: int
    max_turns_count: int
    concurrency: int
    qps_limit: float
    retry_on_env_error: bool
    max_env_retries: int
    retry_backoff_seconds: float
    retry_on_error: bool = True
    max_error_retries: int = 2
    enable_self_check: bool = False
    schedule_type: str
    scheduled_at: datetime | None
    schedule_time: str | None
    schedule_weekdays: list | None
    next_run_at: datetime | None
    last_run_at: datetime | None
    schedule_active: bool
    schedule_source_id: int | None
    repeat_rounds: int = 1
    round_index: int = 1
    created_by: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    summary: dict | None
    error_message: str | None
    environment_name: str | None = None
    # 周期计划已派生的执行次数（非计划任务恒为 0）
    run_count: int = 0
    # 未完成用例数（未执行 / 执行中 / 已终止），用于判断是否可续做
    unfinished_cases: int = 0
    # 正在排队或执行中的单用例重试（用例 id 列表）
    retrying_cases: list[int] = Field(default_factory=list)


class CaseRetryRequest(BaseModel):
    """批量提交指定用例重试。"""

    case_ids: list[int] = Field(
        min_length=1, max_length=500, description="要重试的用例 id 列表"
    )


class CaseRetrySkipped(BaseModel):
    case_id: int
    reason: str


class CaseRetryResult(BaseModel):
    """批量重试的受理结果：未通过校验的用例单独返回原因。"""

    accepted: list[int] = Field(default_factory=list)
    skipped: list[CaseRetrySkipped] = Field(default_factory=list)
    retrying_cases: list[int] = Field(default_factory=list)
    message: str


class RetryCandidateGroup(BaseModel):
    """按执行状态聚合的可重试用例。"""

    status: str
    case_ids: list[int] = Field(default_factory=list)


class TaskRetryCandidates(BaseModel):
    """批次内可重试用例清单，供前端「按状态勾选」。"""

    groups: list[RetryCandidateGroup] = Field(default_factory=list)
    total: int = 0
    retrying_cases: list[int] = Field(default_factory=list)


class StatusDistribution(BaseModel):
    PASS: int = 0
    FAIL: int = 0
    ERROR: int = 0
    MAX_TURNS_EXCEEDED: int = 0
    REPETITION_ABORT: int = 0
    ABORTED: int = 0
    RUNNING: int = 0
    PENDING: int = 0


class TaskRunSummary(BaseModel):
    """周期计划的历次执行聚合统计。"""

    total_runs: int = 0
    completed: int = 0
    failed: int = 0
    aborted: int = 0
    running: int = 0
    pending: int = 0
    pass_count: int = 0
    finished_cases: int = 0
    total_cases: int = 0
    pass_rate: float = 0.0


class TaskRunsPage(BaseModel):
    items: list[TaskOut]
    total: int
    page: int
    page_size: int
    summary: TaskRunSummary


class TaskMetrics(BaseModel):
    task_id: int
    status: str
    control_state: str
    total_cases: int
    finished_cases: int
    progress: float
    status_distribution: StatusDistribution
    pass_rate: float
    avg_score: float = 0.0
    avg_ttft_ms: float
    avg_latency_ms: float
    p95_latency_ms: float
    avg_turns: float
    simulator_tokens: int
    judge_tokens: int
    total_tokens: int
    env_retry_count: int = 0
    retry_count: int = 0
    eta_seconds: float | None
    elapsed_seconds: float
    throughput_per_minute: float


class TaskProgressEvent(BaseModel):
    type: str = "progress"
    task_id: int
    status: str
    control_state: str
    progress: float
    finished_cases: int
    total_cases: int
    pass_count: int
    fail_count: int
    error_count: int
    max_turns_count: int
    metrics: TaskMetrics | None = None
    execution: CaseExecutionItem | None = None
    # 排队中或执行中的单用例重试（仅 status / snapshot 事件携带）
    retrying_cases: list[int] | None = None
    message: str | None = None
    timestamp: datetime


class TurnTraceOut(ORMModel):
    id: int
    turn_index: int
    query: str
    input_source: str
    simulator_thought: str | None
    simulator_status: str | None
    hidden_context_released: list | None
    rendered_prompt: str | None
    request_payload: dict | None
    response_raw: dict | None
    final_answer: str | None
    session_id: str | None
    intent: str | None
    generated_sql: str | None
    api_params: dict | None
    raw_db_data: dict | None
    tool_calls: list | None = None
    evidence: list | None = None
    ttft_ms: float | None
    latency_ms: float | None
    rule_check: dict | None
    simulator_prompt_tokens: int
    simulator_completion_tokens: int
    created_at: datetime


class JudgeResultOut(ORMModel):
    id: int
    model_config_id: int | None
    model_name: str
    pass_flag: bool
    total_score: float
    dimension_scores: dict | None
    error_tags: list | None
    reason: str | None
    raw_response: dict | None
    judge_prompt: str | None
    prompt_tokens: int
    completion_tokens: int
    created_at: datetime


class ExecutionAnnotationUpdate(BaseModel):
    """人工标记执行结果：问题归属 + 根因 + 说明。

    三项全部留空表示清除标记（``marked_by`` / ``marked_at`` 一并清空）。
    """

    manual_issue_type: ExecutionIssueType | None = None
    manual_root_cause: str | None = Field(default=None, max_length=300)
    manual_note: str | None = Field(default=None, max_length=4000)

    @field_validator("manual_issue_type", mode="before")
    @classmethod
    def _normalize_issue_type(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("manual_root_cause", "manual_note", mode="before")
    @classmethod
    def _trim_text(cls, value: Any) -> Any:
        if isinstance(value, str):
            text = value.strip()
            return text or None
        return value


class ExecutionListItem(BaseModel):
    id: int
    task_id: int | None
    task_name: str | None = None
    case_id: int
    case_code: str | None = None
    case_name: str | None = None
    case_version: int
    source: str
    status: str
    attempt_no: int = 1
    attempt_count: int = 1
    error_kind: str | None = None
    pass_flag: bool | None
    total_score: float | None
    termination_status: str | None
    turns_used: int
    latency_ms: float | None
    ttft_ms: float | None
    simulator_tokens: int
    judge_tokens: int
    grading_mode: str | None = None
    lucky_pass: bool | None = None
    root_cause: str | None = None
    # 人工标记：问题归属 / 根因 / 说明 / 标记人和时间
    manual_issue_type: str | None = None
    manual_root_cause: str | None = None
    manual_note: str | None = None
    marked_by: str | None = None
    marked_at: datetime | None = None
    started_at: datetime
    finished_at: datetime | None


class ExecutionPassRate(BaseModel):
    """时间窗内的执行通过率（大盘「最近执行通过率」）。"""

    window_hours: int
    total: int
    measured: int
    passed: int
    pass_rate: float | None


class ExecutionDetail(ExecutionListItem):
    environment_id: int | None
    # 本次执行实际使用的环境名称（任务指定环境优先于用例绑定环境）
    environment_name: str | None = None
    max_turns: int | None
    simulator_template_version: int | None
    judge_template_version: int | None
    rule_result: dict | None
    judge_result: dict | None
    error_message: str | None
    case_snapshot: dict
    trace_uid: str
    turns: list[TurnTraceOut]
    judges: list[JudgeResultOut]
    answer_grading: dict | None = None
    fact_results: list | None = None
    diagnostics: dict | None = None
    grader_version: str | None = None
    as_of: str | None = None
    # 失败追问自检结果（状态 / 触发原因 / 会话 / Prompt / Agent 结论）
    self_check: dict | None = None
    raw_request_response: list[dict[str, Any]] = Field(default_factory=list)
