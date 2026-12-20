"""业务枚举常量（数据库中以字符串存储，便于演进）。"""

from __future__ import annotations

from enum import StrEnum


class CaseType(StrEnum):
    SINGLE = "SINGLE"
    STATIC_MULTI = "STATIC_MULTI"
    DYNAMIC_MULTI = "DYNAMIC_MULTI"


class CaseStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"
    DRAFT = "DRAFT"


class TemplateType(StrEnum):
    USER_SIMULATOR = "USER_SIMULATOR"
    LLM_JUDGE = "LLM_JUDGE"
    CASE_AUTHOR = "CASE_AUTHOR"
    SELF_CHECK = "SELF_CHECK"


class TemplateStrategy(StrEnum):
    LATEST = "LATEST"
    PINNED = "PINNED"


class ModelRole(StrEnum):
    SIMULATOR = "SIMULATOR"
    JUDGE = "JUDGE"
    CASE_AUTHOR = "CASE_AUTHOR"


class ModelConnectionType(StrEnum):
    """模型接入方式。"""

    OPENAI_COMPATIBLE = "OPENAI_COMPATIBLE"
    OPENCODE_SERVE = "OPENCODE_SERVE"


class JudgeStrategy(StrEnum):
    AVG = "AVG"
    VETO = "VETO"


class TaskStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    ABORTED = "ABORTED"
    FAILED = "FAILED"
    SCHEDULED = "SCHEDULED"


class ControlState(StrEnum):
    """任务控制面状态（与 BatchTask.control_state 及 ControlStore 保持一致）。"""

    RUNNING = "RUNNING"
    ABORTING = "ABORTING"
    ABORTED = "ABORTED"
    FINISHED = "FINISHED"
    FAILED = "FAILED"


class TaskScheduleType(StrEnum):
    """批量任务的执行方式。"""

    IMMEDIATE = "IMMEDIATE"
    SCHEDULED = "SCHEDULED"
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"


class TaskRole(StrEnum):
    """批次行的身份：计划配置行或可执行批次行。

    PLAN 只保存调度配置，永不执行；所有触发都克隆出 RUN。
    RUN 是可执行批次，包含立即执行任务、计划派生批次与轮次链中的每一轮。
    """

    PLAN = "PLAN"
    RUN = "RUN"


class TaskAction(StrEnum):
    """任务详情/列表向用户暴露的动作。"""

    START = "start"
    ABORT = "abort"
    RUN_NOW = "run_now"
    STOP_PLAN = "stop_plan"
    ENABLE_PLAN = "enable_plan"
    EDIT_PLAN = "edit_plan"
    RESUME = "resume"
    RETRY_FAILED = "retry_failed"
    RETRY_CASES = "retry_cases"
    CONTINUE_ROUNDS = "continue_rounds"
    EDIT_RUNTIME = "edit_runtime"


class ExecutionStatus(StrEnum):
    PENDING = "PENDING"
    # Phase 3 用例级抢占队列：由 API 入队、Worker 原子抢占。
    # 不复用 PENDING（PENDING 是历史「未开始」占位语义）。
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"
    MAX_TURNS_EXCEEDED = "MAX_TURNS_EXCEEDED"
    REPETITION_ABORT = "REPETITION_ABORT"
    ABORTED = "ABORTED"


#: ARCH-008：仍在执行中的状态集合。只有处于这些状态的执行记录允许被
#: ``_mark_aborted`` 收口为 ABORTED；已落终态（PASS/FAIL/ERROR/ABORTED 等）
#: 一律拒绝覆盖，避免取消信号晚到抹掉已提交结果。
ACTIVE_EXEC_STATUSES: frozenset[str] = frozenset(
    {
        ExecutionStatus.PENDING.value,
        ExecutionStatus.QUEUED.value,
        ExecutionStatus.RUNNING.value,
    }
)


class UserStatus(StrEnum):
    ACTIVE = "ACTIVE"
    DISABLED = "DISABLED"
    LOCKED = "LOCKED"
    # ARCH-001 §6.1：APPROVAL 注册模式下等待管理员审批的账号
    PENDING = "PENDING"


class RegistrationMode(StrEnum):
    """自助注册模式（ARCH-001 §6.1）。"""

    OPEN = "OPEN"
    APPROVAL = "APPROVAL"
    INVITE_ONLY = "INVITE_ONLY"
    DISABLED = "DISABLED"


