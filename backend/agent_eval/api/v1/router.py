"""API 路由聚合。"""

from __future__ import annotations

from fastapi import APIRouter

from agent_eval.api.v1 import (
    approvals,
    audit,
    auth,
    calibers,
    candidates,
    capabilities,
    case_flow,
    case_workbench,
    cases,
    environment_collab,
    environments,
    executions,
    grader,
    maintenance,
    models,
    notifications,
    ops,
    prompts,
    roles,
    stats,
    tasks,
    telemetry_providers,
    triage,
    users,
    workspaces,
    ws,
)

api_router = APIRouter()
api_router.include_router(approvals.router)
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(roles.router)
api_router.include_router(workspaces.router)
api_router.include_router(audit.router)
api_router.include_router(notifications.router)
# ARCH-001 §4.4：协作端点必须先于 /environments/{env_id} 注册
api_router.include_router(environment_collab.router)
api_router.include_router(environments.router)
api_router.include_router(models.router)
api_router.include_router(telemetry_providers.router)
api_router.include_router(prompts.router)
# ARCH-010：静态子路由（/cases/facets、/cases/fields、/cases/views）必须先于
# cases.router 注册，避免被 /cases/{case_id} 误匹配为 422。
api_router.include_router(case_workbench.router)
api_router.include_router(cases.router)
api_router.include_router(capabilities.router)
api_router.include_router(candidates.router)
api_router.include_router(case_flow.router)
api_router.include_router(calibers.router)
api_router.include_router(grader.router)
api_router.include_router(maintenance.router)
api_router.include_router(ops.router)
api_router.include_router(stats.router)
api_router.include_router(tasks.router)
api_router.include_router(triage.router)
api_router.include_router(executions.router)
api_router.include_router(ws.router)
