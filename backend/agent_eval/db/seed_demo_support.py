"""演示数据（新体系）公共常量与资产种子。

本模块只负责「平台 / 业务域 / 阶段」三级 L2 资产与各项目环境的幂等写入，
不写用例与执行数据；用例由 :mod:`agent_eval.db.seed_demo_cases` 负责，
账号 / 入驻 / 通知 / 审计由 :mod:`agent_eval.db.seed_demo_governance` 负责。

所有敏感值统一经 ``encrypt_value`` 加密；PAT / 邀请码只落 SHA-256 哈希。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.core.crypto import encrypt_value
from agent_eval.db.session import SessionLocal
from agent_eval.models.capability import Capability, DataSource
from agent_eval.models.enums import DataSourceKind, ModelRole
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.telemetry_provider import TelemetryProvider

VERIFIED_AT = "2026-11-16T10:00:00"
DATASET_VERSION = "telecom-2026.12"
SNAPSHOT_ID = "TELECOM-MOCK-2026-12"
TELE_OWNER = "telecom-qa"

DOMAINS: tuple[tuple[str, str, str], ...] = (
    ("ask-bill", "问账", "账单、套餐、余额与费用类问账业务"),
    ("ask-plan", "问计", "用量趋势、套餐规划与资费推荐业务"),
    ("ask-cause", "问因", "账单异常、停机与扣费争议归因业务"),
)
PROJECT_CODES: dict[str, dict[str, str]] = {
    "ask-bill": {"DEV": "ask-bill-dev", "QA": "ask-bill-qa"},
    "ask-plan": {"DEV": "ask-plan-dev", "QA": "ask-plan-qa"},
    "ask-cause": {"DEV": "ask-cause-dev", "QA": "ask-cause-qa"},
}
DEMO_PHONE_CUSTID = {
    "13800138000": "C0001",
    "13900139000": "C0002",
    "13700137000": "C0003",
    "13600136000": "C0004",
    "13500135000": "C0005",
}


def certified_at() -> datetime:
    return datetime(2026, 11, 16, 10, 20, 0)


@asynccontextmanager
async def seed_session(
    project_id: int,
    stage: str,
    *,
    domain_id: int | None = None,
):
    """按项目上下文打开一个受控 bypass 种子会话。

    ``seed_mode=True`` 时 ``before_flush`` 不会自动改写 hybrid 资产的 scope，
    因此平台 / 业务域 / 阶段三级共享必须显式落值，避免脏数据。
    """
    with project_context(
        project_id,
        stage,
        bypass_rls=True,
        domain_id=domain_id,
    ):
        async with SessionLocal() as db:
            db.info["hybrid_scoped"] = False
            db.info["seed_mode"] = True
            try:
                yield db
            except Exception:
                await db.rollback()
                raise


async def get_project_by_code(db: AsyncSession, code: str):
    from agent_eval.models.workspace import Project

    return (
        await db.execute(select(Project).where(Project.code == code))
    ).scalar_one_or_none()


async def get_project_by_code_shim(code: str) -> int:
    """在独立受控会话里按编码解析项目主键（供跨项目种子编排使用）。"""
    from agent_eval.db.session import open_bypass_session
    from agent_eval.models.workspace import Project

    async with open_bypass_session() as db:
        project = (
            await db.execute(select(Project).where(Project.code == code))
        ).scalar_one_or_none()
        if project is None:
            raise RuntimeError(f"演示项目不存在: {code}")
        return int(project.id)


async def get_domain_by_code(db: AsyncSession, code: str):
    from agent_eval.models.workspace import AgentDomain

    return (
        await db.execute(select(AgentDomain).where(AgentDomain.code == code))
    ).scalar_one_or_none()


async def get_or_create_model(
    db: AsyncSession,
    *,
    code: str,
    name: str,
    role: ModelRole,
    model_name: str,
    temperature: float,
    project_id: int | None = None,
    domain_id: int | None = None,
    is_active: bool = True,
    deprecated_at: datetime | None = None,
) -> ModelConfig:
    model = (
        await db.execute(
            select(ModelConfig).where(
                ModelConfig.code == code,
                ModelConfig.project_id == project_id,
                ModelConfig.domain_id == domain_id,
            )
        )
    ).scalar_one_or_none()
    if model is None:
        model = ModelConfig(
            code=code,
            name=name,
            role=role,
            provider="openai-compatible",
            base_url=settings.mock_llm_base_url,
            api_key_encrypted=encrypt_value("mock-key"),
            model_name=model_name,
            temperature=temperature,
            max_tokens=1024,
            timeout_seconds=30,
            rpm_limit=120,
            max_retries=2,
            response_format_json=True,
            project_id=project_id,
            domain_id=domain_id,
            is_active=is_active,
            deprecated_at=deprecated_at,
        )
        db.add(model)
        await db.flush()
    return model


async def get_or_create_prompt(
    db: AsyncSession,
    *,
    code: str,
    name: str,
    template_type: str,
    content: str,
    project_id: int | None = None,
    domain_id: int | None = None,
    forked_from_id: int | None = None,
    forked_from_version: int | None = None,
    version: int = 1,
    changelog: str = "演示数据初始化版本",
    created_by: str = "system",
) -> PromptTemplate:
    template = (
        await db.execute(
            select(PromptTemplate).where(
                PromptTemplate.code == code,
                PromptTemplate.project_id == project_id,
                PromptTemplate.domain_id == domain_id,
            )
        )
    ).scalar_one_or_none()
    if template is None:
        template = PromptTemplate(
            code=code,
            name=name,
            template_type=template_type,
            description=name,
            current_version=version,
            ref_count=0,
            is_builtin=False,
            project_id=project_id,
            domain_id=domain_id,
            forked_from_id=forked_from_id,
            forked_from_version=forked_from_version,
            created_by=created_by,
            updated_by=created_by,
        )
        db.add(template)
        await db.flush()
        db.add(
            PromptTemplateVersion(
                template_id=template.id,
                version=version,
                content=content,
                variables=_extract_vars(content),
                changelog=changelog,
                created_by=created_by,
                project_id=project_id,
                domain_id=domain_id,
            )
        )
        await db.flush()
    return template


def _extract_vars(content: str) -> list[str]:
    from agent_eval.db.seed import extract_variables

    return extract_variables(content)


async def get_or_create_caliber(
    db: AsyncSession,
    *,
    key: str,
    name: str,
    definition: str,
    project_id: int | None = None,
    domain_id: int | None = None,
    owner: str = TELE_OWNER,
    version: int = 1,
    forked_from_id: int | None = None,
    forked_from_version: int | None = None,
    deprecated_at: datetime | None = None,
):
    from agent_eval.models.candidate import Caliber

    row = (
        await db.execute(
            select(Caliber).where(
                Caliber.key == key,
                Caliber.project_id == project_id,
                Caliber.domain_id == domain_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = Caliber(
            key=key,
            name=name,
            definition=definition,
            canonical_source="BUSINESS_UI",
            owner=owner,
            version=version,
            forked_from_id=forked_from_id,
            forked_from_version=forked_from_version,
            deprecated_at=deprecated_at,
            project_id=project_id,
            domain_id=domain_id,
        )
        db.add(row)
        await db.flush()
    return row


async def get_or_create_data_source(
    db: AsyncSession,
    *,
    code: str,
    name: str,
    endpoint_url: str,
    project_id: int | None = None,
    domain_id: int | None = None,
    is_active: bool = True,
    description: str | None = None,
    tool_version: str = "mock-cypher-v0.1",
):
    source = (
        await db.execute(
            select(DataSource).where(
                DataSource.code == code,
                DataSource.project_id == project_id,
                DataSource.domain_id == domain_id,
            )
        )
    ).scalar_one_or_none()
    fields = {
        "code": code,
        "name": name,
        "kind": DataSourceKind.CYPHER_TOOL.value,
        "endpoint_url": endpoint_url,
        "description": description or name,
        "timeout_seconds": 10.0,
        "max_rows": 200,
        "tool_version": tool_version,
        "is_active": is_active,
        "project_id": project_id,
        "domain_id": domain_id,
    }
    if source is None:
        source = DataSource(**fields)
        db.add(source)
        await db.flush()
    else:
        for key, value in fields.items():
            setattr(source, key, value)
    if is_active:
        source.last_probe_status = "OK"
        source.last_probe_latency_ms = 12.5
        source.last_probe_at = certified_at() + timedelta(minutes=5)
        source.last_probe_message = "探活成功：Mock Cypher 执行器可用"
    else:
        source.last_probe_status = "FAILED"
        source.last_probe_latency_ms = 8.0
        source.last_probe_at = certified_at() + timedelta(minutes=6)
        source.last_probe_message = "数据源已停用，未探活"
    await db.flush()
    return source


async def get_or_create_capability(
    db: AsyncSession,
    *,
    key: str,
    name: str,
    source: DataSource,
    query_text: str,
    project_id: int | None = None,
    domain_id: int | None = None,
    status: str = "CERTIFIED",
    version: int = 1,
    is_active: bool = True,
    intent_patterns: list[str] | None = None,
    params_schema: list[dict[str, Any]] | None = None,
    description: str | None = None,
    forked_from_id: int | None = None,
    forked_from_version: int | None = None,
    deprecated_at: datetime | None = None,
):
    capability = (
        await db.execute(
            select(Capability).where(
                Capability.key == key,
                Capability.project_id == project_id,
                Capability.domain_id == domain_id,
            )
        )
    ).scalar_one_or_none()
    fields = {
        "key": key,
        "name": name,
        "kind": "CYPHER",
        "description": description or name,
        "source_id": source.id,
        "source_code": source.code,
        "query_text": query_text,
        "params_schema": params_schema
        or [
            {
                "name": "phone",
                "label": "手机号",
                "type": "entity",
                "required": True,
                "description": "演示号码，如 13800138000",
            }
        ],
        "param_binding": {"phone": "phone", "period": "period"},
        "intent_patterns": intent_patterns or [],
        "lookup_queries": {
            "entity:phone": "MATCH (s:Subscriber) RETURN s.phone AS phone, s.customer AS label LIMIT 20"
        },
        "status": status,
        "version": version,
        "is_active": is_active,
        "project_id": project_id,
        "domain_id": domain_id,
        "forked_from_id": forked_from_id,
        "forked_from_version": forked_from_version,
        "deprecated_at": deprecated_at,
    }
    if status == "CERTIFIED":
        fields.update(
            {
                "cert_result": {
                    "total": 5,
                    "detected": 5,
                    "false_kills": 0,
                    "baseline_passed": True,
                    "dataset_version": DATASET_VERSION,
                    "checked_at": VERIFIED_AT,
                },
                "certified_at": certified_at(),
                "certified_by": TELE_OWNER,
            }
        )
    else:
        fields.update({"cert_result": None, "certified_at": None, "certified_by": None})
    if capability is None:
        capability = Capability(**fields)
        db.add(capability)
        await db.flush()
    else:
        for key_name, value in fields.items():
            setattr(capability, key_name, value)
        await db.flush()
    return capability


TELEMETRY_COLLECTOR_CONFIG: dict[str, Any] = {
    "health_path": "/health",
    "sync_session_step": {
        "enabled": True,
        "method": "GET",
        "path": "/api/telemetry/session/list",
        "query_params": {"sessionId": "{{session_id}}"},
        "turns_array_path": "$.data.items[*]",
        "turn_match_by": "index_or_query",
        "track_key": "session_sync",
        "track_label": "底座会话实时链",
        "field_mapping": {
            "model_thinking": "$.thinking",
            "nodes": "$.steps[*]",
            "data_queries_rule": {
                "from_nodes_where": "$.kind in ['SQL', 'CYPHER']",
                "statement_path": "$.input.query",
                "result_path": "$.output",
            },
        },
    },
    "async_detail_pipeline": {
        "enabled": True,
        "track_key": "detail_async",
        "track_label": "底座深度异步链",
        "search_step": {
            "method": "POST",
            "path": "/api/telemetry/trace/query-list",
            "body": {"agentCode": "{{binding.agent_code}}"},
            "items_path": "$.data.records[*]",
        },
        "filter_match_rules": {
            "strategy": "ALL_MATCH",
            "predicates": [
                {
                    "item_field": "$.userQuery",
                    "equals_turn_field": "query",
                    "normalize": "trim",
                }
            ],
        },
        "detail_step": {
            "method": "GET",
            "path": "/api/telemetry/trace/detail",
            "query_params": {"traceId": "{{matched.traceId}}"},
            "field_mapping": {
                "model_thinking": "$.data.reasoningContent",
                "nodes": "$.data.spans[*]",
                "data_queries_path": "$.data.dbExecutions[*]",
                "data_query_schema": {
                    "engine": "$.engine",
                    "tool_name": "$.toolName",
                    "statement": "$.script",
                    "params": "$.params",
                    "status": "$.status",
                    "latency_ms": "$.costMs",
                    "columns": "$.result.columns",
                    "rows": "$.result.rows",
                    "raw_result": "$.result",
                },
            },
        },
    },
}


async def get_or_create_telemetry_provider(
    db: AsyncSession,
    *,
    code: str,
    name: str,
    base_url: str,
    project_id: int | None = None,
    domain_id: int | None = None,
    is_active: bool = True,
    version: int = 1,
    async_retry_delays: list[float] | None = None,
    forked_from_id: int | None = None,
    forked_from_version: int | None = None,
    deprecated_at: datetime | None = None,
) -> TelemetryProvider:
    provider = (
        await db.execute(
            select(TelemetryProvider).where(
                TelemetryProvider.code == code,
                TelemetryProvider.project_id == project_id,
                TelemetryProvider.domain_id == domain_id,
            )
        )
    ).scalar_one_or_none()
    fields = {
        "code": code,
        "name": name,
        "provider_type": "GENERIC_HTTP",
        "base_url": base_url,
        "auth_config": {
            "type": "bearer",
            "token_encrypted": encrypt_value("mock-telemetry-token"),
        },
        "sync_timeout_seconds": 3.0,
        "async_retry_delays": async_retry_delays or [1, 1, 1, 1],
        "collector_config": TELEMETRY_COLLECTOR_CONFIG,
        "is_active": is_active,
        "project_id": project_id,
        "domain_id": domain_id,
        "version": version,
        "forked_from_id": forked_from_id,
        "forked_from_version": forked_from_version,
        "deprecated_at": deprecated_at,
    }
    if provider is None:
        provider = TelemetryProvider(**fields)
        db.add(provider)
        await db.flush()
    else:
        for key, value in fields.items():
            setattr(provider, key, value)
        await db.flush()
    return provider


def _target_env_spec(
    *,
    name: str,
    description: str,
    api_path: str = "/api/v1/chat",
    is_stream: bool = False,
    telemetry_provider_id: int | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "base_url": settings.mock_target_base_url,
        "health_path": "/health",
        "api_method": "POST",
        "api_path": api_path,
        "headers_template": {"X-Tenant-Id": "{{tenant_id}}"},
        "body_template": {
            "query": "{{query}}",
            "session_id": "{{session_id}}",
            "history": "{{history}}",
        },
        "is_stream": is_stream,
        "extractors": {
            "final_answer": "$.data.answer",
            "session_id": "$.data.session_id",
            "intent": "$.data.intent",
            "generated_sql": "$.data.generated_sql",
            "api_params": "$.data.api_params",
            "raw_db_data": "$.data.raw_db_data",
            "tool_calls": "$.data.tool_calls",
        },
        "pre_hook": None,
        "pre_hooks": None,
        "cookies_template": None,
        "telemetry_provider_id": telemetry_provider_id,
        "telemetry_binding": (
            {
                "agent_code": "telecom-agent",
                "sync_enabled": True,
                "async_enabled": True,
            }
            if telemetry_provider_id is not None
            else None
        ),
        "basic_auth": None,
        "session_mode": "SERVER_RETURNED",
        "timeout_seconds": 60,
        "verify_ssl": False,
    }


async def get_or_create_environment(
    db: AsyncSession,
    *,
    code: str,
    spec: dict[str, Any],
    variables: list[dict[str, Any]],
    is_active: bool = True,
    visibility: str = "SHARED",
    owner_user_id: int | None = None,
    allow_dev_debug: bool = False,
    share_template_in_domain: bool = False,
    is_archived: bool = False,
    last_used_at: datetime | None = None,
) -> Environment:
    env = (
        await db.execute(select(Environment).where(Environment.code == code))
    ).scalar_one_or_none()
    payload = {
        **spec,
        "code": code,
        "is_active": is_active,
        "visibility": visibility,
        "owner_user_id": owner_user_id,
        "allow_dev_debug": allow_dev_debug,
        "share_template_in_domain": share_template_in_domain,
        "is_archived": is_archived,
        "last_used_at": last_used_at,
    }
    if env is None:
        env = Environment(variables=[], **payload)
        db.add(env)
        await db.flush()
    else:
        for key, value in payload.items():
            setattr(env, key, value)
        await db.flush()

    desired = {item["key"]: item for item in variables}
    for item in list(env.variables):
        if item.key not in desired:
            await db.delete(item)
    existing = {item.key: item for item in env.variables}
    for key, item in desired.items():
        encrypted = encrypt_value(str(item["value"]))
        if key in existing:
            existing[key].value_encrypted = encrypted
            existing[key].is_secret = bool(item.get("is_secret", False))
            existing[key].description = item.get("description")
        else:
            env.variables.append(
                EnvironmentVariable(
                    key=key,
                    value_encrypted=encrypted,
                    is_secret=bool(item.get("is_secret", False)),
                    description=item.get("description"),
                )
            )
    await db.flush()
    return env


# ---------------------------------------------------------------------- #
# ARCH-010：用例资产工作台演示数据（分类 / 自定义字段 / 默认视图）
# ---------------------------------------------------------------------- #
_WORKBENCH_CATEGORY_MAP: tuple[tuple[str, str, str | None], ...] = (
    ("账单与费用", "账单", "#4f46e5"),
    ("账单与费用/契约用例", "契约用例", "#6366f1"),
    ("套餐与规划", "套餐规划", "#0ea5e9"),
    ("套餐与规划/契约用例", "契约用例", "#38bdf8"),
    ("异常与归因", "异常归因", "#f59e0b"),
    ("异常与归因/契约用例", "契约用例", "#fbbf24"),
)


async def seed_case_workbench_assets(db: AsyncSession, *, project_id: int, operator: str = "system") -> dict[str, int]:
    """幂等补齐 ARCH-010 演示分类、自定义字段与团队默认视图。"""
    from agent_eval.models.case_workbench import (
        CaseCategory,
        CaseFieldDefinition,
        CaseSavedView,
    )
    from agent_eval.models.test_case import TestCase

    categories: dict[str, CaseCategory] = {}
    for path, name, color in _WORKBENCH_CATEGORY_MAP:
        parent_path = path.rsplit("/", 1)[0] if "/" in path else None
        parent = categories.get(parent_path) if parent_path else None
        row = (
            await db.execute(
                select(CaseCategory).where(
                    CaseCategory.name == name,
                    CaseCategory.project_id == int(project_id),
                    CaseCategory.parent_id.is_(None)
                    if parent is None
                    else CaseCategory.parent_id == parent.id,
                    CaseCategory.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = CaseCategory(
                project_id=int(project_id),
                parent_id=parent.id if parent is not None else None,
                name=name,
                path="",
                depth=(parent.depth + 1) if parent is not None else 1,
                sort_order=len(categories) * 10,
                color=color,
                created_by=operator,
                updated_by=operator,
            )
            db.add(row)
            await db.flush()
            row.path = f"{parent.path if parent is not None else '/'}{row.id}/"
        categories[path] = row

    fields_spec = (
        {
            "key": "business_line",
            "label": "业务线",
            "field_type": "SELECT",
            "options": [
                {"value": "账单", "label": "账单"},
                {"value": "套餐规划", "label": "套餐规划"},
                {"value": "异常归因", "label": "异常归因"},
            ],
            "show_in_list": True,
            "sort_order": 10,
        },
        {
            "key": "launch_batch",
            "label": "上线批次",
            "field_type": "TEXT",
            "options": None,
            "show_in_list": True,
            "sort_order": 20,
        },
    )
    for spec in fields_spec:
        exists = (
            await db.execute(
                select(CaseFieldDefinition).where(
                    CaseFieldDefinition.key == spec["key"],
                    CaseFieldDefinition.project_id == int(project_id),
                    CaseFieldDefinition.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            db.add(
                CaseFieldDefinition(
                    project_id=int(project_id),
                    **spec,
                    required=False,
                    applies_to="ALL",
                    created_by=operator,
                    updated_by=operator,
                )
            )
    await db.flush()

    view = (
        await db.execute(
            select(CaseSavedView).where(
                CaseSavedView.scope == "TEAM",
                CaseSavedView.project_id == int(project_id),
                CaseSavedView.name == "默认工作台",
                CaseSavedView.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if view is None:
        db.add(
            CaseSavedView(
                project_id=int(project_id),
                owner_user_id=None,
                scope="TEAM",
                name="默认工作台",
                description="分类树 + 执行态 + 近 10 次趋势的默认团队视图",
                config={
                    "layout": "TABLE",
                    "density": "COMFORTABLE",
                    "groupBy": "",
                    "sortBy": "updated_at",
                    "sortDir": "desc",
                    "sidebarVisible": True,
                    "sidebarWidth": 248,
                },
                created_by=operator,
                updated_by=operator,
            )
        )

    cases = list(
        (
            await db.execute(select(TestCase).where(TestCase.deleted_at.is_(None), TestCase.project_id == int(project_id)))
        )
        .scalars()
        .all()
    )
    updated = 0
    for case in cases:
        code = str(case.code or "")
        if code.startswith("PLAN-"):
            category = categories.get("套餐与规划")
            business_line = "套餐规划"
        elif code.startswith("CAUSE-"):
            category = categories.get("异常与归因")
            business_line = "异常归因"
        else:
            category = categories.get("账单与费用")
            business_line = "账单"
        if category is not None:
            case.category_id = category.id
        custom_fields = dict(case.custom_fields or {})
        custom_fields.setdefault("business_line", business_line)
        custom_fields.setdefault("launch_batch", "2026-12")
        case.custom_fields = custom_fields
        updated += 1
    await db.flush()
    return {
        "categories": len(categories),
        "fields": len(fields_spec),
        "cases": updated,
    }