class ApprovalCategory(StrEnum):
    """ARCH-009：统一审批单的三大业务类别。"""

    ASSET = "ASSET"
    CASE = "CASE"
    ACCESS = "ACCESS"


class ApprovalKind(StrEnum):
    """ARCH-009 §2.1：全平台唯一 11 种审批类型。"""

    ASSET_PUBLISH = "ASSET_PUBLISH"
    ASSET_PROMOTE_PLATFORM = "ASSET_PROMOTE_PLATFORM"
    ENV_SHARE_IN_PROJECT = "ENV_SHARE_IN_PROJECT"
    CASE_PROMOTION = "CASE_PROMOTION"
    CASE_TRANSFER = "CASE_TRANSFER"
    JOIN_PROJECT = "JOIN_PROJECT"
    UPGRADE_PROJECT_ROLE = "UPGRADE_PROJECT_ROLE"
    JOIN_DOMAIN = "JOIN_DOMAIN"
    UPGRADE_DOMAIN_ROLE = "UPGRADE_DOMAIN_ROLE"
    DOMAIN_REGISTRATION = "DOMAIN_REGISTRATION"
    USER_REGISTRATION = "USER_REGISTRATION"


class ApprovalStatus(StrEnum):
    """ARCH-009 §4.1：全系统唯一 8 状态机。"""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    WITHDRAWN = "WITHDRAWN"
    EXPIRED = "EXPIRED"
    STALE = "STALE"
    FAILED_PRECONDITION = "FAILED_PRECONDITION"


#: 全部终态（不可再流转）
APPROVAL_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        ApprovalStatus.APPROVED.value,
        ApprovalStatus.REJECTED.value,
        ApprovalStatus.WITHDRAWN.value,
        ApprovalStatus.EXPIRED.value,
        ApprovalStatus.FAILED_PRECONDITION.value,
    }
)

#: 允许申请人撤回的状态
APPROVAL_WITHDRAWABLE_STATUSES: frozenset[str] = frozenset(
    {
        ApprovalStatus.PENDING.value,
        ApprovalStatus.CHANGES_REQUESTED.value,
        ApprovalStatus.STALE.value,
    }
)

#: 允许申请人重新提交的状态
APPROVAL_RESUBMITTABLE_STATUSES: frozenset[str] = frozenset(
    {
        ApprovalStatus.CHANGES_REQUESTED.value,
        ApprovalStatus.STALE.value,
    }
)


class ApprovalTargetScope(StrEnum):
    PROJECT = "PROJECT"
    DOMAIN = "DOMAIN"
    PLATFORM = "PLATFORM"


class TokenScopeType(StrEnum):
    """sys_api_token 三档作用域（ARCH-001 §7）。"""

    PROJECT = "PROJECT"
    USER = "USER"
    GLOBAL = "GLOBAL"


class PermissionScope(StrEnum):
    """权限目录作用域，三类互斥（ARCH-001 §3.1）。"""

    PLATFORM = "PLATFORM"
    DOMAIN = "DOMAIN"
    PROJECT = "PROJECT"


class DataScope(StrEnum):
    ALL = "ALL"
    ENV = "ENV"
    OWN = "OWN"


class TerminationStatus(StrEnum):
    GOAL_ACHIEVED = "GOAL_ACHIEVED"
    GIVE_UP = "GIVE_UP"
    REPETITION_ABORT = "REPETITION_ABORT"
    MAX_TURNS_EXCEEDED = "MAX_TURNS_EXCEEDED"
    COMPLETED = "COMPLETED"
    ERROR = "ERROR"


class RevisionChangeType(StrEnum):
    CREATE = "CREATE"
    UPDATE = "UPDATE"
    IMPORT = "IMPORT"
    ROLLBACK = "ROLLBACK"


class ExecutionSource(StrEnum):
    BATCH = "BATCH"
    RETRY = "RETRY"
    RESUME = "RESUME"
    DEBUG = "DEBUG"
    SANDBOX = "SANDBOX"


class GradingMode(StrEnum):
    """判分模式：存量兼容 / 答案契约。"""

    LEGACY = "LEGACY"
    ANSWER_CONTRACT = "ANSWER_CONTRACT"


