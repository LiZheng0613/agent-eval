"""ORM 模型统一导出，便于 Base.metadata 收集全部表。"""

from __future__ import annotations

from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber, CaseCandidate, GraderEval
from agent_eval.models.capability import Capability, DataSource
from agent_eval.models.case_triage import CaseTriage, CaseTriageEvent
from agent_eval.models.case_workbench import (
    CaseExecutionStat,
    CaseFieldDefinition,
    CaseSavedView,
    CaseViewDefault,
)
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from agent_eval.models.gold_query import FactResult, GoldQuery
from agent_eval.models.maintenance import MaintenanceRun
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
    NotificationSubscription,
)
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)

__all__ = [
    "AgentDomain",
    "ApprovalRequest",
    "BatchTask",
    "Caliber",
    "Capability",
    "CaseCandidate",
    "CaseExecutionStat",
    "CaseFieldDefinition",
    "CaseRetryRequest",
    "CaseSavedView",
    "CaseTriage",
    "CaseTriageEvent",
    "CaseViewDefault",
    "DataSource",
    "DomainMember",
    "Environment",
    "EnvironmentVariable",
    "ExecutionRecord",
    "FactResult",
    "GoldQuery",
    "GraderEval",
    "JudgeResult",
    "MaintenanceRun",
    "ModelConfig",
    "NotificationChannel",
    "NotificationDelivery",
    "NotificationEvent",
    "NotificationPreference",
    "NotificationSubscription",
    "Project",
    "ProjectInvite",
    "ProjectMember",
    "PromptTemplate",
    "PromptTemplateVersion",
    "SysApiToken",
    "SysAuditLog",
    "SysPermission",
    "SysRole",
    "SysUser",
    "TelemetryProvider",
    "TestCase",
    "TestCaseRevision",
    "TurnTrace",
    "sys_role_permission",
    "sys_user_role",
]
