"""测试用例与变更审计 Schema。"""

from __future__ import annotations

import json
import math
import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_eval.models.enums import (
    CaseType,
    FactKind,
    GradingMode,
    InputType,
    JudgeStrategy,
    MultiTurnDomain,
    PairPolarity,
    SuiteTrack,
    TemplateStrategy,
)
from agent_eval.schemas.case_workbench import CaseExecStatOut
from agent_eval.schemas.common import ORMModel


def _fact_id() -> str:
    return f"f{uuid.uuid4().hex[:10]}"


# ---------------------------------------------------------------------- #
# 用例级请求变量校验
# ---------------------------------------------------------------------- #
_REQUEST_VARIABLE_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# 运行时由执行器注入，用例自定义同名变量会被无条件覆盖，因此直接拒绝以免静默失效
_RESERVED_REQUEST_VARIABLES = {"query", "history", "history_text", "turn", "timestamp_iso"}
_REQUEST_VARIABLES_LIMIT = 16 * 1024


def _number_to_text(value: Any) -> str:
    """把数字转成不带科学计数法的字符串，避免长号码丢精度或变形。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        return str(value)
    # 用 Decimal(repr(float)) 保留可逆的十进制表示，再以定点格式输出。
    text = format(Decimal(repr(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _normalize_request_variable_value(value: Any) -> Any:
    """递归把请求变量里的数字统一成字符串；布尔值保持布尔，便于模板按 JSON 渲染。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return _number_to_text(value)
    if isinstance(value, dict):
        return {str(key): _normalize_request_variable_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_request_variable_value(item) for item in value]
    return value


def normalize_request_variables(value: Any) -> dict[str, Any] | None:
    """只做类型归一化（数字 -> 字符串），不校验变量名，供读取/回滚等兼容旧数据路径使用。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        return value
    return {str(key): _normalize_request_variable_value(item) for key, item in value.items()}


def validate_request_variables(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """校验用例级请求变量：命名合法、避开运行时保留字、体积可控，并把数字归一化为字符串。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("请求变量必须是对象（key-value 映射）")
    for key in value:
        if not isinstance(key, str) or not _REQUEST_VARIABLE_KEY.match(key):
            raise ValueError(f"请求变量名不合法: {key!r}（需匹配字母/数字/下划线且不以数字开头）")
        if key in _RESERVED_REQUEST_VARIABLES:
            raise ValueError(
                f"请求变量名 {key} 由执行器运行时注入，请勿自定义（可用运行时变量清单见帮助）"
            )
    normalized = normalize_request_variables(value) or {}
    serialized = json.dumps(normalized, ensure_ascii=False, default=str).encode("utf-8")
    if len(serialized) > _REQUEST_VARIABLES_LIMIT:
        raise ValueError("请求变量体积超过 16KB，请精简取值")
    return normalized


class NumericExpectation(BaseModel):
    label: str = Field(default="数值")
    value: float
    tolerance: float = Field(default=0.0, ge=0)
    aliases: list[str] = Field(
        default_factory=list, description="业务名称别名，支持中英文（如 total_amount）"
    )
    require_name: bool = Field(
        default=False, description="为 true 时，答案必须出现名称且与数值同句绑定"
    )


class RuleConfig(BaseModel):
    """规则硬校验配置。"""

    model_config = ConfigDict(extra="allow")

    amounts: list[NumericExpectation] = Field(default_factory=list)
    counts: list[NumericExpectation] = Field(default_factory=list)
    dates: list[str] = Field(default_factory=list)
    must_contain: list[str] = Field(default_factory=list)
    must_not_contain: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------- #
# 答案契约判分（P0）
# ---------------------------------------------------------------------- #
FactVerificationStatus = Literal[
    "PENDING", "VERIFIED", "CONFLICT", "NO_EVIDENCE", "WAIVED", "STALE"
]


