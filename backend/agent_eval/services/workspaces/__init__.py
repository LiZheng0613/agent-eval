"""工作空间领域服务：三层访问解析与入驻引导。"""

from agent_eval.services.workspaces.access import (
    WorkspaceAccess,
    WorkspaceAccessRow,
    resolve_workspace_access,
)

__all__ = ["WorkspaceAccess", "WorkspaceAccessRow", "resolve_workspace_access"]