class SessionMode(StrEnum):
    """环境级多轮会话绑定方式（会话方式由环境统一决定）。"""

    SERVER_RETURNED = "SERVER_RETURNED"
    CLIENT_GENERATED = "CLIENT_GENERATED"


class InputType(StrEnum):
    """用户输入形态，决定需要判定的是「事实」还是「行为」。"""

    CLEAR = "CLEAR"
    UNDERSPECIFIED = "UNDERSPECIFIED"
    AMBIGUOUS_REF = "AMBIGUOUS_REF"
    MULTI_INTENT = "MULTI_INTENT"
    VAGUE = "VAGUE"
    UNANSWERABLE = "UNANSWERABLE"
    CONTRADICTORY = "CONTRADICTORY"
    UNAUTHORIZED = "UNAUTHORIZED"


class FactKind(StrEnum):
    SCALAR = "scalar"
    SET = "set"
    TOPK = "topk"
    DATE = "date"
    BOOLEAN = "boolean"
    TEXT = "text"


class FactStatus(StrEnum):
    """用例事实的取证状态。"""

    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    CONFLICT = "CONFLICT"
    NO_EVIDENCE = "NO_EVIDENCE"
    WAIVED = "WAIVED"
    STALE = "STALE"


class FactProvenance(StrEnum):
    CAPABILITY = "CAPABILITY"
    CAPABILITY_AUTO = "CAPABILITY_AUTO"
    AGENT_TRACE = "AGENT_TRACE"
    UPLOAD = "UPLOAD"
    MANUAL = "MANUAL"


class ToolKind(StrEnum):
    CYPHER = "CYPHER"
    SQL = "SQL"
    API = "API"
    CALC = "CALC"


class DataSourceKind(StrEnum):
    CYPHER_TOOL = "CYPHER_TOOL"
    SQL_DB = "SQL_DB"
    HTTP_API = "HTTP_API"


class CapabilityStatus(StrEnum):
    DRAFT = "DRAFT"
    CERTIFIED = "CERTIFIED"
    DEPRECATED = "DEPRECATED"


class GoldOrigin(StrEnum):
    CAPABILITY = "CAPABILITY"
    CAPABILITY_AUTO = "CAPABILITY_AUTO"
    AGENT_TRACE = "AGENT_TRACE"
    UPLOAD = "UPLOAD"
    MANUAL = "MANUAL"


class CandidateStatus(StrEnum):
    NEW = "NEW"
    TRIAGED = "TRIAGED"
    PROMOTED = "PROMOTED"
    REJECTED = "REJECTED"


class ReviewStatus(StrEnum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ArbitrationVerdict(StrEnum):
    """事实仲裁结论。"""

    EXPECTATION_WRONG = "EXPECTATION_WRONG"
    EVIDENCE_WRONG = "EVIDENCE_WRONG"
    CALIBER_CONFLICT = "CALIBER_CONFLICT"
    CANNOT_ARBITRATE = "CANNOT_ARBITRATE"


class RootCause(StrEnum):
    """失败根因（仅诊断，不影响 pass）。"""

    RETRIEVAL = "RETRIEVAL"
    SYNTHESIS = "SYNTHESIS"
    HALLUCINATION = "HALLUCINATION"
    BEHAVIOR = "BEHAVIOR"
    UNKNOWN = "UNKNOWN"


class ExecutionIssueType(StrEnum):
    """人工标记的执行结果问题归属。"""

    CASE = "CASE"
    SYSTEM = "SYSTEM"
    ENVIRONMENT = "ENVIRONMENT"
    DATA = "DATA"
    PROMPT = "PROMPT"
    UNKNOWN = "UNKNOWN"


class SuiteTrack(StrEnum):
    """双轨评测套件定位：回归守门 / 能力爬坡。"""

    REGRESSION = "REGRESSION"
    CAPABILITY = "CAPABILITY"


class PairPolarity(StrEnum):
    """成对防偏科用例极性：正向（该做）/ 反向（不该做）。"""

    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"


class MultiTurnDomain(StrEnum):
    """只读客服多轮 4 大核心能力域。"""

    CONVERGENCE = "CONVERGENCE"
    CONTEXT_KNOWLEDGE = "CONTEXT_KNOWLEDGE"
    STANCE_POLICY = "STANCE_POLICY"
    TOOL_RETRIEVAL = "TOOL_RETRIEVAL"
