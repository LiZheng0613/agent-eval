"""ARCH-007 扩展点 2：通知事件目录注册表（单一真相源）。

个人中心订阅矩阵、``GET /notifications/catalog`` 与事件发射校验均以本目录为准；
业务模块或外部插件可通过 :func:`register_notification_event` 零侵入新增事件类型。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CATEGORY_TASK = "TASK"
CATEGORY_QUALITY = "QUALITY"
CATEGORY_CASE_FLOW = "CASE_FLOW"
CATEGORY_ASSET = "ASSET"
CATEGORY_TELEMETRY = "TELEMETRY"
CATEGORY_PLATFORM = "PLATFORM"
CATEGORY_APPROVAL = "APPROVAL"

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_TASK: "批量任务",
    CATEGORY_QUALITY: "质量告警",
    CATEGORY_CASE_FLOW: "用例流转",
    CATEGORY_ASSET: "项目共享资产协作",
    CATEGORY_TELEMETRY: "Telemetry 回填",
    CATEGORY_PLATFORM: "平台运维与审计",
    CATEGORY_APPROVAL: "审批与采纳",
}

LEVELS = ("info", "success", "warning", "error")


@dataclass(frozen=True, slots=True)
class NotificationEventDef:
    """事件元信息定义（注册到目录后即出现在个人中心勾选矩阵）。"""

    event_type: str
    category: str
    display_name: str
    description: str
    required_permission: str
    scope: str = "PROJECT"
    default_level: str = "info"
    # R1-A37：按事件粒度声明未显式订阅时的开箱默认投递目标。
    default_inbox: bool = True
    default_websocket: bool = True
    suggested_tools: tuple[str, ...] = field(default_factory=tuple)
    suggested_prompt: str | None = None

    def to_catalog_item(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "category": self.category,
            "category_label": CATEGORY_LABELS.get(self.category, self.category),
            "display_name": self.display_name,
            "description": self.description,
            "required_permission": self.required_permission,
            "scope": self.scope,
            "default_level": self.default_level,
            # 未保存订阅时前端据此初始化矩阵：由事件定义决定站内 / WebSocket 默认开启。
            "default_inbox": bool(self.default_inbox),
            "default_websocket": bool(self.default_websocket),
            "suggested_tools": list(self.suggested_tools),
            "suggested_prompt": self.suggested_prompt,
        }


_EVENTS: dict[str, NotificationEventDef] = {}


def register_notification_event(defn: NotificationEventDef) -> NotificationEventDef:
    """注册（或覆盖）一个事件定义；返回原对象便于装饰器/链式使用。"""
    if not defn.event_type:
        raise ValueError("NotificationEventDef.event_type 不能为空")
    _EVENTS[defn.event_type] = defn
    return defn


def get_event_def(event_type: str) -> NotificationEventDef | None:
    if event_type in _EVENTS:
        return _EVENTS[event_type]
    # 前缀通配匹配：注册了 ``task.*`` 时 ``task.completed`` 也可命中
    for key, defn in _EVENTS.items():
        if key.endswith(".*") and event_type.startswith(key[:-1]):
            return defn
    return None


def all_event_defs() -> list[NotificationEventDef]:
    return sorted(_EVENTS.values(), key=lambda item: (item.category, item.event_type))


def event_catalog() -> list[dict[str, Any]]:
    return [item.to_catalog_item() for item in all_event_defs()]


def catalog_grouped() -> list[dict[str, Any]]:
    """按分类分组返回，供前端折叠矩阵直接渲染。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in event_catalog():
        groups.setdefault(item["category"], []).append(item)
    return [
        {
            "category": category,
            "label": CATEGORY_LABELS.get(category, category),
            "events": events,
        }
        for category, events in sorted(groups.items())
    ]


def _register(
    event_type: str,
    category: str,
    display_name: str,
    description: str,
    required_permission: str,
    *,
    scope: str = "PROJECT",
    default_level: str = "info",
    default_inbox: bool = True,
    default_websocket: bool = True,
    suggested_tools: tuple[str, ...] = (),
    suggested_prompt: str | None = "triage_notification_alert",
) -> None:
    register_notification_event(
        NotificationEventDef(
            event_type=event_type,
            category=category,
            display_name=display_name,
            description=description,
            required_permission=required_permission,
            scope=scope,
            default_level=default_level,
            default_inbox=default_inbox,
            default_websocket=default_websocket,
            suggested_tools=suggested_tools,
            suggested_prompt=suggested_prompt,
        )
    )


