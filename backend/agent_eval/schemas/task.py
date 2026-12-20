"""任务与执行 Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from agent_eval.core.schedule_time import (
    normalize_local,
    normalize_weekdays,
    parse_time_text,
    resolve_timezone,
)
from agent_eval.models.enums import ExecutionIssueType, TaskScheduleType
from agent_eval.schemas.case import CaseExecutionItem
from agent_eval.schemas.common import ORMModel
from agent_eval.services.engine.runtime_config import MAX_TASK_CONCURRENCY


def _normalize_timezone(value: str | None) -> str | None:
    """校验并规范化 IANA 时区名（P2-18）；为空返回 None。"""
    text = (value or "").strip()
    if not text:
        return None
    resolve_timezone(text)
    return text


class TaskCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    environment_id: int | None = None
    # SELECTED：按 case_ids 执行；ALL_ACTIVE：忽略 case_ids，跨分页执行用例库全部启用用例
    case_scope: Literal["SELECTED", "ALL_ACTIVE"] = "SELECTED"
    case_ids: list[int] = Field(default_factory=list)
    concurrency: int = Field(default=3, ge=1, le=MAX_TASK_CONCURRENCY)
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
    # P2-18：周期时刻所在的 IANA 时区（如 Asia/Shanghai）；为空按服务器本地时间
    schedule_timezone: str | None = Field(default=None, max_length=64)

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
            self.schedule_timezone = None
        elif self.schedule_type in {TaskScheduleType.DAILY, TaskScheduleType.WEEKLY}:
            if not self.schedule_time:
                raise ValueError("周期执行必须填写执行时刻")
            try:
                parse_time_text(self.schedule_time)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
            self.scheduled_at = None
            try:
                self.schedule_timezone = _normalize_timezone(self.schedule_timezone)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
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
            self.schedule_timezone = None
        return self


class TaskScheduleUpdate(BaseModel):
    """调整定时计划：执行方式、时间点、星期与启停。"""

    schedule_type: TaskScheduleType | None = None
    scheduled_at: datetime | None = None
    schedule_time: str | None = Field(default=None, max_length=5)
    schedule_weekdays: list[int] | None = None
    schedule_timezone: str | None = Field(default=None, max_length=64)
    active: bool | None = None

    @model_validator(mode="after")
    def _validate_plan_schedule_type(self) -> TaskScheduleUpdate:
        if self.schedule_type == TaskScheduleType.IMMEDIATE:
            raise ValueError("定时计划不支持调整为立即执行（IMMEDIATE）")
        if self.schedule_timezone is not None:
            try:
                self.schedule_timezone = _normalize_timezone(self.schedule_timezone)
            except ValueError as exc:
                raise ValueError(str(exc)) from exc
        return self


class TaskRuntimeUpdate(BaseModel):
    """运行中任务的动态配置：下一轮/下一次尝试立即生效。"""

    concurrency: int | None = Field(default=None, ge=1, le=MAX_TASK_CONCURRENCY)
    qps_limit: float | None = Field(default=None, gt=0, le=100)
    retry_on_error: bool | None = None
    max_error_retries: int | None = Field(default=None, ge=0, le=10)
    retry_on_env_error: bool | None = None
    max_env_retries: int | None = Field(default=None, ge=0, le=10)
    retry_backoff_seconds: float | None = Field(default=None, ge=0, le=60)
    enable_self_check: bool | None = None


class TaskBatchDeleteRequest(BaseModel):
    """批量删除任务入参：去重后逐条校验，不可删除的任务单独返回原因。"""

    ids: list[int] = Field(min_length=1, max_length=500)


class TaskBatchDeleteSkipped(BaseModel):
    task_id: int
    reason: str


class TaskBatchDeleteResult(BaseModel):
    deleted: int
    skipped: list[TaskBatchDeleteSkipped] = Field(default_factory=list)
    missing: list[int] = Field(default_factory=list)
    message: str


class TaskTelemetryRefreshResult(BaseModel):
    """批量任务级「重拉调用链」受理结果。

    ``queued`` 为已重新排入阶段 B 回填队列的执行数；``skipped_inflight`` 为仍在
    执行中（QUEUED / RUNNING）而被跳过的执行数；``background`` 表示仅同步轨道
    底座的冷盘标记仍在后台协程写入，记录会分批翻转为 PENDING。
    """

    task_id: int
    queued: int
    skipped_inflight: int = 0
    background: bool = False
    message: str


class TaskOut(ORMModel):
    id: int
    code: str
    name: str
    description: str | None
    status: str
    task_role: str = "RUN"
    available_actions: list[str] = Field(default_factory=list)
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
    schedule_timezone: str | None = None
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
    # 连续多轮/指定时间多轮计划的整条链聚合状态（非链根为 None）
    chain_status: str | None = None
    # 当前正在执行 / 排队的轮次任务 id（用于前端挂实时连接）
    active_run_id: int | None = None
    # 计划行当前正在执行/排队的派生批次状态（用于列表“运行中”口径）
    active_run_status: str | None = None
    # 已收口（完成 / 失败 / 终止）的轮次数
    chain_finished_rounds: int = 0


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
    project_id: int | None = None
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
    # 周期/多轮计划归属：前端可据此把新派生的轮次挂回计划详情
    schedule_source_id: int | None = None
    round_index: int | None = None
    repeat_rounds: int | None = None
    # 计划配置变化（启用 / 停用 / 调整时间 / 后台触发推进 next_run_at）
    schedule_active: bool | None = None
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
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
    # ---- 轮次级判分（静态多轮逐轮裁决；单轮/动态多轮/历史执行为 NULL）----
    judge_score: float | None = None
    judge_pass: bool | None = None
    dimension_scores: dict[str, float] | None = None
    error_tags: list[str] | None = None
    judge_reason: str | None = None
    checkpoint_result: dict[str, Any] | None = None
    created_at: datetime
    # ARCH-006：外部调用链多轨数据（冷盘解压后注入，PG 无对应列）
    telemetry_tracks: dict[str, Any] | None = None


class ExecutionProgressEvent(BaseModel):
    """单笔执行详情页的实时事件。

    事件只携带页面增量所需的数据，避免每次刷新都重拉整份执行详情：

    - ``snapshot``：建连快照，用于对账断线期间漏掉的轮次 / 终态；
    - ``phase``：执行阶段（等待 Agent / 模拟用户 / 裁判 / 自检），只更新提示文案；
    - ``turn``：新一轮已落库，携带完整轮次轨迹，前端直接追加；
    - ``status``：执行进入终态，携带结果摘要，前端随后只做一次最终对账。
    """

    type: str
    execution_id: int
    project_id: int | None = None
    status: str
    phase: str | None = None
    turn_index: int | None = None
    turns_used: int | None = None
    turn: TurnTraceOut | None = None
    pass_flag: bool | None = None
    total_score: float | None = None
    termination_status: str | None = None
    error_message: str | None = None
    self_check_status: str | None = None
    # 仅 snapshot 事件携带：用于判断断线期间是否漏了轮次
    max_turns: int | None = None
    turn_count: int | None = None
    timestamp: datetime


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
    turn_index: int | None = None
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
    owner: str | None = None
    case_version: int
    source: str
    status: str
    attempt_no: int = 1
    attempt_count: int = 1
    error_kind: str | None = None
    # R3-A19：REST 列表与 MCP compact 列表均返回真实错误信息
    error_message: str | None = None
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
    first_error_turn: int | None = None
    trajectory_flags: list[str] | None = None
    # 人工标记：问题归属 / 根因 / 说明 / 标记人和时间
    manual_issue_type: str | None = None
    manual_root_cause: str | None = None
    manual_note: str | None = None
    marked_by: str | None = None
    marked_at: datetime | None = None
    started_at: datetime
    finished_at: datetime | None
    # ARCH-006：外部调用链异步回填调度状态（仅 3 个轻量列）
    telemetry_status: str = "NONE"
    telemetry_attempts: int = 0
    telemetry_next_retry_at: datetime | None = None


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
    case_snapshot: dict | None = None
    trace_uid: str
    trace_expired: bool = False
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
    # ARCH-006：冷盘根键 telemetry（last_error / telemetry_meta）解压后回填
    telemetry: dict | None = None
