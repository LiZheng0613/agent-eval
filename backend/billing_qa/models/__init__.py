"""ORM 模型统一导出，便于 Base.metadata 收集全部表。"""

from __future__ import annotations

from billing_qa.models.candidate import Caliber, CaseCandidate, GraderEval
from billing_qa.models.capability import Capability, DataSource
from billing_qa.models.case_promotion import CasePromotion
from billing_qa.models.environment import Environment, EnvironmentVariable
from billing_qa.models.execution import ExecutionRecord, JudgeResult, TurnTrace
from billing_qa.models.gold_query import FactResult, GoldQuery
from billing_qa.models.maintenance import MaintenanceRun
from billing_qa.models.model_config import ModelConfig
from billing_qa.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
    NotificationSubscription,
)
from billing_qa.models.prompt_template import PromptTemplate, PromptTemplateVersion
from billing_qa.models.task import BatchTask
from billing_qa.models.task_retry import CaseRetryRequest
from billing_qa.models.telemetry_provider import TelemetryProvider
from billing_qa.models.test_case import TestCase, TestCaseRevision
from billing_qa.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from billing_qa.models.workspace import (
    AgentDomain,
    DomainMember,
    DomainRegistrationRequest,
    Project,
    ProjectInvite,
    ProjectJoinRequest,
    ProjectMember,
    SysApiToken,
)

__all__ = [
    "AgentDomain",
    "BatchTask",
    "Caliber",
    "Capability",
    "CaseCandidate",
    "CasePromotion",
    "CaseRetryRequest",
    "DataSource",
    "DomainMember",
    "DomainRegistrationRequest",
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
    "ProjectJoinRequest",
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
