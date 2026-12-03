"""执行上下文加载：环境、模型、Prompt 模板解析与引用策略。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload, selectinload

from billing_qa.core.asset_scope import resolve_l2_by_code
from billing_qa.core.config import settings
from billing_qa.core.exceptions import ValidationError
from billing_qa.core.logging import get_logger
from billing_qa.db.session import current_domain_id, current_project_id
from billing_qa.models.enums import ModelRole, TemplateStrategy, TemplateType
from billing_qa.models.environment import Environment
from billing_qa.models.prompt_template import PromptTemplate, PromptTemplateVersion
from billing_qa.services.adapter.target_api import EnvContext
from billing_qa.services.llm.client import ModelContext
from billing_qa.services.llm.registry import (
    resolve_context,
    resolve_contexts,
    resolve_unique_context,
)

DEFAULT_SIMULATOR_CODE = "SIM_DEFAULT_BILLING_USER"
DEFAULT_JUDGE_CODE = "JUDGE_DEFAULT_ZERO_TOLERANCE"
DEFAULT_SELF_CHECK_CODE = "SELF_CHECK_DEFAULT"

logger = get_logger(__name__)


@dataclass
class ExecutionContext:
    env: EnvContext
    simulator_model: ModelContext | None
    judge_models: list[ModelContext]
    simulator_prompt: str
    simulator_prompt_version: int | None
    judge_prompt: str
    judge_prompt_version: int | None
    judge_strategy: str
    pass_threshold: float
    judge_temperature: float | None = None
    # ---- 失败追问自检模板（LLM 裁决失败后追问被测 Agent）----
    self_check_prompt: str | None = None
    self_check_prompt_version: int | None = None
    self_check_template_code: str | None = None
    self_check_template_name: str | None = None
    warnings: list[str] = field(default_factory=list)


def _prompt_scope_rank():
    """Prompt 资产优先级：阶段私有 > 业务域共享 > 平台共享。"""
    return case(
        (PromptTemplate.project_id.is_not(None), 0),
        (PromptTemplate.domain_id.is_not(None), 1),
        else_=2,
    )


async def resolve_template(
    db: AsyncSession,
    template_id: int | None,
    strategy: str,
    pinned_version: int | None,
    expected_type: TemplateType,
    default_code: str,
) -> tuple[PromptTemplate, PromptTemplateVersion]:
    """按 LATEST / PINNED 策略解析模板版本。"""
    template: PromptTemplate | None = None
    if template_id:
        # 只用模板标量字段，版本正文由下方 PromptTemplateVersion 查询按需
        # 取一条；noload 避免触发 versions selectin 把全部历史版本 content
        # （每份数 KB）加载后丢弃——每次执行要解析 2~3 个模板。
        template = await db.get(
            PromptTemplate,
            template_id,
            options=[noload(PromptTemplate.versions)],
        )
    if template is None:
        template = await resolve_l2_by_code(
            db,
            PromptTemplate,
            PromptTemplate.code,
            default_code,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
        )
    if template is None:
        raise ValidationError(f"未找到可用的 Prompt 模板（默认编码 {default_code}）")
    if not template.is_active:
        raise ValidationError(f"Prompt 模板 {template.code} 已停用，请启用或更换模板")
    if template.template_type != expected_type:
        raise ValidationError(
            f"模板 {template.code} 类型为 {template.template_type}，期望 {expected_type}"
        )

    target_version: int | None
    if strategy == TemplateStrategy.PINNED and pinned_version:
        target_version = pinned_version
    else:
        target_version = template.current_version

    version_row = (
        await db.execute(
            select(PromptTemplateVersion).where(
                PromptTemplateVersion.template_id == template.id,
                PromptTemplateVersion.version == target_version,
            )
        )
    ).scalar_one_or_none()
    if version_row is None:
        version_row = (
            await db.execute(
                select(PromptTemplateVersion)
                .where(PromptTemplateVersion.template_id == template.id)
                .order_by(PromptTemplateVersion.version.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if version_row is None:
        raise ValidationError(f"模板 {template.code} 没有任何可用版本")
    return template, version_row


async def _default_self_check_template_id(db: AsyncSession) -> int | None:
    """未显式指定模板时，自动选择最近更新的启用「失败追问自检」模板。

    自检模板没有用例级绑定入口：执行时按类型自动取资产，保证用户新建/更新的
    SELF_CHECK 模板无需额外配置即可生效；没有启用模板时回退内置默认编码。
    """
    return (
        await db.execute(
            select(PromptTemplate.id)
            .where(
                PromptTemplate.template_type == TemplateType.SELF_CHECK,
                PromptTemplate.is_active.is_(True),
            )
            .order_by(_prompt_scope_rank(), PromptTemplate.updated_at.desc(), PromptTemplate.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _load_model(
    db: AsyncSession, model_id: int | None, role: ModelRole
) -> ModelContext:
    """统一走模型注册表：显式 id 优先，缺省取该角色 id 最小的启用模型。"""
    return await resolve_context(db, model_id=model_id, roles=(role,))


async def load_execution_context(
    db: AsyncSession,
    snapshot: dict[str, Any],
    *,
    default_environment_id: int | None = None,
) -> ExecutionContext:
    """根据用例快照加载一次执行所需的全部依赖。

    环境优先级：任务显式指定的环境 > 用例快照中的环境。批量任务创建时若选择了
    环境，表示用户要求整批用例都跑在该环境上，不能被用例自身的绑定覆盖。
    """
    environment_id = default_environment_id or snapshot.get("environment_id")
    if not environment_id:
        raise ValidationError("用例未绑定执行环境，且任务未指定环境")
    env = (
        await db.execute(
            select(Environment)
            .options(selectinload(Environment.variables))
            .where(Environment.id == environment_id)
        )
    ).scalar_one_or_none()
    if env is None:
        raise ValidationError("执行环境不存在或已被删除")
    if not env.is_active:
        raise ValidationError(f"环境 {env.name} 已停用")

    case_type = str(snapshot.get("case_type") or "SINGLE")
    needs_simulator = case_type == "DYNAMIC_MULTI"

    # 模拟器模型与模板仅动态多轮用例需要，避免无模拟器配置时误阻塞单轮/静态多轮执行。
    simulator_model: ModelContext | None = None
    if needs_simulator:
        simulator_model = await resolve_unique_context(db, ModelRole.SIMULATOR)

    judge_ids: list[int] = [
        int(item) for item in (snapshot.get("judge_model_ids") or []) if str(item).isdigit()
    ]
    # 批量解析（缓存 + 单条 IN 查询，替代逐个 db.get 的 N+1）；
    # 校验口径与 registry.resolve_model 完全一致：存在、启用、角色匹配。
    judge_models: list[ModelContext] = await resolve_contexts(
        db, judge_ids, ModelRole.JUDGE
    )
    if not judge_models:
        judge_models.append(await _load_model(db, None, ModelRole.JUDGE))

    overrides = snapshot.get("prompt_overrides") or {}
    simulator_override = (overrides.get("simulator") or "").strip()
    judge_override = (overrides.get("judge") or "").strip()

    simulator_prompt = ""
    simulator_version: int | None = None
    if simulator_override:
        simulator_prompt = simulator_override
    elif needs_simulator:
        _, sim_row = await resolve_template(
            db,
            snapshot.get("simulator_template_id"),
            snapshot.get("simulator_template_strategy") or TemplateStrategy.LATEST,
            snapshot.get("simulator_template_version"),
            TemplateType.USER_SIMULATOR,
            DEFAULT_SIMULATOR_CODE,
        )
        simulator_prompt = sim_row.content
        simulator_version = sim_row.version

    judge_version: int | None = None
    if judge_override:
        judge_prompt = judge_override
    else:
        _, judge_row = await resolve_template(
            db,
            snapshot.get("judge_template_id"),
            snapshot.get("judge_template_strategy") or TemplateStrategy.LATEST,
            snapshot.get("judge_template_version"),
            TemplateType.LLM_JUDGE,
            DEFAULT_JUDGE_CODE,
        )
        judge_prompt = judge_row.content
        judge_version = judge_row.version

    threshold = snapshot.get("pass_threshold")

    # 追问自检模板：单用例 prompt_overrides.self_check 可覆写正文；
    # 内置模板缺失时降级为「自检不可用」，不阻塞正常执行。
    warnings: list[str] = []
    self_check_override = (overrides.get("self_check") or "").strip()
    self_check_prompt: str | None = None
    self_check_version: int | None = None
    self_check_code: str | None = None
    self_check_name: str | None = None
    if self_check_override:
        self_check_prompt = self_check_override
        self_check_code = "PROMPT_OVERRIDE"
        self_check_name = "用例自定义覆写"
    else:
        try:
            # 未在用例快照中指定模板时，按 SELF_CHECK 类型自动选择启用的资产。
            self_check_template_id = snapshot.get("self_check_template_id")
            if not self_check_template_id:
                self_check_template_id = await _default_self_check_template_id(db)
            self_check_tpl, self_check_row = await resolve_template(
                db,
                self_check_template_id,
                snapshot.get("self_check_template_strategy") or TemplateStrategy.LATEST,
                snapshot.get("self_check_template_version"),
                TemplateType.SELF_CHECK,
                DEFAULT_SELF_CHECK_CODE,
            )
            self_check_prompt = self_check_row.content
            self_check_version = self_check_row.version
            self_check_code = self_check_tpl.code
            self_check_name = self_check_tpl.name
        except ValidationError as exc:
            logger.warning("追问自检模板不可用，自检将被跳过: %s", exc)
            warnings.append(f"追问自检模板不可用: {exc}")

    return ExecutionContext(
        env=EnvContext.from_orm(env),
        simulator_model=simulator_model,
        judge_models=judge_models,
        simulator_prompt=simulator_prompt,
        simulator_prompt_version=simulator_version,
        judge_prompt=judge_prompt,
        judge_prompt_version=judge_version,
        judge_strategy=snapshot.get("judge_strategy") or "AVG",
        pass_threshold=float(threshold) if threshold is not None else settings.pass_threshold,
        self_check_prompt=self_check_prompt,
        self_check_prompt_version=self_check_version,
        self_check_template_code=self_check_code,
        self_check_template_name=self_check_name,
        warnings=warnings,
    )