# --------------------------------------------------------------------------- #
# 内置事件目录（ARCH-007 §4.2）
# --------------------------------------------------------------------------- #
_register(
    "task.completed",
    CATEGORY_TASK,
    "批量任务完成",
    "批量任务进入 COMPLETED 终态",
    "task:read",
    default_level="success",
    suggested_tools=("get_task_progress", "get_task_failures", "control_task"),
)
_register(
    "task.failed",
    CATEGORY_TASK,
    "批量任务失败",
    "批量任务进入 FAILED 终态（Worker 异常或未完成用例）",
    "task:read",
    default_level="error",
    suggested_tools=("get_task_failures", "get_execution_trace", "control_task"),
)
_register(
    "task.aborted",
    CATEGORY_TASK,
    "批量任务中止",
    "批量任务被人工或控制面中止",
    "task:read",
    default_level="warning",
    suggested_tools=("get_task_progress", "control_task"),
)
_register(
    "quality.pass_rate_drop",
    CATEGORY_QUALITY,
    "通过率低于阈值",
    "任务完成时通过率低于订阅条件阈值",
    "task:read",
    default_level="warning",
    default_inbox=False,
    default_websocket=False,
    suggested_tools=("get_task_failure_summary", "compare_environments"),
)
_register(
    "prompt.publish_domain",
    CATEGORY_ASSET,
    "项目共享 Prompt 已更新",
    "项目共享 Prompt 发布新版本",
    "prompt:read",
    suggested_tools=("manage_prompt",),
)
_register(
    "asset.domain_updated",
    CATEGORY_ASSET,
    "项目共享资产变更",
    "项目共享资产（Prompt / 口径 / 模型 / 数据源 / 能力）发生变更",
    "domain:asset_write",
    scope="DOMAIN",
    suggested_tools=("manage_prompt", "manage_environment", "manage_caliber"),
)
_register(
    "asset.domain_created",
    CATEGORY_ASSET,
    "项目共享资产新建",
    "项目共享资产首次发布",
    "domain:asset_write",
    scope="DOMAIN",
    suggested_tools=("manage_prompt", "manage_environment", "manage_caliber"),
)
_register(
    "telemetry.backfill_failed",
    CATEGORY_TELEMETRY,
    "Telemetry 回填失败",
    "外部调用链异步回填达到最大重试仍失败",
    "execution:read",
    default_level="warning",
    suggested_tools=("refresh_execution_telemetry", "manage_telemetry_provider"),
)
_register(
    "ops.worker_offline",
    CATEGORY_PLATFORM,
    "Worker 离线告警",
    "算力池 Worker 心跳超时离线",
    "ops:platform:read",
    scope="PLATFORM",
    default_level="warning",
    suggested_tools=("manage_ops_workers",),
)
_register(
    "admin.user_role_changed",
    CATEGORY_PLATFORM,
    "账号角色变更",
    "平台账号被授予或回收角色",
    "audit:read",
    scope="PLATFORM",
    suggested_tools=("manage_access_and_audit",),
)
_register(
    "admin.security_event",
    CATEGORY_PLATFORM,
    "平台安全事件",
    "登录异常、令牌吊销等安全相关事件",
    "audit:read",
    scope="PLATFORM",
    default_level="warning",
    suggested_tools=("manage_access_and_audit",),
)


# --------------------------------------------------------------------------- #
# ARCH-009 统一审批通知目录（14 个规范事件）
# --------------------------------------------------------------------------- #
_register(
    "approval.case_flow_submitted",
    CATEGORY_APPROVAL,
    "收到用例流转申请",
    "收到用例晋级 / 下发 / 坏例转交申请，等待审批",
    "case_flow:promote_approve",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.asset_publish_requested",
    CATEGORY_APPROVAL,
    "收到共享资产发布申请",
    "收到 Prompt / 口径 / 能力 / 模型 / 外部底座发布至项目的申请",
    "domain:asset_write",
    scope="DOMAIN",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.asset_promote_requested",
    CATEGORY_APPROVAL,
    "收到平台共享提升申请",
    "收到项目共享资产提升为平台共享的申请",
    "domain:manage",
    scope="PLATFORM",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.env_share_requested",
    CATEGORY_APPROVAL,
    "收到环境转共享申请",
    "收到个人环境转为团队共享环境的申请",
    "env:manage_shared",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.project_access_requested",
    CATEGORY_APPROVAL,
    "收到团队入组申请",
    "收到团队加入 / 团队角色升级申请",
    "project:members:manage",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.domain_access_requested",
    CATEGORY_APPROVAL,
    "收到项目加入申请",
    "收到项目加入 / 项目角色升级申请",
    "domain:members:manage",
    scope="DOMAIN",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.domain_registration_requested",
    CATEGORY_APPROVAL,
    "收到新项目注册申请",
    "收到新项目注册待审申请",
    "domain:manage",
    scope="PLATFORM",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.user_registration_requested",
    CATEGORY_APPROVAL,
    "收到新用户注册待审",
    "收到自助注册待激活账号",
    "user:write",
    scope="PLATFORM",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.approved",
    CATEGORY_APPROVAL,
    "审批已通过",
    "你提交的审批申请已通过",
    "",
    scope="USER",
    default_level="success",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.rejected",
    CATEGORY_APPROVAL,
    "审批被拒绝",
    "你提交的审批申请已被拒绝",
    "",
    scope="USER",
    default_level="error",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.changes_requested",
    CATEGORY_APPROVAL,
    "审批退回修改",
    "你提交的审批申请被退回修改",
    "",
    scope="USER",
    default_level="warning",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.expired",
    CATEGORY_APPROVAL,
    "审批已过期",
    "你提交的审批申请已超时自动过期",
    "",
    scope="USER",
    default_level="warning",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.stale",
    CATEGORY_APPROVAL,
    "审批单已失效",
    "你提交的审批申请因源资产或目标状态变化已失效，请重新提交",
    "",
    scope="USER",
    default_level="warning",
    suggested_tools=("manage_approvals",),
)
_register(
    "approval.withdrawn",
    CATEGORY_APPROVAL,
    "审批申请已撤回",
    "申请人撤回了在途审批申请",
    "",
    suggested_tools=("manage_approvals",),
)


__all__ = [
    "CATEGORY_APPROVAL",
    "CATEGORY_ASSET",
    "CATEGORY_CASE_FLOW",
    "CATEGORY_LABELS",
    "CATEGORY_PLATFORM",
    "CATEGORY_QUALITY",
    "CATEGORY_TASK",
    "CATEGORY_TELEMETRY",
    "LEVELS",
    "NotificationEventDef",
    "all_event_defs",
    "catalog_grouped",
    "event_catalog",
    "get_event_def",
    "register_notification_event",
]