class FactAtom(BaseModel):
    """可机械判定的最小事实单元（业务语言表达）。"""

    model_config = ConfigDict(extra="allow")

    id: str = Field(default_factory=_fact_id, min_length=1, max_length=64)
    kind: FactKind = FactKind.SCALAR
    label: str | None = Field(default=None, max_length=200)
    value: float | str | bool | None = None
    values: list[str] = Field(default_factory=list)
    unit: str | None = Field(default=None, max_length=16)
    # None = 未设置（按单位取默认容差：金额 0.01 / 百分比 0.1）；显式 0 表示精确匹配
    tolerance: float | None = Field(default=None, ge=0)
    time_scope: str | None = None
    matcher: str | None = None
    evidence_required: bool = True
    derived_from: list[str] = Field(default_factory=list)
    formula: str | None = None
    keywords: list[str] = Field(default_factory=list, description="boolean/text 类事实的语义线索")
    aliases: list[str] = Field(
        default_factory=list,
        description="业务名称别名，支持中英文 key（如 total_amount / 账单合计）",
    )
    # R2-A21：集合值别名与名称别名分离；None 表示兼容历史行为（沿用 aliases 作为值候选），
    # 显式列表时集合匹配只使用该列表，避免父事实名称别名被误当作集合值。
    value_aliases: list[str] | None = Field(
        default=None,
        description="集合事实的候选值别名（与事实名称别名 aliases 分离）",
    )
    require_name: bool = Field(
        default=False, description="为 true 时，答案必须出现名称且与数值同句绑定"
    )

    # ---- 取证与验证（存于 JSON，不单独建表）----
    verification_status: FactVerificationStatus = Field(
        default="PENDING", description="PENDING/VERIFIED/CONFLICT/NO_EVIDENCE/WAIVED/STALE"
    )
    verified_by: str | None = Field(default=None, max_length=64)
    verified_at: str | None = Field(default=None, max_length=40)
    verification_note: str | None = Field(default=None, max_length=512)
    evidence_ref: str | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def _validate_value(self) -> FactAtom:
        if self.kind in {FactKind.SET, FactKind.TOPK} and not self.values:
            raise ValueError(f"集合类事实 {self.id} 必须提供 values")
        if self.kind in {FactKind.SCALAR, FactKind.DATE} and self.value in (None, ""):
            raise ValueError(f"事实 {self.id} 必须提供 value")
        if self.kind == FactKind.SCALAR and isinstance(self.value, str):
            raise ValueError(f"标量事实 {self.id} 的 value 必须是数值")
        return self


class AnswerEnvelope(BaseModel):
    """答案接受包络：Must 必答 / May 允许扩展 / MustNot 禁止出现。"""

    must: list[FactAtom] = Field(default_factory=list)
    may: list[FactAtom] = Field(default_factory=list)
    must_not: list[FactAtom] = Field(default_factory=list)
    forbidden_phrases: list[str] = Field(default_factory=list)
    aliases: dict[str, list[str]] = Field(default_factory=dict)
    tolerances: dict[str, float] = Field(
        default_factory=lambda: {"money": 0.01, "percent": 0.1}
    )
    extras_policy: Literal["strict", "lenient"] = "lenient"
    clarity_rules: dict[str, Any] = Field(
        default_factory=lambda: {"conclusion_first": True, "max_ratio": 3.0}
    )

    @model_validator(mode="after")
    def _no_conflict(self) -> AnswerEnvelope:
        must_ids = {item.id for item in self.must}
        may_ids = {item.id for item in self.may}
        banned = {item.id for item in self.must_not}
        overlap = (must_ids | may_ids) & banned
        if overlap:
            raise ValueError(f"事实不能同时出现在 Must/May 与 MustNot: {sorted(overlap)}")
        return self


class TurnTelemetryExpectation(BaseModel):
    """阶段二冷盘异步轨迹审计规则（消费 telemetry_tracks.*.nodes[]，ENRICHED 后核验）。"""

    model_config = ConfigDict(extra="allow")

    expect_node_call: Literal["ANY", "MUST_CALL", "MUST_NOT_CALL", "MUST_RECALL_CHANGED"] = "ANY"
    node_scope: Literal["TOOL", "RAG", "ALL"] = "TOOL"
    expected_node_names: list[str] = Field(default_factory=list)
    check_null_hallucination: bool = True


class TurnCheckpoint(BaseModel):
    """阶段一在线轮次检查点（只针对关键转折轮按需配置，不强制每轮填写）。"""

    model_config = ConfigDict(extra="allow")

    is_gate: bool = True
    expected_behaviors: list[
        Literal["answer", "clarify", "refuse", "handoff", "partial", "assumption"]
    ] = Field(default_factory=list)
    must_ask_slots: list[str] = Field(default_factory=list)
    must_not_assert: list[str] = Field(default_factory=list)
    forbidden_phrases: list[str] = Field(default_factory=list)
    handoff_required_context: list[str] = Field(default_factory=list)
    turn_envelope: AnswerEnvelope | None = None
    telemetry_expectation: TurnTelemetryExpectation | None = None


class TurnItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    index: int | None = None
    query: str = Field(min_length=1)
    expected_answer: str | None = None
    expected_rules: RuleConfig | None = None
    notes: str | None = None
    turn_vars: dict[str, Any] | None = None
    checkpoint: TurnCheckpoint | None = None

    @field_validator("turn_vars")
    @classmethod
    def _check_turn_vars(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_request_variables(value)


class PlanSpec(BaseModel):
    """取数计划：只做诊断能力覆盖，不参与正确性判定。"""

    required_capabilities: list[str] = Field(default_factory=list)
    alternatives: dict[str, list[str]] = Field(default_factory=dict)
    max_tool_calls: int | None = Field(default=None, ge=1)
    allow_parallel: bool = True


class ClarifySpec(BaseModel):
    must_ask_slot: list[str] = Field(default_factory=list)
    must_not_assert: list[str] = Field(default_factory=list)


class AssumptionScenario(BaseModel):
    assumption: str = Field(min_length=1)
    must: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _must_required(self) -> AssumptionScenario:
        if not self.must:
            raise ValueError("每个假设场景必须给出对应的 Must 事实")
        return self


class AssumptionSpec(BaseModel):
    must_state_assumption: bool = True
    scenarios: list[AssumptionScenario] = Field(default_factory=list)


class PartialSpec(BaseModel):
    must_disclose: bool = True
    required_facts: list[str] = Field(default_factory=list)


class RefuseSpec(BaseModel):
    must_reason: bool = True


class ResponseContract(BaseModel):
    """输入不清晰时的「正确行为」契约。"""

    allowed: list[Literal["clarify", "answer_with_assumption", "partial", "refuse"]] = (
        Field(default_factory=list)
    )
    clarify: ClarifySpec | None = None
    answer_with_assumption: AssumptionSpec | None = None
    partial: PartialSpec | None = None
    refuse: RefuseSpec | None = None

    @model_validator(mode="after")
    def _at_least_two(self) -> ResponseContract:
        if len(self.allowed) < 2:
            raise ValueError("歧义/非清晰用例至少需要两种可接受行为")
        for name in self.allowed:
            if getattr(self, name) is None:
                raise ValueError(f"允许行为 {name} 缺少对应配置")
        assumption = self.answer_with_assumption
        if assumption is not None and not assumption.scenarios:
            raise ValueError("answer_with_assumption 至少需要一个假设场景")
        return self


class HiddenContextItem(BaseModel):
    key: str = Field(min_length=1, max_length=64)
    content: str = Field(min_length=1)
    release_hint: str | None = Field(default=None, description="触发释放的语义提示")


class CaseBase(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    case_type: CaseType
    status: str = "ACTIVE"
    priority: str = "P1"
    tags: list[str] = Field(default_factory=list)
    environment_id: int | None = None
    # ---- ARCH-010：团队自由定义扩展字段 ----
    custom_fields: dict[str, Any] = Field(default_factory=dict)

    # ---- 请求变量 ----
    request_variables: dict[str, Any] = Field(
        default_factory=dict,
        description="渲染进请求头/请求体模板的用例级变量，值支持任意 JSON 类型",
    )

    query: str | None = None
    expected_answer: str | None = None
    expected_rules: RuleConfig | None = None

    turns: list[TurnItem] | None = None
    session_expected: dict[str, Any] | None = None
    fail_fast: bool = False

    user_goal: str | None = None
    initial_query: str | None = None
    persona_description: str | None = None
    hidden_context: list[HiddenContextItem] | None = None
    max_turns: int = Field(default=5, ge=1, le=20)
    terminate_conditions: dict[str, Any] | None = None

    simulator_template_id: int | None = None
    simulator_template_strategy: TemplateStrategy = TemplateStrategy.LATEST
    simulator_template_version: int | None = None
    judge_template_id: int | None = None
    judge_template_strategy: TemplateStrategy = TemplateStrategy.LATEST
    judge_template_version: int | None = None
    prompt_overrides: dict[str, str] | None = None

    judge_model_ids: list[int] = Field(default_factory=list)
    judge_strategy: JudgeStrategy = JudgeStrategy.AVG
    pass_threshold: float | None = Field(default=None, ge=0, le=100)

    # ---- 答案契约判分 ----
    grading_mode: GradingMode = GradingMode.LEGACY
    input_type: InputType = InputType.CLEAR
    as_of: str | None = None
    snapshot_id: str | None = None
    answer_envelope: AnswerEnvelope | None = None
    response_contract: ResponseContract | None = None
    plan_spec: PlanSpec | None = None
    risk_level: Literal["LOW", "HIGH"] = "LOW"
    owner: str | None = None
    review_status: str = "NOT_REQUIRED"
    dataset_version: str | None = "v1"
    dedupe_hash: str | None = None
    # ---- 多轮评测治理（只读客服多轮 Phase 1）----
    mt_domain: MultiTurnDomain | None = None
    suite_track: SuiteTrack | None = None
    pair_group_id: str | None = Field(default=None, max_length=64)
    pair_polarity: PairPolarity | None = None

    @field_validator("request_variables")
    @classmethod
    def _check_request_variables(cls, value: dict[str, Any] | None) -> dict[str, Any]:
        return validate_request_variables(value) or {}

    @model_validator(mode="after")
    def _validate_by_type(self) -> CaseBase:
        if self.case_type == CaseType.SINGLE:
            if not self.query:
                raise ValueError("单轮用例必须填写 query")
        elif self.case_type == CaseType.STATIC_MULTI:
            if not self.turns:
                raise ValueError("静态多轮用例必须填写至少一轮 turns")
            for idx, turn in enumerate(self.turns, start=1):
                turn.index = idx
        elif self.case_type == CaseType.DYNAMIC_MULTI:
            if not self.user_goal:
                raise ValueError("动态多轮用例必须填写 user_goal")
            if self.max_turns < 1:
                raise ValueError("max_turns 至少为 1")
        for strategy, version, label in (
            (self.simulator_template_strategy, self.simulator_template_version, "模拟器模板"),
            (self.judge_template_strategy, self.judge_template_version, "裁判模板"),
        ):
            if strategy == TemplateStrategy.PINNED and not version:
                raise ValueError(f"{label}选择 PINNED 策略时必须指定版本号")
        self._validate_answer_contract()
        # B-01：HIGH 风险强制评审规则适用于全部判分模式（含 LEGACY），
        # 不得因 ANSWER_CONTRACT 早退分支被绕过而留下 HIGH + NOT_REQUIRED。
        if self.risk_level == "HIGH" and self.review_status == "NOT_REQUIRED":
            self.review_status = "PENDING"
        return self

    def _validate_answer_contract(self) -> None:
        if self.grading_mode != GradingMode.ANSWER_CONTRACT:
            return
        if self.answer_envelope is None or not self.answer_envelope.must:
            raise ValueError("契约模式必须至少填写一条 Must 事实")
        if not self.as_of:
            raise ValueError("契约模式必须冻结 as_of（账期/日期）")
        # R1-D07：非空 partial.required_facts 每项必须命中 Must 的 id 或 label，
        # 配置写错直接 422 拒绝，不再静默退化为「不要求任何事实」。
        partial = self.response_contract.partial if self.response_contract else None
        if partial is not None and partial.required_facts:
            valid_names = {
                name
                for fact in self.answer_envelope.must
                for name in (
                    str(fact.id).strip(),
                    str(fact.label or "").strip(),
                )
                if name
            }
            unmatched = [
                str(item)
                for item in partial.required_facts
                if str(item or "").strip() not in valid_names
            ]
            if unmatched:
                raise ValueError(
                    "partial.required_facts 未命中 answer_envelope.must 的 id 或 label: "
                    + ", ".join(unmatched)
                )
        if self.input_type != InputType.CLEAR and self.response_contract is None:
            raise ValueError("非清晰输入必须提供响应契约")


class CaseCreate(CaseBase):
    pass


class CaseUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    status: str | None = None
    priority: str | None = None
    tags: list[str] | None = None
    environment_id: int | None = None
    custom_fields: dict[str, Any] | None = None
    request_variables: dict[str, Any] | None = None
    query: str | None = None
    expected_answer: str | None = None
    expected_rules: RuleConfig | None = None
    turns: list[TurnItem] | None = None
    session_expected: dict[str, Any] | None = None
    fail_fast: bool | None = None
    user_goal: str | None = None
    initial_query: str | None = None
    persona_description: str | None = None
    hidden_context: list[HiddenContextItem] | None = None
    max_turns: int | None = Field(default=None, ge=1, le=20)
    terminate_conditions: dict[str, Any] | None = None
    simulator_template_id: int | None = None
    simulator_template_strategy: TemplateStrategy | None = None
    simulator_template_version: int | None = None
    judge_template_id: int | None = None
    judge_template_strategy: TemplateStrategy | None = None
    judge_template_version: int | None = None
    prompt_overrides: dict[str, str] | None = None
    judge_model_ids: list[int] | None = None
    judge_strategy: JudgeStrategy | None = None
    pass_threshold: float | None = Field(default=None, ge=0, le=100)
    grading_mode: GradingMode | None = None
    input_type: InputType | None = None
    as_of: str | None = None
    snapshot_id: str | None = None
    answer_envelope: AnswerEnvelope | None = None
    response_contract: ResponseContract | None = None
    plan_spec: PlanSpec | None = None
    risk_level: Literal["LOW", "HIGH"] | None = None
    owner: str | None = None
    review_status: str | None = None
    dataset_version: str | None = None
    dedupe_hash: str | None = None
    mt_domain: MultiTurnDomain | None = None
    suite_track: SuiteTrack | None = None
    pair_group_id: str | None = Field(default=None, max_length=64)
    pair_polarity: PairPolarity | None = None
    change_summary: str | None = Field(default=None, max_length=512)

    @field_validator("request_variables")
    @classmethod
    def _check_request_variables(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_request_variables(value)

    @model_validator(mode="after")
    def _reject_null_non_nullable(self) -> CaseUpdate:
        non_nullable = (
            "name",
            "status",
            "priority",
            "fail_fast",
            "max_turns",
            "grading_mode",
            "input_type",
            "risk_level",
            "review_status",
            "simulator_template_strategy",
            "judge_template_strategy",
            "judge_strategy",
        )
        for field_name in self.model_fields_set:
            if field_name in non_nullable and getattr(self, field_name) is None:
                raise ValueError(f"字段 {field_name} 不允许设置为 null")
        return self


class FactVerifyRequest(BaseModel):
    """单条事实的取证结论。"""

    verification_status: FactVerificationStatus = "VERIFIED"
    note: str | None = Field(default=None, max_length=512)
    evidence_ref: str | None = Field(default=None, max_length=256)


class CaseReviewRequest(BaseModel):
    review_status: Literal["PENDING", "APPROVED", "REJECTED"]
    note: str | None = Field(default=None, max_length=512)


class CaseFreezeRequest(BaseModel):
    dataset_version: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=512)


class CaseTierUpdate(BaseModel):
    tier: Literal["QA_BASELINE", "QA_GOLDEN"] = Field(description="基准集 / 黄金集")


class FactAtomView(FactAtom):
    section: Literal["must", "may", "must_not"]


class CaseOut(ORMModel):
    id: int
    code: str
    name: str
    description: str | None
    case_type: str
    status: str
    priority: str
    tags: list | None
    environment_id: int | None
    request_variables: dict | None = None
    query: str | None
    expected_answer: str | None
    expected_rules: dict | None
    turns: list | None
    session_expected: dict | None
    fail_fast: bool
    user_goal: str | None
    initial_query: str | None
    persona_description: str | None
    hidden_context: list | None
    max_turns: int
    terminate_conditions: dict | None
    simulator_template_id: int | None
    simulator_template_strategy: str
    simulator_template_version: int | None
    judge_template_id: int | None
    judge_template_strategy: str
    judge_template_version: int | None
    prompt_overrides: dict | None
    judge_model_ids: list | None
    judge_strategy: str
    pass_threshold: float | None
    current_version: int
    created_by: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    # 软删除时间；仅回收站列表会返回非空值，普通列表/详情恒为 None。
    deleted_at: datetime | None = None
    # 软删除前原状态；仅回收站列表/恢复响应会返回非空值。
    deleted_from_status: str | None = None
    grading_mode: str | None = None
    input_type: str | None = None
    as_of: str | None = None
    snapshot_id: str | None = None
    answer_envelope: dict | None = None
    response_contract: dict | None = None
    plan_spec: dict | None = None
    risk_level: str | None = None
    owner: str | None = None
    review_status: str | None = None
    reviewed_by: str | None = None
    dataset_version: str | None = None
    dedupe_hash: str | None = None
    mt_domain: str | None = None
    suite_track: str | None = None
    pair_group_id: str | None = None
    pair_polarity: str | None = None
    case_tier: str = "DEV_WORKING"
    origin_type: str = "MANUAL"
    lineage_key: str | None = None
    upstream_case_id: int | None = None
    upstream_revision_version: int | None = None
    simulator_template_code: str | None = None
    judge_template_code: str | None = None
    simulator_template_name: str | None = None
    judge_template_name: str | None = None
    environment_name: str | None = None
    # ---- ARCH-010：自定义字段 / 执行态读模型（向后兼容可选） ----
    custom_fields: dict[str, Any] = Field(default_factory=dict)
    exec_stat: CaseExecStatOut | None = None

    @field_validator("request_variables")
    @classmethod
    def _normalize_request_variables_out(cls, value: dict | None) -> dict | None:
        """读取旧数据时也把数字归一化成字符串，避免前端再次按数字保存。"""
        return normalize_request_variables(value)


class RevisionOut(ORMModel):
    id: int
    case_id: int
    version: int
    change_type: str
    operator: str
    summary: str | None
    created_at: datetime
    snapshot: dict | None = None


class DiffChange(BaseModel):
    path: str
    label: str
    old: Any = None
    new: Any = None
    change_type: str


class RevisionDiff(BaseModel):
    case_id: int
    from_version: int
    to_version: int
    changes: list[DiffChange]
    total: int


class RollbackRequest(BaseModel):
    version: int = Field(ge=1)
    summary: str | None = None


class ImportRowError(BaseModel):
    row: int
    message: str


class ImportItemResult(BaseModel):
    """逐条导入结果，便于前端展示与人工核对。"""

    row: int
    code: str | None = None
    action: Literal["created", "updated", "skipped", "failed"]
    message: str | None = None


class ImportResult(BaseModel):
    total: int
    created: int
    updated: int
    skipped: int = 0
    failed: int
    dry_run: bool = False
    on_conflict: Literal["upsert", "skip", "error"] = "upsert"
    errors: list[ImportRowError]
    items: list[ImportItemResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    case_ids: list[int]


class CaseBatchDeleteRequest(BaseModel):
    """批量删除用例入参：按 ID 列表或筛选条件删除，二者至少提供一种。"""

    ids: list[int] | None = Field(default=None, max_length=10000)
    case_type: CaseType | None = None
    status: str | None = None
    tag: str | None = None
    environment_id: int | None = None
    grading_mode: GradingMode | None = None
    review_status: str | None = None
    owner: str | None = None
    keyword: str | None = None
    priority: str | None = None
    # ---- ARCH-010 工作台筛选（与列表 / 导出同口径） ----
    case_tier: str | None = None
    risk_level: str | None = None
    exec_env_id: int | None = None
    exec_status: Literal["PASS", "FAIL", "FLAKY", "NEVER", "ERROR"] | None = None
    lucky_pass_only: bool = False
    custom_filters: str | None = None
    # R2-P2-05：影响面保护；dry_run 只预览，confirm_full_project 用于全项目/大规模删除确认。
    dry_run: bool = False
    confirm_full_project: bool = False

    @field_validator("tag", "owner", "keyword", mode="before")
    @classmethod
    def _strip_query_text(cls, value: Any) -> Any:
        """纯空白筛选值视为未提供，避免绕过「至少一个条件」守卫。"""
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("exec_env_id")
    @classmethod
    def _reject_zero_exec_env(cls, value: int | None) -> int | None:
        """批量删除不接受 ``0`` 汇总口径：它不会追加任何 SQL 条件。"""
        if value is not None and int(value) <= 0:
            raise ValueError("exec_env_id 必须为正整数")
        return value

    @field_validator("custom_filters")
    @classmethod
    def _require_non_empty_custom_filters(cls, value: str | None) -> str | None:
        """``custom_filters`` 必须是非空 JSON 对象，空对象不能算作筛选条件。"""
        if value is None:
            return None
        text = value.strip()
        if not text:
            raise ValueError("custom_filters 不能为空")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"custom_filters 不是合法 JSON: {exc}") from exc
        if not isinstance(parsed, dict) or not parsed:
            raise ValueError("custom_filters 必须是非空 JSON 对象")
        return text

    @model_validator(mode="after")
    def _require_delete_scope(self) -> CaseBatchDeleteRequest:
        # P2-27：exec_env_id 只改变统计口径（join scope），不是删除过滤条件，
        # 不能单独放行删除请求。
        has_filters = any(
            [
                self.case_type,
                self.status,
                self.tag,
                self.environment_id,
                self.grading_mode,
                self.review_status,
                self.owner,
                self.keyword,
                self.priority,
                self.case_tier,
                self.risk_level,
                self.exec_status,
                self.lucky_pass_only,
                self.custom_filters,
            ]
        )
        if not self.ids and not has_filters:
            raise ValueError("请提供待删除的用例 ID，或至少一个筛选条件")
        return self


class CaseBatchDeleteResult(BaseModel):
    deleted: int
    missing: list[int] = Field(default_factory=list)
    matched_count: int = 0
    dry_run: bool = False
    message: str


class CaseBatchRestoreRequest(BaseModel):
    """批量恢复软删除用例：按 ID 列表或“全部筛选结果”恢复。"""

    ids: list[int] | None = Field(default=None, max_length=1000)
    select_all: bool = False
    keyword: str | None = None
    # R-03：全选恢复时用于校验确认数量与筛选结果一致，防止 TOCTOU。
    expected_count: int | None = Field(default=None, ge=0)
    # R-03：超过服务端阈值时必须显式确认。
    confirm_all: bool = False

    @field_validator("keyword", mode="before")
    @classmethod
    def _strip_keyword(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @model_validator(mode="after")
    def _require_restore_scope(self) -> CaseBatchRestoreRequest:
        if not self.ids and not self.select_all:
            raise ValueError("请提供待恢复的用例 ID，或选择恢复全部筛选结果")
        return self


class CaseBatchRestoreResult(BaseModel):
    restored: int
    missing: list[int] = Field(default_factory=list)
    message: str


class CaseExecutionItem(BaseModel):
    id: int
    task_id: int | None
    task_name: str | None = None
    case_id: int | None = None
    case_code: str | None = None
    case_name: str | None = None
    case_description: str | None = None
    case_tags: list[str] = Field(default_factory=list)
    owner: str | None = None
    source: str
    status: str
    attempt_no: int = 1
    attempt_count: int = 1
    error_kind: str | None = None
    pass_flag: bool | None
    total_score: float | None
    case_version: int
    turns_used: int
    latency_ms: float | None
    ttft_ms: float | None
    started_at: datetime
    finished_at: datetime | None
    # 失败追问自检状态（DONE / SKIPPED / ERROR；未开启自检为 None）
    self_check_status: str | None = None
    # 人工标记（问题归属 / 根因 / 标记时间），供列表显示「已标记」
    manual_issue_type: str | None = None
    manual_root_cause: str | None = None
    marked_at: datetime | None = None
    first_error_turn: int | None = None
    trajectory_flags: list[str] | None = None


class TrendPoint(BaseModel):
    execution_id: int
    started_at: datetime
    total_score: float | None
    latency_ms: float | None
    status: str
    pass_flag: bool | None
    turns_used: int


class CaseTrend(BaseModel):
    case_id: int
    points: list[TrendPoint]
    pass_rate: float
    avg_score: float
    avg_latency_ms: float
    flaky: bool


class RunCompareSide(BaseModel):
    execution_id: int
    case_version: int
    status: str
    total_score: float | None
    pass_flag: bool | None
    started_at: datetime
    final_answer: str | None
    generated_sql: str | None
    raw_db_data: Any = None
    judge_reason: str | None
    turns: list[dict[str, Any]]


class RunCompare(BaseModel):
    case_id: int
    left: RunCompareSide
    right: RunCompareSide
    diffs: list[DiffChange]


class CaseDebugRequest(BaseModel):
    environment_id: int | None = None
    case_snapshot_override: dict[str, Any] | None = None
    # 草稿试跑：用未保存的表单快照执行，执行记录标记为 SANDBOX，且不进入趋势统计
    draft: bool = False
    # LLM 裁决判失败时，在同一会话内追问被测 Agent 自检原因（追问自检）
    enable_self_check: bool = False
