"""测试用例管理：CRUD、版本审计、Diff/回滚、导入导出、历史执行与对比。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from collections import deque
from collections.abc import AsyncIterator
from copy import deepcopy
from enum import Enum
from typing import Any, Literal, NamedTuple

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import and_, cast, func, or_, select, update
from sqlalchemy import case as sql_case
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, noload
from starlette.background import BackgroundTask

from agent_eval.api.v1.environments import assert_environment_access
from agent_eval.api.v1.serializers import (
    EXECUTION_ITEM_COLUMNS,
    build_execution_detail,
    case_to_out,
)

# 复用批次导出的行组装 / 文件名助手（tasks.py 不反向依赖本模块，无循环导入）
from agent_eval.api.v1.tasks import (
    _judge_notes,
    _judge_payload,
    _safe_filename_part,
    _snapshot_value,
    _turn_payload,
)
from agent_eval.core.asset_scope import diagnose_missing_l2_codes, resolve_l2_map_by_codes
from agent_eval.core.audit import fit_audit_value, sanitize_audit_detail
from agent_eval.core.authz import (
    get_current_project,
    is_platform_admin,
    require_any,
    require_module_access,
    require_permission,
)
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser, ProjectInfo, current_project_stage_var
from agent_eval.core.exceptions import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.logging import get_logger
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.search import json_array_keyword_condition, keyword_condition
from agent_eval.core.security import get_current_operator, get_current_user
from agent_eval.db.base import now
from agent_eval.db.session import (
    SessionLocal,
    current_domain_id,
    current_project_id,
    get_db,
    open_bypass_session,
    temporary_bypass_rls,
)
from agent_eval.models.case_workbench import CaseExecutionStat
from agent_eval.models.enums import (
    CaseType,
    ExecutionSource,
    ExecutionStatus,
    GradingMode,
    ModelRole,
    RevisionChangeType,
    TemplateStrategy,
    TemplateType,
)
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysAuditLog
from agent_eval.models.workspace import Project
from agent_eval.schemas.case import (
    CaseBatchDeleteRequest,
    CaseBatchDeleteResult,
    CaseBatchRestoreRequest,
    CaseBatchRestoreResult,
    CaseCreate,
    CaseDebugRequest,
    CaseExecutionItem,
    CaseFreezeRequest,
    CaseOut,
    CaseReviewRequest,
    CaseTierUpdate,
    CaseTrend,
    CaseUpdate,
    DiffChange,
    FactAtomView,
    FactVerifyRequest,
    ImportItemResult,
    ImportResult,
    ImportRowError,
    RevisionDiff,
    RevisionOut,
    RollbackRequest,
    RunCompare,
    RunCompareSide,
    TrendPoint,
    normalize_request_variables,
)
from agent_eval.schemas.case_ai import CaseAIDraftRequest, CaseAIDraftResponse
from agent_eval.schemas.case_workbench import CaseExecStatOut
from agent_eval.schemas.common import MessageResponse, Page
from agent_eval.schemas.task import ExecutionDetail
from agent_eval.services.author import generate_case_drafts
from agent_eval.services.case_workbench import fields as field_service
from agent_eval.services.case_workbench.exec_stats import exec_status_sql
from agent_eval.services.engine.debug_slot import build_debug_holder, debug_concurrency_slots
from agent_eval.services.engine.executor import CaseExecutor
from agent_eval.services.facts import (
    VERIFIED_STATUSES,
    build_verified_ledger,
    ensure_review_gate,
    find_fact,
    iter_envelope_facts,
)
from agent_eval.services.io.case_history_report import (
    CaseHistoryStatsAccumulator,
    iter_case_history_jsonl,
)
from agent_eval.services.io.case_import import (
    extract_custom_fields,
    normalize_record,
    resolve_references,
    split_model_codes,
)
from agent_eval.services.io.excel import (
    CUSTOM_FIELD_DISABLED_SUFFIX,
    EXCEL_COLUMNS,
    MAX_CASE_EXPORT_ROWS,
    append_cases_export_rows,
    assert_import_row_count,
    create_cases_export_workbook,
    parse_excel,
)
from agent_eval.services.io.execution_excel import (
    bool_text,
    case_status_label,
    case_type_label,
    enrich_result_rows,
    error_kind_label,
    format_datetime,
    grading_mode_label,
    manual_issue_type_label,
    root_cause_label,
    self_check_status_label,
    source_label,
    status_label,
)
from agent_eval.services.io.streaming_excel import write_case_history_workbook
from agent_eval.services.revision.refs import refresh_template_refs
from agent_eval.services.revision.snapshot import (
    REVIEW_INVALIDATING_FIELDS,
    SNAPSHOT_FIELDS,
    build_snapshot,
    diff_snapshots,
    summarize_changes,
)
from agent_eval.services.storage.hydrate import (
    hydrate_execution_records,
    hydrate_slot,
    plan_hydrate_chunks,
    release_hydrated_records,
)

router = APIRouter(
    prefix="/cases",
    tags=["测试用例"],
    dependencies=[
        Depends(get_current_project),
        Depends(
            require_module_access(
                "case:read",
                (
                    "case:create",
                    "case:update",
                    "case:delete",
                    "case:import",
                    "case:review",
                    "case:freeze",
                    "case:rollback",
                    "case:debug",
                    "case:tier_golden",
                ),
            )
        )
    ],
)

logger = get_logger(__name__)

# 批量导入单文件体积上限（20 MB），防止超大上传撑爆内存
_MAX_IMPORT_BYTES = 20 * 1024 * 1024

# 已评审通过后修改这些字段会让旧评审结论失效，需要自动退回待评审（复用共享常量）
_AUTO_RETURN_FIELDS = set(REVIEW_INVALIDATING_FIELDS)


#: ``CaseBase.dataset_version`` 的 schema 默认值：未显式传入时并不代表「冻结」语义。
_DEFAULT_DATASET_VERSION = "v1"


async def _persist_cleared_dataset_version(
    db: AsyncSession, case: TestCase
) -> None:
    """显式清空 dataset_version，绕过 TestCase 列 Python default="v1" 的 INSERT 覆盖。"""
    await db.execute(
        update(TestCase).where(TestCase.id == case.id).values(dataset_version=None)
    )
    case.dataset_version = None


def _enforce_case_workflow_rbac(
    user: CurrentUser,
    data: dict[str, Any],
    *,
    existing: TestCase | None = None,
    explicit_fields: set[str] | None = None,
) -> None:
    """防止绕过 /review 与 /freeze 接口直接写入评审结论、自审通过或篡改冻结版本。

    ``dataset_version`` 是「已冻结进数据集」的治理标记：
    * 编辑已有用例：只有值真正发生变化才要求 ``case:freeze``；
    * 新建 / 导入：schema 默认值 ``"v1"``（或未传）不代表冻结，不得因此拦截
      持有 ``case:create`` / ``case:import`` 的 ``PROJECT_RUNNER``；仅当调用方
      **显式**传入非空且非默认的版本号（即伪造冻结标记）时才要求 ``case:freeze``。
    """
    if "review_status" in data and data["review_status"] is not None:
        target_status = str(data["review_status"]).upper()
        current_status = (
            str(existing.review_status or "").upper() if existing is not None else None
        )
        if existing is None or target_status != current_status:
            needs_review_permission = target_status in {"APPROVED", "REJECTED"} or (
                existing is not None
                and current_status == "APPROVED"
                and target_status != "APPROVED"
            )
            if (
                needs_review_permission
                and PermissionCode.CASE_REVIEW.value not in user.permissions
            ):
                raise ForbiddenError(
                    "设置评审结论（APPROVED/REJECTED）或修改已审批用例结论需要 case:review 权限"
                )
            if (
                target_status == "APPROVED"
                and not is_platform_admin(user)
                and (existing is None or existing.created_by == user.username)
            ):
                raise ForbiddenError("非系统管理员不能自审自己创建的用例")
    # B-03：显式 dataset_version: null 变更既有冻结版本同样必须要求 case:freeze 权限。
    if "dataset_version" not in data:
        return
    version = data["dataset_version"]
    if existing is not None:
        changed = version != existing.dataset_version
    else:
        if version is None:
            return
        explicit = explicit_fields if explicit_fields is not None else set(data)
        changed = bool(
            "dataset_version" in explicit
            and str(version).strip()
            and str(version).strip() != _DEFAULT_DATASET_VERSION
        )
    if changed and PermissionCode.CASE_FREEZE.value not in user.permissions:
        raise ForbiddenError("设置或修改数据集版本需要 case:freeze 权限")


def _validate_merged_case(
    case: TestCase,
    merged: dict[str, Any],
    updates: dict[str, Any],
) -> None:
    """用 CaseCreate 校验更新/导入合并后的完整用例不变量，并回写归一化结果。"""
    candidate = {**merged, "code": case.code, "case_type": case.case_type}
    try:
        validated = CaseCreate.model_validate(candidate)
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        msg = first.get("msg") or str(exc)
        raise ValidationError(f"用例字段校验失败: {msg}") from exc
    normalized = validated.model_dump()
    if "turns" in updates and normalized.get("turns") is not None:
        updates["turns"] = normalized["turns"]
        merged["turns"] = normalized["turns"]
    # B-01：HIGH 风险升为 PENDING 时同步清空冻结数据集版本与评审人，避免遗留旧治理标记。
    if (
        normalized.get("review_status") == "PENDING"
        and str(merged.get("review_status") or "").upper() == "NOT_REQUIRED"
    ):
        updates["review_status"] = "PENDING"
        merged["review_status"] = "PENDING"
        updates["dataset_version"] = None
        merged["dataset_version"] = None
        updates["reviewed_by"] = None
        merged["reviewed_by"] = None


# ---------------------------------------------------------------------- #
# 基础工具
# ---------------------------------------------------------------------- #
async def _get_case(
    db: AsyncSession,
    case_id: int,
    *,
    include_deleted: bool = False,
    for_update: bool = False,
) -> TestCase:
    if for_update:
        stmt = select(TestCase).where(TestCase.id == case_id).with_for_update()
        case = (await db.execute(stmt)).scalar_one_or_none()
    else:
        case = await db.get(TestCase, case_id)
    if case is None or (case.deleted_at is not None and not include_deleted):
        raise NotFoundError("测试用例不存在或已删除")
    return case


async def _ensure_case_code_available(db: AsyncSession, code: str) -> None:
    """R2-D07：创建/导入碰撞软删 code 时明确提示回收站用例 ID 与处理方式。"""
    row = (
        await db.execute(
            select(TestCase.id, TestCase.deleted_at).where(TestCase.code == code)
        )
    ).first()
    if row is None:
        return
    existing_id = int(row[0])
    if row[1] is not None:
        raise ConflictError(
            f"用例编号 {code} 已被回收站用例（ID {existing_id}）占用："
            f"该编号位于回收站，请先恢复该用例或更换编号"
        )
    raise ConflictError(f"用例编号 {code} 已存在")


async def _ensure_case_exists(db: AsyncSession, case_id: int) -> None:
    """存在性探针：分页/趋势等只判存在的端点避免整行加载大 JSON 列，同时严格排除软删除记录。"""
    exists_id = await db.scalar(
        select(TestCase.id).where(
            TestCase.id == case_id, TestCase.deleted_at.is_(None)
        )
    )
    if exists_id is None:
        raise NotFoundError("测试用例不存在或已删除")


async def _validate_references(
    db: AsyncSession,
    data: dict[str, Any],
    *,
    valid_env_ids: set[int] | None = None,
    template_types: dict[int, str] | None = None,
    model_roles: dict[int, str] | None = None,
    user: CurrentUser | None = None,
) -> None:
    environment_id = data.get("environment_id")
    if environment_id:
        env_id = int(environment_id)
        if valid_env_ids is not None:
            if env_id not in valid_env_ids:
                raise ValidationError("指定的执行环境不存在")
        else:
            env_exists = await db.scalar(select(Environment.id).where(Environment.id == env_id))
            if env_exists is None:
                raise ValidationError("指定的执行环境不存在")
        if user is not None:
            # 用例绑定环境与调试 / 执行走同一条归属校验：不得绑定他人 PERSONAL 环境
            env = await db.get(Environment, env_id)
            if env is None:
                raise ValidationError("指定的执行环境不存在")
            assert_environment_access(env, user)
    simulator_id = data.get("simulator_template_id")
    if simulator_id:
        sim_id = int(simulator_id)
        if template_types is not None:
            if template_types.get(sim_id) != TemplateType.USER_SIMULATOR:
                raise ValidationError("模拟器模板不存在或类型不匹配")
        else:
            template = await db.get(
                PromptTemplate,
                sim_id,
                options=[noload(PromptTemplate.versions)],
            )
            if template is None or template.template_type != TemplateType.USER_SIMULATOR:
                raise ValidationError("模拟器模板不存在或类型不匹配")
    judge_id = data.get("judge_template_id")
    if judge_id:
        jdg_id = int(judge_id)
        if template_types is not None:
            if template_types.get(jdg_id) != TemplateType.LLM_JUDGE:
                raise ValidationError("裁判模板不存在或类型不匹配")
        else:
            template = await db.get(
                PromptTemplate,
                jdg_id,
                options=[noload(PromptTemplate.versions)],
            )
            if template is None or template.template_type != TemplateType.LLM_JUDGE:
                raise ValidationError("裁判模板不存在或类型不匹配")
    for model_id in data.get("judge_model_ids") or []:
        mid = int(model_id)
        if model_roles is not None:
            if model_roles.get(mid) != ModelRole.JUDGE:
                raise ValidationError(f"裁判模型 {model_id} 不存在或角色不匹配")
        else:
            model = await db.get(ModelConfig, mid)
            if model is None or model.role != ModelRole.JUDGE:
                raise ValidationError(f"裁判模型 {model_id} 不存在或角色不匹配")


def _validate_strategy(data: dict[str, Any]) -> None:
    for strategy_key, version_key, label in (
        ("simulator_template_strategy", "simulator_template_version", "模拟器模板"),
        ("judge_template_strategy", "judge_template_version", "裁判模板"),
    ):
        strategy = data.get(strategy_key)
        if strategy == TemplateStrategy.PINNED and not data.get(version_key):
            raise ValidationError(f"{label}选择 PINNED 策略时必须指定版本号")


def _comparable_field_value(value: Any) -> Any:
    """R1-A12：用于导入 upsert 差异判断的结构化归一（忽略 dict 键顺序/枚举包装）。"""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {
            str(key): _comparable_field_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_comparable_field_value(item) for item in value]
    return value


async def _add_revision(
    db: AsyncSession,
    case: TestCase,
    change_type: str,
    operator: str,
    summary: str | None,
) -> TestCaseRevision:
    revision = TestCaseRevision(
        case_id=case.id,
        project_id=case.project_id,
        version=case.current_version,
        change_type=change_type,
        operator=operator,
        summary=summary,
        snapshot=build_snapshot(case),
    )
    db.add(revision)
    return revision


async def _commit_case_change(
    db: AsyncSession, case: TestCase, operator: str, summary: str
) -> CaseOut:
    """保存一次可审计的用例变更（事实取证 / 评审 / 冻结）。"""
    case.updated_by = operator
    case.current_version += 1
    await db.flush()
    await _add_revision(db, case, RevisionChangeType.UPDATE, operator, summary)
    await db.commit()
    enriched = await _enrich_cases(db, [case])
    return enriched[0]


async def _enrich_cases(
    db: AsyncSession,
    cases: list[TestCase],
    *,
    exec_stats: dict[int, CaseExecStatOut] | None = None,
) -> list[CaseOut]:
    env_ids = {case.environment_id for case in cases if case.environment_id}
    template_ids: set[int] = set()
    for case in cases:
        if case.simulator_template_id:
            template_ids.add(case.simulator_template_id)
        if case.judge_template_id:
            template_ids.add(case.judge_template_id)
    env_map: dict[int, str] = {}
    if env_ids:
        rows = (
            await db.execute(select(Environment.id, Environment.name).where(Environment.id.in_(env_ids)))
        ).all()
        env_map = {row[0]: row[1] for row in rows}
    template_map: dict[int, tuple[str | None, str | None]] = {}
    if template_ids:
        rows = (
            await db.execute(
                select(PromptTemplate.id, PromptTemplate.code, PromptTemplate.name).where(
                    PromptTemplate.id.in_(template_ids)
                )
            )
        ).all()
        template_map = {row[0]: (row[1], row[2]) for row in rows}
    if exec_stats is None:
        case_ids = [case.id for case in cases]
        exec_stats = {}
        if case_ids:
            stats = (
                await db.execute(
                    select(CaseExecutionStat).where(
                        CaseExecutionStat.case_id.in_(case_ids),
                        CaseExecutionStat.env_scope_key == 0,
                    )
                )
            ).scalars().all()
            exec_stats = {
                int(stat.case_id): CaseExecStatOut.model_validate(stat) for stat in stats
            }

    def _template_info(template_id: int | None) -> tuple[str | None, str | None]:
        return template_map.get(template_id or 0, (None, None))

    enriched: list[CaseOut] = []
    for case in cases:
        simulator_code, simulator_name = _template_info(case.simulator_template_id)
        judge_code, judge_name = _template_info(case.judge_template_id)
        enriched.append(
            case_to_out(
                case,
                env_name=env_map.get(case.environment_id or 0),
                simulator_code=simulator_code,
                judge_code=judge_code,
                simulator_name=simulator_name,
                judge_name=judge_name,
                exec_stat=exec_stats.get(int(case.id)),
            )
        )
    return enriched


#: 前端 facets / 筛选统一使用的“未设置”哨兵，避免与字面量“未设置”冲突。
EMPTY_FILTER_SENTINEL = "__EMPTY__"


def _text_filter_conditions(column: Any, value: str) -> list[Any]:
    """文本/枚举列等值筛选；``__EMPTY__`` 表示 NULL 或空白。"""
    if value == EMPTY_FILTER_SENTINEL:
        return [or_(column.is_(None), func.trim(column) == "")]
    return [column == value]


def _case_conditions(
    *,
    case_type: CaseType | None = None,
    status: str | None = None,
    tag: str | None = None,
    environment_id: int | None = None,
    grading_mode: GradingMode | None = None,
    review_status: str | None = None,
    owner: str | None = None,
    keyword: str | None = None,
    priority: str | None = None,
    mt_domain: str | None = None,
    suite_track: str | None = None,
    pair_group_id: str | None = None,
) -> list[Any]:
    """列表与导出共用的筛选条件，避免两处口径漂移。"""
    conditions: list[Any] = [TestCase.deleted_at.is_(None)]
    if case_type:
        conditions.append(TestCase.case_type == case_type)
    if status:
        conditions.extend(_text_filter_conditions(TestCase.status, status))
    if environment_id:
        conditions.append(TestCase.environment_id == environment_id)
    if grading_mode:
        conditions.append(TestCase.grading_mode == grading_mode)
    if review_status:
        conditions.append(TestCase.review_status == review_status)
    if priority:
        conditions.extend(_text_filter_conditions(TestCase.priority, priority))
    if isinstance(mt_domain, str) and mt_domain:
        conditions.extend(_text_filter_conditions(TestCase.mt_domain, mt_domain))
    if isinstance(suite_track, str) and suite_track:
        conditions.extend(_text_filter_conditions(TestCase.suite_track, suite_track))
    if isinstance(pair_group_id, str) and pair_group_id:
        conditions.extend(_text_filter_conditions(TestCase.pair_group_id, pair_group_id))
    if owner:
        if owner.strip() == EMPTY_FILTER_SENTINEL:
            # R2-P2-02：负责人 facet 的“未分配”必须是 NULL/空白语义，
            # 不能退化成字面量 ILIKE '__EMPTY__'。
            conditions.extend(
                _text_filter_conditions(TestCase.owner, EMPTY_FILTER_SENTINEL)
            )
        else:
            owner_filter = keyword_condition((TestCase.owner,), owner)
            if owner_filter is not None:
                conditions.append(owner_filter)
    keyword_clauses = [
        clause
        for clause in (
            keyword_condition(
                (TestCase.name, TestCase.code, TestCase.description, TestCase.owner),
                keyword,
            ),
            json_array_keyword_condition(TestCase.tags, keyword),
        )
        if clause is not None
    ]
    if keyword_clauses:
        conditions.append(or_(*keyword_clauses))
    tag_filter = json_array_keyword_condition(TestCase.tags, tag)
    if tag_filter is not None:
        conditions.append(tag_filter)
    return conditions


async def _normalize_custom_fields(
    db: AsyncSession,
    value: dict[str, Any] | None,
    *,
    case_type: str,
    apply_defaults: bool = False,
    field_defs: list[Any] | None = None,
    incoming_keys: set[str] | None = None,
) -> dict[str, Any]:
    project_id = current_project_id()
    payload = dict(value or {})
    if apply_defaults:
        for key, default in (
            await field_service.default_custom_fields(
                db,
                case_type=case_type,
                project_id=project_id,
                field_defs=field_defs,
            )
        ).items():
            payload.setdefault(key, default)
    return await field_service.validate_custom_fields(
        db,
        payload,
        case_type=case_type,
        project_id=project_id,
        field_defs=field_defs,
        incoming_keys=incoming_keys,
    )


def _custom_field_is_unset_condition(
    column: Any,
    field_type: str,
    *,
    dialect: str,
) -> Any:
    """自定义字段“未设置”条件：缺失 / null / 空白，MULTI_SELECT 额外覆盖空数组。"""
    conditions: list[Any] = [
        column.is_(None),
        column.as_string().is_(None),
        column.as_string() == "",
    ]
    if field_type == "MULTI_SELECT" and dialect == "postgresql":
        conditions.extend(
            [
                func.jsonb_typeof(column) == "null",
                func.jsonb_typeof(column) != "array",
                and_(
                    func.jsonb_typeof(column) == "array",
                    func.jsonb_array_length(column) == 0,
                ),
            ]
        )
    return or_(*conditions)


def _custom_field_conditions(
    custom_filters: dict[str, Any],
    field_defs: list[Any] | None = None,
    *,
    dialect: str = "postgresql",
) -> list[Any]:
    """按字段类型生成自定义字段筛选条件。

    - ``MULTI_SELECT``：PostgreSQL 走 JSONB ``@>``（命中 GIN 索引）；
    - ``NUMBER`` / ``BOOLEAN``：使用 JSON 类型转换，避免字符串误匹配；
    - ``None``：筛出未填写（键缺失或显式 null）的用例；
    - 其余标量：文本比较。
    """
    by_key = {str(field.key): field for field in (field_defs or [])}
    conditions: list[Any] = []
    for key, value in custom_filters.items():
        column = TestCase.custom_fields[key]
        field_type = str(getattr(by_key.get(key), "field_type", "") or "").upper()
        if value == EMPTY_FILTER_SENTINEL:
            conditions.append(
                _custom_field_is_unset_condition(
                    column, field_type, dialect=dialect
                )
            )
            continue
        if value is None:
            conditions.append(
                _custom_field_is_unset_condition(
                    column, field_type, dialect=dialect
                )
            )
            continue
        # MULTI_SELECT 即使只选一个值也必须走 JSONB 数组包含语义。
        # R2-A14：分面按单选项展开，桶值是普通选项字符串（如 "A"）；兼容旧版
        # 前端传入 JSON 数组文本（如 '["A"]'）还原为选项列表。普通
        # TEXT / SELECT 字段绝不把字面量 JSON 数组文本解析成数组。
        if field_type == "MULTI_SELECT" and isinstance(value, str):
            parsed_value: list[str] | None = None
            stripped = value.strip()
            if stripped.startswith("["):
                try:
                    loaded = json.loads(stripped)
                except (json.JSONDecodeError, TypeError):
                    loaded = None
                if isinstance(loaded, list):
                    parsed_value = [str(item) for item in loaded]
            value = parsed_value if parsed_value is not None else [value]
        if isinstance(value, list):
            if dialect == "postgresql" and field_type in {"MULTI_SELECT", ""}:
                clauses = [
                    TestCase.custom_fields.op("@>")(cast({key: [item]}, JSONB))
                    for item in value
                ]
            else:
                clauses = [column.as_string() == str(item) for item in value]
            if clauses:
                conditions.append(or_(*clauses))
        elif isinstance(value, bool):
            conditions.append(column.as_boolean() == value)
        elif isinstance(value, (int, float)) and field_type not in {
            "TEXT",
            "TEXTAREA",
            "USER",
            "URL",
            "DATE",
            "DATETIME",
            "SELECT",
        }:
            conditions.append(column.as_float() == float(value))
        else:
            conditions.append(column.as_string() == str(value))
    return conditions


async def _parse_custom_filters(
    db: AsyncSession, raw: str | None
) -> tuple[dict[str, Any], list[Any]]:
    if not raw or not raw.strip():
        return {}, []
    if len(raw) > 8192:
        raise ValidationError("custom_filters 长度超过 8192 字符")
    try:
        parsed_filters = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"custom_filters 不是合法 JSON: {exc}") from exc
    if not isinstance(parsed_filters, dict):
        raise ValidationError("custom_filters 必须是 JSON 对象")
    field_defs = await field_service.list_field_definitions(
        db, project_id=current_project_id()
    )
    allowed_keys = {field.key for field in field_defs}
    unknown_keys = [key for key in parsed_filters if key not in allowed_keys]
    if unknown_keys:
        raise ValidationError(
            f"custom_filters 包含未定义字段: {', '.join(sorted(unknown_keys))}"
        )
    dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
    return parsed_filters, _custom_field_conditions(
        parsed_filters, field_defs, dialect=dialect
    )


async def _apply_case_workbench_filters(
    db: AsyncSession,
    conditions: list[Any],
    *,
    case_tier: str | None,
    risk_level: str | None,
    exec_env_id: int | None,
    exec_status: Literal["PASS", "FAIL", "FLAKY", "NEVER", "ERROR"] | None,
    lucky_pass_only: bool,
    custom_filters: str | None,
) -> tuple[Any, Any]:
    """列表 / 导出 / 批量删除共用的 ARCH-010 工作台筛选。"""
    if case_tier:
        conditions.extend(_text_filter_conditions(TestCase.case_tier, case_tier))
    if risk_level:
        conditions.extend(_text_filter_conditions(TestCase.risk_level, risk_level))
    _, custom_conditions = await _parse_custom_filters(db, custom_filters)
    conditions.extend(custom_conditions)

    exec_scope = int(exec_env_id) if exec_env_id else 0
    stat = aliased(CaseExecutionStat)
    join_condition = and_(
        stat.case_id == TestCase.id,
        stat.project_id == TestCase.project_id,
        stat.env_scope_key == exec_scope,
    )
    # 与 facets 的 exec_status 表达式共用同一口径（D2-03：ERROR 按 last_status 推导，
    # 波动用例不计入 PASS/FAIL/ERROR）。
    stable = or_(stat.flaky_score.is_(None), stat.flaky_score < 0.3)
    if exec_status == "NEVER":
        conditions.append(or_(stat.id.is_(None), stat.last_execution_id.is_(None)))
    elif exec_status == "PASS":
        conditions.append(and_(stat.last_pass_flag.is_(True), stable))
    elif exec_status in {"FAIL", "ERROR"}:
        conditions.append(exec_status_sql(stat) == exec_status)
    elif exec_status == "FLAKY":
        conditions.append(
            and_(stat.last_execution_id.is_not(None), stat.flaky_score >= 0.3)
        )
    if lucky_pass_only:
        conditions.append(stat.last_lucky_pass.is_(True))
    return stat, join_condition


def _exec_status_sort_expression(stat: Any) -> Any:
    """排序用的执行态派生值，与 facets / 筛选的 PASS/FAIL/FLAKY/NEVER/ERROR 一致。

    R1-A17：复用 ``exec_status_sql`` 五态口径，并为 ``ERROR`` 分配独立排序档位
    （NEVER < ERROR < FAIL < FLAKY < PASS），不再把 ERROR 与 FAIL 混为一档。
    """
    status = exec_status_sql(stat)
    return sql_case(
        (status == "NEVER", 0),
        (status == "ERROR", 1),
        (status == "FAIL", 2),
        (status == "FLAKY", 3),
        (status == "PASS", 4),
        else_=0,
    )


# ---------------------------------------------------------------------- #
# CRUD
# ---------------------------------------------------------------------- #
@router.get("", response_model=Page[CaseOut], summary="用例列表")
async def list_cases(
    case_type: CaseType | None = None,
    status: str | None = None,
    tag: str | None = Query(
        default=None, description="用例标签模糊筛选（大小写不敏感，支持分号分隔多个关键词）"
    ),
    environment_id: int | None = None,
    grading_mode: GradingMode | None = None,
    review_status: str | None = None,
    owner: str | None = Query(
        default=None, description="用例负责人模糊筛选（大小写不敏感，支持分号分隔多个关键词）"
    ),
    keyword: str | None = Query(
        default=None, description="搜索编号 / 名称 / 描述 / 标签 / 责任人（支持分号分隔多个关键词）"
    ),
    # ---- ARCH-010 工作台增量筛选 / 排序 ----
    priority: str | None = Query(default=None, description="P0/P1/P2/P3"),
    mt_domain: str | None = None,
    suite_track: str | None = None,
    pair_group_id: str | None = None,
    case_tier: str | None = Query(default=None, description="DEV_WORKING / QA_BASELINE / QA_GOLDEN"),
    risk_level: str | None = Query(default=None, description="LOW / HIGH"),
    exec_env_id: int | None = Query(
        default=None, ge=0, description="执行环境口径；None 或 0 查全正式环境汇总"
    ),
    exec_status: Literal["PASS", "FAIL", "FLAKY", "NEVER", "ERROR"]
    | None = Query(default=None),
    lucky_pass_only: bool = Query(default=False, description="仅看幸运通过"),
    custom_filters: str | None = Query(default=None, description="自定义字段筛选 JSON"),
    sort_by: Literal[
        "updated_at",
        "code",
        "priority",
        "exec_status",
        "pass_rate",
        "fail_streak",
        "last_finished_at",
    ] = Query(default="updated_at"),
    sort_dir: Literal["asc", "desc"] = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[CaseOut]:
    conditions = _case_conditions(
        case_type=case_type,
        status=status,
        tag=tag,
        environment_id=environment_id,
        grading_mode=grading_mode,
        review_status=review_status,
        owner=owner,
        keyword=keyword,
        priority=priority,
        mt_domain=mt_domain,
        suite_track=suite_track,
        pair_group_id=pair_group_id,
    )
    stat, join_condition = await _apply_case_workbench_filters(
        db,
        conditions,
        case_tier=case_tier,
        risk_level=risk_level,
        exec_env_id=exec_env_id,
        exec_status=exec_status,
        lucky_pass_only=lucky_pass_only,
        custom_filters=custom_filters,
    )

    total = (
        await db.execute(
            select(func.count()).select_from(
                select(TestCase.id)
                .select_from(TestCase)
                .outerjoin(stat, join_condition)
                .where(*conditions)
                .subquery()
            )
        )
    ).scalar_one()
    sort_columns = {
        "updated_at": TestCase.updated_at,
        "code": TestCase.code,
        "priority": TestCase.priority,
        "exec_status": _exec_status_sort_expression(stat),
        "pass_rate": stat.pass_rate_20,
        "fail_streak": stat.fail_streak,
        "last_finished_at": stat.last_finished_at,
    }
    sort_column = sort_columns.get(sort_by, TestCase.updated_at)
    ordering = sort_column.asc() if sort_dir == "asc" else sort_column.desc()
    rows = (
        await db.execute(
            select(TestCase, stat)
            .select_from(TestCase)
            .outerjoin(stat, join_condition)
            .where(*conditions)
            .order_by(ordering.nullslast(), TestCase.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    cases = [row[0] for row in rows]
    exec_stats = {
        int(row[1].case_id): CaseExecStatOut.model_validate(row[1])
        for row in rows
        if row[1] is not None
    }
    return Page[CaseOut](
        items=await _enrich_cases(db, cases, exec_stats=exec_stats),
        total=int(total),
        page=page,
        page_size=page_size,
    )


@router.get(
    "/trash",
    response_model=Page[CaseOut],
    summary="已删除用例（回收站）",
    dependencies=[Depends(require_permission("case:delete"))],
)
async def list_deleted_cases(
    keyword: str | None = Query(
        default=None, description="搜索编号 / 名称 / 负责人（支持分号分隔多个关键词）"
    ),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[CaseOut]:
    """回收站：仅列出软删除用例，供误删恢复。

    与普通列表使用同一套租户隔离（PG RLS），不额外暴露跨项目数据。
    """
    conditions: list[Any] = [TestCase.deleted_at.is_not(None)]
    keyword_clause = keyword_condition(
        (TestCase.code, TestCase.name, TestCase.owner), keyword
    )
    if keyword_clause is not None:
        conditions.append(keyword_clause)

    total = int(
        await db.scalar(
            select(func.count()).select_from(TestCase).where(*conditions)
        )
        or 0
    )
    cases = (
        (
            await db.execute(
                select(TestCase)
                .where(*conditions)
                .order_by(TestCase.deleted_at.desc(), TestCase.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    return Page[CaseOut](
        items=await _enrich_cases(db, list(cases)),
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    response_model=CaseOut,
    summary="创建用例",
    dependencies=[Depends(require_permission("case:create"))],
)
async def create_case(
    payload: CaseCreate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaseOut:
    operator = user.username
    await _ensure_case_code_available(db, payload.code)
    data = payload.model_dump()
    # R1-A08 / A2-06：新建（含“复制为新用例”）时，API/兜底客户端透传已软删字段的历史值时
    # 后端容忍并保留，不因已归档 key 报 422（仅启用字段属于本次显式写入并参与类型/选项校验）；
    # Web UI 在字段目录加载完成后主动过滤已归档字段，因此正常 Web 复制不会提交这些历史值。
    create_field_defs = await field_service.list_field_definitions(
        db, include_deleted=True, project_id=current_project_id()
    )
    create_active_keys = {
        field.key for field in create_field_defs if field.deleted_at is None
    }
    create_incoming_keys = {
        key for key in (payload.custom_fields or {}) if key in create_active_keys
    }
    data["custom_fields"] = await _normalize_custom_fields(
        db,
        payload.custom_fields,
        case_type=str(payload.case_type),
        apply_defaults=True,
        field_defs=create_field_defs,
        incoming_keys=create_incoming_keys,
    )
    _enforce_case_workflow_rbac(user, data, explicit_fields=payload.model_fields_set)
    await _validate_references(db, data, user=user)
    _validate_strategy(data)
    if str(data.get("review_status") or "").upper() in {"PENDING", "REJECTED"}:
        data["dataset_version"] = None
        data["reviewed_by"] = None
    ensure_review_gate(data)
    case = TestCase(**data)
    current_pid = current_project_id()
    if current_pid is not None:
        case.project_id = int(current_pid)
    case.current_version = 1
    case.created_by = operator
    case.updated_by = operator
    case.case_tier = (
        "QA_BASELINE" if current_project_stage_var.get() == "QA" else "DEV_WORKING"
    )
    db.add(case)
    await db.flush()
    if str(case.review_status or "").upper() in {"PENDING", "REJECTED"}:
        await _persist_cleared_dataset_version(db, case)
    await _add_revision(db, case, RevisionChangeType.CREATE, operator, "创建用例")
    await refresh_template_refs(db)
    await db.commit()
    enriched = await _enrich_cases(db, [case])
    return enriched[0]


def _build_excel_rows(
    cases: list[TestCase],
    env_map: dict[int, str],
    template_map: dict[int, str],
    model_map: dict[int, str],
) -> list[dict[str, Any]]:
    """Excel 行：覆盖全量业务字段，引用统一写编码。"""
    rows: list[dict[str, Any]] = []
    for case in cases:
        item: dict[str, Any] = {
            key: getattr(case, key, None)
            for key, _ in EXCEL_COLUMNS
            if key in TestCase.__table__.columns
        }
        item["environment_code"] = env_map.get(case.environment_id or 0)
        item["simulator_template_code"] = template_map.get(case.simulator_template_id or 0)
        item["judge_template_code"] = template_map.get(case.judge_template_id or 0)
        item["tags"] = ",".join(case.tags or [])
        item["custom_fields"] = case.custom_fields or {}
        item["judge_model_codes"] = [
            model_map[int(model_id)]
            for model_id in (case.judge_model_ids or [])
            if int(model_id) in model_map
        ]
        rows.append(item)
    return rows


@router.get(
    "/export",
    summary="导出用例（Excel）",
    dependencies=[Depends(require_permission("case:export"))],
)
async def export_cases(
    format: Literal["xlsx"] = Query(default="xlsx", description="导出格式，仅支持 xlsx"),
    case_type: CaseType | None = None,
    status: str | None = None,
    tag: str | None = Query(
        default=None, description="用例标签模糊筛选（大小写不敏感，支持分号分隔多个关键词）"
    ),
    environment_id: int | None = None,
    grading_mode: GradingMode | None = None,
    review_status: str | None = None,
    owner: str | None = Query(
        default=None, description="用例负责人模糊筛选（大小写不敏感，支持分号分隔多个关键词）"
    ),
    keyword: str | None = Query(
        default=None, description="搜索编号 / 名称 / 描述 / 标签 / 责任人（支持分号分隔多个关键词）"
    ),
    case_tier: str | None = Query(default=None),
    risk_level: str | None = Query(default=None),
    priority: str | None = Query(default=None, description="P0/P1/P2/P3"),
    mt_domain: str | None = None,
    suite_track: str | None = None,
    pair_group_id: str | None = None,
    exec_env_id: int | None = Query(
        default=None, ge=0, description="执行环境口径；None 或 0 查全正式环境汇总"
    ),
    exec_status: Literal["PASS", "FAIL", "FLAKY", "NEVER", "ERROR"]
    | None = Query(default=None),
    lucky_pass_only: bool = Query(default=False, description="仅导出幸运通过"),
    custom_filters: str | None = Query(default=None, description="自定义字段筛选 JSON"),
    ids: str | None = Query(default=None, description="逗号分隔的用例 id"),
    db: AsyncSession = Depends(get_db),
) -> Response:
    conditions = _case_conditions(
        case_type=case_type,
        status=status,
        tag=tag,
        environment_id=environment_id,
        grading_mode=grading_mode,
        review_status=review_status,
        owner=owner,
        keyword=keyword,
        priority=priority,
        mt_domain=mt_domain,
        suite_track=suite_track,
        pair_group_id=pair_group_id,
    )
    stat, join_condition = await _apply_case_workbench_filters(
        db,
        conditions,
        case_tier=case_tier,
        risk_level=risk_level,
        exec_env_id=exec_env_id,
        exec_status=exec_status,
        lucky_pass_only=lucky_pass_only,
        custom_filters=custom_filters,
    )
    id_list: list[int] = []
    if ids is not None and ids.strip():
        parts = [item.strip() for item in ids.split(",") if item.strip()]
        invalid = [item for item in parts if not (item.isascii() and item.isdigit()) or int(item) <= 0]
        if invalid:
            raise ValidationError(f"ids 参数包含非法编号: {', '.join(invalid[:5])}")
        id_list = [int(item) for item in parts]
        conditions.append(TestCase.id.in_(id_list))
    # 流式导出：先做轻量计数与筛选元数据预取，再按 id 游标分批加载完整用例并逐批写入
    # write-only 临时文件，避免一次性加载全量 ORM / 行 / xlsx 字节导致内存峰值。
    base_conditions = list(conditions)
    total_cases = int(
        await db.scalar(
            select(func.count())
            .select_from(TestCase)
            .outerjoin(stat, join_condition)
            .where(*base_conditions)
        )
        or 0
    )
    # AUDIT-048：导出前先做行数上限校验，超限返回 422 并提示增加筛选条件。
    if total_cases > MAX_CASE_EXPORT_ROWS:
        raise ValidationError(
            f"导出用例数 {total_cases} 超过上限 {MAX_CASE_EXPORT_ROWS}，"
            "请增加筛选条件后分批导出"
        )

    meta_rows = (
        await db.execute(
            select(
                TestCase.id,
                TestCase.environment_id,
                TestCase.simulator_template_id,
                TestCase.judge_template_id,
                TestCase.judge_model_ids,
                TestCase.custom_fields,
            )
            .select_from(TestCase)
            .outerjoin(stat, join_condition)
            .where(*base_conditions)
            .order_by(TestCase.id.asc())
        )
    ).all()

    # 导出只要解析本次选中用例实际引用的编码，不再整表加载环境 / 模板 / 模型。
    env_ids = {row.environment_id for row in meta_rows if row.environment_id}
    template_ids: set[int] = set()
    model_ids: set[int] = set()
    used_custom_keys: set[str] = set()
    for row in meta_rows:
        if row.simulator_template_id:
            template_ids.add(int(row.simulator_template_id))
        if row.judge_template_id:
            template_ids.add(int(row.judge_template_id))
        model_ids.update(int(model_id) for model_id in (row.judge_model_ids or []))
        if isinstance(row.custom_fields, dict):
            used_custom_keys.update(str(key) for key in row.custom_fields)

    env_map: dict[int, str] = {}
    if env_ids:
        env_map = {
            int(row[0]): str(row[1])
            for row in (
                await db.execute(
                    select(Environment.id, Environment.code).where(
                        Environment.id.in_(env_ids)
                    )
                )
            ).all()
        }
    template_map: dict[int, str] = {}
    if template_ids:
        template_map = {
            int(row[0]): str(row[1])
            for row in (
                await db.execute(
                    select(PromptTemplate.id, PromptTemplate.code).where(
                        PromptTemplate.id.in_(template_ids)
                    )
                )
            ).all()
        }
    model_map: dict[int, str] = {}
    if model_ids:
        model_map = {
            int(row[0]): str(row[1])
            for row in (
                await db.execute(
                    select(ModelConfig.id, ModelConfig.code).where(
                        ModelConfig.id.in_(model_ids)
                    )
                )
            ).all()
        }

    field_definitions = []
    # R3-P3-07：同一 key 可能同时存在“已软删定义 + 重建的启用定义”。
    # 导出按 key 去重且 active 优先，避免生成两个 custom:<key> 列。
    seen_field_keys: set[str] = set()
    all_field_definitions = await field_service.list_field_definitions(
        db, include_deleted=True, project_id=current_project_id()
    )
    active_field_definitions = [
        field for field in all_field_definitions if field.deleted_at is None
    ]
    deleted_field_definitions = [
        field for field in all_field_definitions if field.deleted_at is not None
    ]
    for field in active_field_definitions:
        if field.key in seen_field_keys:
            continue
        seen_field_keys.add(field.key)
        field_definitions.append({"key": field.key, "label": field.label})
    for field in deleted_field_definitions:
        if field.key in seen_field_keys or field.key not in used_custom_keys:
            continue
        seen_field_keys.add(field.key)
        field_definitions.append(
            {"key": field.key, "label": f"{field.label}（已停用）"}
        )
    meta_rows = None

    fd, temp_path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    try:
        workbook, sheet, columns = await asyncio.to_thread(
            create_cases_export_workbook, field_definitions
        )
        after_id = 0
        batch_size = 200
        while True:
            batch_cases = (
                await db.execute(
                    select(TestCase)
                    .select_from(TestCase)
                    .outerjoin(stat, join_condition)
                    .where(*base_conditions, TestCase.id > after_id)
                    .order_by(TestCase.id.asc())
                    .limit(batch_size)
                )
            ).scalars().all()
            if not batch_cases:
                break
            after_id = int(batch_cases[-1].id)
            rows = _build_excel_rows(batch_cases, env_map, template_map, model_map)
            await asyncio.to_thread(
                append_cases_export_rows, sheet, columns, rows
            )
            batch_cases = None
            rows = None
        await asyncio.to_thread(workbook.save, temp_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise
    return FileResponse(
        temp_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="test_cases.xlsx",
        headers={"Access-Control-Expose-Headers": "Content-Disposition"},
        background=BackgroundTask(os.unlink, temp_path),
    )


async def _diagnose_missing_env_codes(
    db: AsyncSession,
    missing_codes: set[str],
    *,
    project_id: int | None,
    domain_id: int | None,
) -> dict[str, str]:
    """针对当前项目未命中的环境编码，给出大小写或同域对端阶段提示。"""
    if not missing_codes:
        return {}
    reasons: dict[str, str] = {}
    lowered = {code.casefold() for code in missing_codes}
    local_rows = (
        await db.execute(
            select(Environment.code).where(func.lower(Environment.code).in_(lowered))
        )
    ).scalars().all()
    by_lower = {str(actual).casefold(): str(actual) for actual in local_rows}
    for code in missing_codes:
        actual = by_lower.get(code.casefold())
        if actual and actual != code:
            reasons[code] = f"环境编码 {code} 大小写不匹配（当前项目可用编码为 {actual}）"

    unresolved = {code for code in missing_codes if code not in reasons}
    if unresolved and domain_id is not None:
        sib_stmt = (
            select(Environment.code, Project.name, Project.stage)
            .join(Project, Project.id == Environment.project_id)
            .where(
                Environment.code.in_(unresolved),
                Project.domain_id == domain_id,
            )
        )
        if project_id is not None:
            sib_stmt = sib_stmt.where(Environment.project_id != project_id)
        async with temporary_bypass_rls(db):
            sib_rows = (await db.execute(sib_stmt)).all()
        for sib_code, proj_name, proj_stage in sib_rows:
            code_str = str(sib_code)
            if code_str not in reasons:
                reasons[code_str] = (
                    f"环境 {code_str} 仅存在于同业务域「{proj_name}（{proj_stage}）」空间，"
                    "请在当前空间新建或通过「对端协议模板」克隆后再导入"
                )
    return reasons


@router.post(
    "/import",
    response_model=ImportResult,
    summary="批量导入用例（Excel）",
    dependencies=[Depends(require_permission("case:import"))],
)
async def import_cases(
    file: UploadFile = File(...),
    dry_run: bool = Query(default=False, description="只校验并预览，不写入数据库"),
    on_conflict: Literal["upsert", "skip", "error"] = Query(
        default="upsert", description="code 已存在时的处理策略"
    ),
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> ImportResult:
    operator = user.username
    raw = await file.read(_MAX_IMPORT_BYTES + 1)
    if len(raw) > _MAX_IMPORT_BYTES:
        raise ValidationError("导入文件大小不能超过 20MB")
    filename = (file.filename or "").lower()
    warnings: list[str] = []
    if not filename.endswith((".xlsx", ".xlsm")):
        raise ValidationError("仅支持 .xlsx / .xlsm 文件")
    field_defs_models = await field_service.list_field_definitions(
        db, project_id=current_project_id()
    )
    active_field_keys = {field.key for field in field_defs_models}
    field_defs = [
        {"key": field.key, "label": field.label} for field in field_defs_models
    ]
    # 导入前一次性加载字段目录（含已软删除，保留历史值语义），
    # 避免逐行调用 validate/default 时重复查询 2N 次。
    field_defs_for_validation = await field_service.list_field_definitions(
        db, include_deleted=True, project_id=current_project_id()
    )
    # R2-A12：已软删字段仍按原 field_type 做 Excel 值 coerce，避免 NUMBER /
    # BOOLEAN / MULTI_SELECT 原样导出再导入时退化为字符串并误报 updated。
    # 同 key 重建的启用字段优先于历史软删定义。
    field_by_key = {
        field.key: field
        for field in field_defs_for_validation
        if field.deleted_at is not None and field.key not in active_field_keys
    }
    field_by_key.update({field.key: field for field in field_defs_models})
    # R3-P3-01：导出把软删字段列命名为“label（已停用）”，导入必须能识别，
    # 否则“导出 → 归档 → 再导入”会静默丢历史值。已重建同 key 的启用字段
    # 优先，软删定义不再追加重复列。
    field_defs.extend(
        {
            "key": field.key,
            "label": f"{field.label}{CUSTOM_FIELD_DISABLED_SUFFIX}",
        }
        for field in field_defs_for_validation
        if field.deleted_at is not None and field.key not in active_field_keys
    )
    records = await asyncio.to_thread(parse_excel, raw, field_defs)
    # P2-05：Excel 单次导入行数封顶
    assert_import_row_count(records)

    # 只解析文件里实际出现的编码，避免导入时把环境 / 模板 / 模型整表拉进内存。
    env_codes = {
        str(record.get("environment_code")).strip()
        for record in records
        if record.get("environment_code")
    }
    template_codes = {
        str(record.get(key)).strip()
        for record in records
        for key in ("simulator_template_code", "judge_template_code")
        if record.get(key)
    }
    model_codes: set[str] = set()
    for record in records:
        model_codes.update(split_model_codes(record.get("judge_model_codes")))

    env_map: dict[str, int] = {}
    valid_env_ids: set[int] = set()
    if env_codes:
        for env_id, code in (
            await db.execute(
                select(Environment.id, Environment.code).where(
                    Environment.code.in_(env_codes)
                )
            )
        ).all():
            env_map[str(code)] = int(env_id)
            valid_env_ids.add(int(env_id))
    # 兼容直接按数字 ID 引用：收集文件里出现的显式 ID 并一次性预加载校验元数据
    explicit_env_ids = {
        int(rec["environment_id"])
        for rec in records
        if isinstance(rec.get("environment_id"), int) and rec["environment_id"] > 0
    }
    if explicit_env_ids - valid_env_ids:
        valid_env_ids.update(
            int(row_id)
            for row_id in (
                await db.execute(
                    select(Environment.id).where(Environment.id.in_(explicit_env_ids))
                )
            ).scalars().all()
        )

    missing_env_codes = env_codes - set(env_map)
    env_error_reasons = (
        await _diagnose_missing_env_codes(
            db,
            missing_env_codes,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
        )
        if missing_env_codes
        else {}
    )

    template_map: dict[str, int] = {}
    template_types: dict[int, str] = {}
    if template_codes:
        resolved_templates = await resolve_l2_map_by_codes(
            db,
            PromptTemplate,
            PromptTemplate.code,
            template_codes,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
        )
        for code, template in resolved_templates.items():
            tid = int(template.id)
            template_map[str(code)] = tid
            template_types[tid] = str(template.template_type)
    missing_tpl_codes = template_codes - set(template_map)
    template_error_reasons = (
        await diagnose_missing_l2_codes(
            db,
            PromptTemplate,
            PromptTemplate.code,
            missing_tpl_codes,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
            label="Prompt 模板",
            action_hint="Prompt 资产中心",
        )
        if missing_tpl_codes
        else {}
    )
    explicit_tpl_ids = {
        int(rec[field])
        for rec in records
        for field in ("simulator_template_id", "judge_template_id")
        if isinstance(rec.get(field), int) and rec[field] > 0
    }
    if explicit_tpl_ids - set(template_types):
        for tid, tpl_type in (
            await db.execute(
                select(PromptTemplate.id, PromptTemplate.template_type).where(
                    PromptTemplate.id.in_(explicit_tpl_ids)
                )
            )
        ).all():
            template_types[int(tid)] = str(tpl_type)

    model_map: dict[str, int] = {}
    model_roles: dict[int, str] = {}
    if model_codes:
        resolved_models = await resolve_l2_map_by_codes(
            db,
            ModelConfig,
            ModelConfig.code,
            model_codes,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
        )
        for code, model in resolved_models.items():
            mid = int(model.id)
            model_map[str(code)] = mid
            model_roles[mid] = str(model.role)
    missing_model_codes = model_codes - set(model_map)
    model_error_reasons = (
        await diagnose_missing_l2_codes(
            db,
            ModelConfig,
            ModelConfig.code,
            missing_model_codes,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
            label="裁判模型",
            action_hint="设置 → 模型配置",
            has_secret_fn=lambda item: bool(
                getattr(item, "api_key_encrypted", None)
                or getattr(item, "serve_password_encrypted", None)
            ),
        )
        if missing_model_codes
        else {}
    )
    explicit_model_ids = {
        int(mid)
        for rec in records
        for mid in (rec.get("judge_model_ids") or [])
        if isinstance(mid, int) and mid > 0
    }
    if explicit_model_ids - set(model_roles):
        for mid, role in (
            await db.execute(
                select(ModelConfig.id, ModelConfig.role).where(
                    ModelConfig.id.in_(explicit_model_ids)
                )
            )
        ).all():
            model_roles[int(mid)] = str(role)

    # 一次性批量预加载已存在的用例，消除逐行查询 TestCase 的 N+1 瓶颈
    file_codes = {
        str(rec.get("code") or "").strip()
        for rec in records
        if str(rec.get("code") or "").strip()
    }
    existing_by_code: dict[str, TestCase] = {}
    if file_codes:
        existing_by_code = {
            item.code: item
            for item in (
                await db.execute(select(TestCase).where(TestCase.code.in_(file_codes)))
            ).scalars().all()
        }

    created = 0
    updated = 0
    skipped = 0
    errors: list[ImportRowError] = []
    items: list[ImportItemResult] = []
    imported_ids: list[int] = []
    seen_codes: set[str] = set()

    for record in records:
        row_no = int(record.get("__row__") or 0)
        code: str | None = None
        savepoint = await db.begin_nested()
        try:
            cleaned, row_warnings = normalize_record(record)
            warnings.extend(row_warnings)
            custom_values = extract_custom_fields(cleaned)
            # R3-P3-01：只有启用字段算“本次显式写入”；软删字段的历史值
            # 允许随归档文件回填，但不参与类型 / 必填校验。
            incoming_custom_keys = {
                key for key in custom_values if key in active_field_keys
            }
            if custom_values:
                cleaned["custom_fields"] = {
                    key: field_service.coerce_excel_custom_value(field, value)
                    if (field := field_by_key.get(key)) is not None
                    else value
                    for key, value in custom_values.items()
                }
            code = str(cleaned.get("code") or "").strip() or None

            if code and code in seen_codes:
                raise ValidationError(f"文件内用例编号重复: {code}")
            if code:
                seen_codes.add(code)

            if not code:
                raise ValidationError("缺少用例编号 code")
            cleaned = resolve_references(
                cleaned,
                env_map=env_map,
                template_map=template_map,
                model_map=model_map,
                env_error_reasons=env_error_reasons,
                template_error_reasons=template_error_reasons,
                model_error_reasons=model_error_reasons,
            )
            existing = existing_by_code.get(code)
            if existing is None and code not in file_codes:
                existing = (
                    await db.execute(select(TestCase).where(TestCase.code == code))
                ).scalar_one_or_none()
            if existing is not None and existing.deleted_at is not None:
                raise ConflictError(
                    f"用例编号 {code} 已被回收站用例（ID {existing.id}）占用："
                    "该编号位于回收站，请先恢复该用例或更换编号"
                )

            if existing is None:
                # P1-05：导入创建时显式空单元格的 None 视为未提供，以便套用字段默认值 / 必填语义。
                create_custom = {
                    key: value
                    for key, value in custom_values.items()
                    if value is not None
                }
                if custom_values:
                    cleaned["custom_fields"] = {
                        key: value
                        for key, value in (cleaned.get("custom_fields") or {}).items()
                        if value is not None
                    }
                # R2-A13：status/priority 默认值只在创建分支注入；更新分支保留
                # 局部列 Excel 未提供列的原值，避免把 DISABLED/P0 重置。
                cleaned.setdefault("status", "ACTIVE")
                cleaned.setdefault("priority", "P1")
                cleaned["custom_fields"] = await _normalize_custom_fields(
                    db,
                    cleaned.get("custom_fields"),
                    case_type=str(cleaned.get("case_type") or "SINGLE"),
                    apply_defaults=True,
                    field_defs=field_defs_for_validation,
                    incoming_keys=(
                        {key for key in create_custom if key in active_field_keys}
                        if create_custom
                        else None
                    ),
                )
                data = CaseCreate(**cleaned).model_dump()
                _enforce_case_workflow_rbac(user, data, explicit_fields=set(cleaned))
                await _validate_references(
                    db,
                    data,
                    valid_env_ids=valid_env_ids,
                    template_types=template_types,
                    model_roles=model_roles,
                    user=user,
                )
                _validate_strategy(data)
                if str(data.get("review_status") or "").upper() in {"PENDING", "REJECTED"}:
                    data["dataset_version"] = None
                    data["reviewed_by"] = None
                ensure_review_gate(data)
                case = TestCase(**data)
                current_pid = current_project_id()
                if current_pid is not None:
                    case.project_id = int(current_pid)
                case.current_version = 1
                case.created_by = operator
                case.updated_by = operator
                # AUDIT-046：与 create_case 同口径按当前项目阶段推导 case_tier，
                # QA 团队导入的基准用例不再被固定标为 DEV_WORKING。
                case.case_tier = (
                    "QA_BASELINE" if current_project_stage_var.get() == "QA" else "DEV_WORKING"
                )
                if str(case.review_status).upper() == "APPROVED":
                    case.reviewed_by = operator
                db.add(case)
                await db.flush()
                if str(case.review_status or "").upper() in {"PENDING", "REJECTED"}:
                    await _persist_cleared_dataset_version(db, case)
                await _add_revision(
                    db, case, RevisionChangeType.IMPORT, operator, "批量导入创建"
                )
                await db.flush()
                existing_by_code[code] = case
                imported_ids.append(int(case.id))
                created += 1
                items.append(ImportItemResult(row=row_no, code=code, action="created"))
            elif on_conflict == "skip":
                skipped += 1
                items.append(
                    ImportItemResult(
                        row=row_no, code=code, action="skipped", message="已存在，按策略跳过"
                    )
                )
            elif on_conflict == "error":
                raise ConflictError(f"用例编号 {code} 已存在")
            else:
                # R1-D05：用例类型创建后不可变更，显式拒绝该行（dry-run 与正式导入一致）。
                imported_case_type = cleaned.get("case_type")
                if (
                    imported_case_type is not None
                    and str(imported_case_type).upper()
                    != str(existing.case_type).upper()
                ):
                    raise ValidationError(
                        "用例类型创建后不可变更，请复制为新用例"
                    )
                updates = (
                    CaseUpdate(**{key: value for key, value in cleaned.items() if key != "code"})
                    .model_dump(exclude_unset=True)
                )
                updates.pop("change_summary", None)
                if "custom_fields" in updates:
                    incoming_custom = updates.get("custom_fields") or {}
                    incoming_update_keys = set(incoming_custom_keys)
                    existing_custom = dict(existing.custom_fields or {})
                    coerced_custom = cleaned.get("custom_fields") or {}
                    merged_custom = {
                        **existing_custom,
                        **incoming_custom,
                    }
                    for key in custom_values:
                        if key in active_field_keys:
                            continue
                        incoming_val = coerced_custom.get(key)
                        # 与 update_case / batch_fields 同口径：Excel 单元格清空（None）允许删除已软删历史值；
                        # 保持原值照常放行；改写为其他非空值则纳入 incoming 拒绝篡改。
                        if incoming_val is None:
                            merged_custom.pop(key, None)
                            continue
                        if not field_service.strict_value_equal(
                            existing_custom.get(key), incoming_val
                        ):
                            incoming_update_keys.add(key)
                    updates["custom_fields"] = (
                        await field_service.validate_custom_fields(
                            db,
                            merged_custom,
                            case_type=str(existing.case_type),
                            project_id=current_project_id(),
                            field_defs=field_defs_for_validation,
                            incoming_keys=incoming_update_keys,
                        )
                    )
                # R1-A12 / SR-17：逐字段真实差异比较（严格类型），原样重导
                # （含 JSON 结构化字段与 custom_fields）不产生 update / 版本递增 / 修订记录。
                changes = {
                    key: value
                    for key, value in updates.items()
                    if not field_service.strict_value_equal(
                        _comparable_field_value(getattr(existing, key, None)),
                        _comparable_field_value(value),
                    )
                }
                updates = changes
                if not updates:
                    skipped += 1
                    items.append(
                        ImportItemResult(
                            row=row_no, code=code, action="skipped", message="没有可更新的字段"
                        )
                    )
                    await savepoint.rollback()
                    continue
                _enforce_case_workflow_rbac(user, updates, existing=existing)
                await _validate_references(
                    db,
                    updates,
                    valid_env_ids=valid_env_ids,
                    template_types=template_types,
                    model_roles=model_roles,
                    user=user,
                )
                merged = {field: getattr(existing, field) for field in SNAPSHOT_FIELDS}
                merged.update(updates)
                _validate_merged_case(existing, merged, updates)
                _validate_strategy(merged)
                content_changed = any(
                    getattr(existing, field) != updates[field]
                    for field in (_AUTO_RETURN_FIELDS & set(updates))
                )
                revision_summary = "批量导入更新"
                dataset_version_cleared = False
                if (
                    str(existing.review_status).upper() == "APPROVED"
                    and content_changed
                    and str(updates.get("review_status") or "APPROVED").upper() == "APPROVED"
                ):
                    updates["review_status"] = "PENDING"
                    updates["reviewed_by"] = None
                    merged["review_status"] = "PENDING"
                    # D2-05：导入更新触发的内容变更同样清空冻结数据集版本
                    updates["dataset_version"] = None
                    merged["dataset_version"] = None
                    dataset_version_cleared = True
                # R1-05 / P2-01：最终状态为 PENDING / REJECTED，或已审批用例被改为
                # 非 APPROVED（含 NOT_REQUIRED）时一律清空冻结版本；原本即 NOT_REQUIRED
                # 的普通编辑保持默认 dataset_version="v1" 语义。
                existing_review_status = str(existing.review_status or "").upper()
                final_review_status = str(merged.get("review_status") or "").upper()
                if final_review_status in {"PENDING", "REJECTED"} or (
                    existing_review_status == "APPROVED"
                    and final_review_status != "APPROVED"
                ):
                    if (
                        not dataset_version_cleared
                        and existing.dataset_version is not None
                    ):
                        revision_summary += "；评审状态非 APPROVED，冻结数据集版本已清空"
                    updates["dataset_version"] = None
                    merged["dataset_version"] = None
                ensure_review_gate(merged)
                for key, value in updates.items():
                    setattr(existing, key, value)
                if (
                    "review_status" in updates
                    and str(existing.review_status).upper() == "APPROVED"
                    and existing.reviewed_by is None
                ):
                    existing.reviewed_by = operator
                elif (
                    "review_status" in updates
                    and str(existing.review_status).upper() != "APPROVED"
                ):
                    existing.reviewed_by = None
                existing.updated_by = operator
                existing.current_version += 1
                await db.flush()
                if str(existing.review_status or "").upper() in {"PENDING", "REJECTED"}:
                    await _persist_cleared_dataset_version(db, existing)
                await _add_revision(
                    db, existing, RevisionChangeType.IMPORT, operator, revision_summary
                )
                await db.flush()
                imported_ids.append(int(existing.id))
                updated += 1
                items.append(ImportItemResult(row=row_no, code=code, action="updated"))
            await savepoint.commit()
        except Exception as exc:
            await savepoint.rollback()
            message = (
                str(exc)
                if isinstance(exc, (ValidationError, ConflictError, ForbiddenError))
                else f"{type(exc).__name__}: {exc}"
            )
            errors.append(ImportRowError(row=row_no, message=message))
            items.append(
                ImportItemResult(row=row_no, code=code, action="failed", message=message)
            )

    if dry_run:
        # 预览模式：所有保存点已提交到外层事务，这里整体回滚，保证零副作用。
        await db.rollback()
    else:
        await refresh_template_refs(db)
        await db.commit()

    return ImportResult(
        total=len(records),
        created=created,
        updated=updated,
        skipped=skipped,
        failed=len(errors),
        dry_run=dry_run,
        on_conflict=on_conflict,
        errors=errors,
        items=items,
        warnings=warnings,
        case_ids=[] if dry_run else imported_ids,
    )


@router.post(
    "/ai-draft",
    response_model=CaseAIDraftResponse,
    summary="AI 生成用例草稿（不落库，需人工确认）",
    dependencies=[Depends(require_permission("case:create"))],
)
async def ai_draft_case(
    payload: CaseAIDraftRequest,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> CaseAIDraftResponse:
    if payload.mode == "EDIT" and not payload.base_case_id:
        raise ValidationError("EDIT 模式必须提供 base_case_id")
    response = await generate_case_drafts(db, payload)
    # 生成审计：记录实际使用的模型与结果规模，便于事后复盘「哪次用了哪个模型」。
    logger.info(
        "AI 用例草稿生成：operator=%s mode=%s count=%s base_case_id=%s "
        "model=%s(id=%s) drafts=%s elapsed_ms=%s",
        operator,
        payload.mode,
        payload.count,
        payload.base_case_id,
        response.model_code,
        response.model_id,
        len(response.drafts),
        response.elapsed_ms,
    )
    return response


@router.get("/{case_id}", response_model=CaseOut, summary="用例详情")
async def get_case(case_id: int, db: AsyncSession = Depends(get_db)) -> CaseOut:
    case = await _get_case(db, case_id)
    enriched = await _enrich_cases(db, [case])
    return enriched[0]


# ---------------------------------------------------------------------- #
# 事实取证、评审与冻结
# ---------------------------------------------------------------------- #
@router.get(
    "/{case_id}/facts",
    response_model=list[FactAtomView],
    summary="用例事实与取证状态",
)
async def list_case_facts(
    case_id: int, db: AsyncSession = Depends(get_db)
) -> list[FactAtomView]:
    case = await _get_case(db, case_id, include_deleted=True)
    items: list[FactAtomView] = []
    for section, fact in iter_envelope_facts(case.answer_envelope):
        try:
            items.append(FactAtomView(section=section, **fact))
        except Exception:
            continue
    return items


@router.post(
    "/{case_id}/facts/{fact_id}/verify",
    response_model=CaseOut,
    summary="登记单条事实的取证结论",
    dependencies=[Depends(require_permission("case:update"))],
)
async def verify_case_fact(
    case_id: int,
    fact_id: str,
    payload: FactVerifyRequest,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> CaseOut:
    case = await _get_case(db, case_id)
    if not case.answer_envelope:
        raise ValidationError("该用例尚未配置答案包络，无法登记事实取证")
    envelope = deepcopy(case.answer_envelope)
    found = find_fact(envelope, fact_id)
    if found is None:
        raise NotFoundError(f"事实 {fact_id} 不存在")
    _section, fact = found
    fact["verification_status"] = payload.verification_status
    if str(payload.verification_status).upper() == "PENDING":
        # 退回待取证时清空旧结论，避免"待取证但仍显示已取证人与证据"。
        fact["verified_by"] = None
        fact["verified_at"] = None
        fact["evidence_ref"] = None
    else:
        fact["verified_by"] = operator
        fact["verified_at"] = now().isoformat(timespec="seconds")
        if payload.evidence_ref is not None:
            fact["evidence_ref"] = payload.evidence_ref
    if payload.note is not None:
        fact["verification_note"] = payload.note

    case.answer_envelope = envelope
    summary = f"事实取证：{fact_id} → {payload.verification_status}"
    # 已评审通过的用例被撤销验证 / 标记冲突时，自动退回待评审，防止绕过闸门。
    if (
        str(case.review_status).upper() == "APPROVED"
        and payload.verification_status not in VERIFIED_STATUSES
    ):
        case.review_status = "PENDING"
        case.reviewed_by = None
        # A2-03：退回非 APPROVED 状态不得继续携带冻结数据集版本，保证
        # “仅 APPROVED 可冻结”的不变量在所有自动退回路径上一致。
        case.dataset_version = None
        summary += "；评审结论自动退回待评审，冻结数据集版本已清空"
    return await _commit_case_change(
        db,
        case,
        operator,
        summary,
    )


@router.post(
    "/{case_id}/review",
    response_model=CaseOut,
    summary="评审用例",
    dependencies=[Depends(require_permission("case:review"))],
)
async def review_case(
    case_id: int,
    payload: CaseReviewRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaseOut:
    operator = user.username
    case = await _get_case(db, case_id)
    review_status = str(payload.review_status).upper()
    if (
        review_status == "APPROVED"
        and case.created_by
        and case.created_by == operator
        and not is_platform_admin(user)
    ):
        raise ForbiddenError("非系统管理员不能自审自己创建的用例")
    note = (payload.note or "").strip()
    if review_status == "REJECTED" and not note:
        raise ValidationError("驳回必须填写原因，便于用例负责人整改与追溯")
    gate_data = {
        "review_status": review_status,
        "grading_mode": case.grading_mode,
        "answer_envelope": case.answer_envelope,
    }
    # 只有「评审通过」需要过事实闸门；驳回 / 退回待评审不做取证校验。
    ensure_review_gate(gate_data)
    case.review_status = review_status
    case.reviewed_by = operator if review_status == "APPROVED" else None
    summary = f"评审状态 → {review_status}"
    # A2-03：从 APPROVED 改为 PENDING / REJECTED 时清空冻结数据集版本，
    # 杜绝“非 APPROVED 却携带冻结 dataset_version”的非法状态。
    if review_status != "APPROVED" and case.dataset_version is not None:
        case.dataset_version = None
        summary += "；冻结数据集版本已清空"
    if note:
        summary += f"：{note}"
    return await _commit_case_change(db, case, operator, summary)


@router.post(
    "/{case_id}/freeze",
    response_model=CaseOut,
    summary="冻结用例进数据集",
    dependencies=[Depends(require_permission("case:freeze"))],
)
async def freeze_case(
    case_id: int,
    payload: CaseFreezeRequest,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> CaseOut:
    case = await _get_case(db, case_id)
    if str(case.review_status).upper() != "APPROVED":
        raise ValidationError("冻结前必须先完成评审通过（APPROVED）")
    ensure_review_gate(
        {
            "review_status": "APPROVED",
            "grading_mode": case.grading_mode,
            "answer_envelope": case.answer_envelope,
        }
    )
    case.dataset_version = (
        (payload.dataset_version or "").strip() or case.dataset_version or "v1"
    )
    case.status = "ACTIVE"
    summary = f"冻结进数据集 {case.dataset_version}"
    if payload.note:
        summary += f"：{payload.note}"
    return await _commit_case_change(db, case, operator, summary)


@router.patch(
    "/{case_id}/tier",
    response_model=CaseOut,
    summary="标记 QA 基准集 / 黄金集",
    dependencies=[Depends(require_permission("case:tier_golden"))],
)
async def set_case_tier(
    case_id: int,
    payload: CaseTierUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
    project: ProjectInfo = Depends(get_current_project),
) -> CaseOut:
    if project.stage != "QA":
        raise ValidationError("仅 QA 项目可以标记基准集 / 黄金集")
    case = await _get_case(db, case_id)
    previous = case.case_tier or "QA_BASELINE"
    if previous == payload.tier:
        enriched = await _enrich_cases(db, [case])
        return enriched[0]
    case.case_tier = payload.tier
    case.updated_by = user.username
    db.add(
        SysAuditLog(
            project_id=project.id,
            actor_id=user.id,
            actor_username=user.username,
            action="case_promotion:tier_changed",
            resource="test_case",
            resource_id=str(case.id),
            success=True,
            detail=sanitize_audit_detail({
                "case_id": case.id,
                "case_code": case.code,
                "from": previous,
                "to": payload.tier,
            }),
        )
    )
    await db.commit()
    enriched = await _enrich_cases(db, [case])
    return enriched[0]


@router.put(
    "/{case_id}",
    response_model=CaseOut,
    summary="编辑用例（自动生成版本快照）",
    dependencies=[Depends(require_permission("case:update"))],
)
async def update_case(
    case_id: int,
    payload: CaseUpdate,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaseOut:
    operator = user.username
    case = await _get_case(db, case_id, for_update=True)
    updates = payload.model_dump(exclude_unset=True)
    summary = updates.pop("change_summary", None)
    if not updates:
        enriched = await _enrich_cases(db, [case])
        return enriched[0]
    _enforce_case_workflow_rbac(user, updates, existing=case)
    if "custom_fields" in updates:
        incoming = updates.get("custom_fields")
        existing_custom = dict(case.custom_fields or {})
        if incoming is None:
            # 显式 custom_fields: null 表示清空全部自定义字段。
            incoming_keys: set[str] = set()
            merged_custom: dict[str, Any] = {}
        else:
            incoming_map = dict(incoming)
            # R1-A08：仅实际写入/变更的 key 视为本次 incoming；未改动的已软删字段
            # 历史值原样保留（整份回传编辑不再 422），变更已删字段值仍拒绝。
            incoming_keys = {
                key
                for key, value in incoming_map.items()
                if value is None
                or not field_service.strict_value_equal(
                    existing_custom.get(key), value
                )
            }
            # PATCH 语义：以现有值为底做合并；显式传 None 表示清除该 key。
            merged_custom = dict(existing_custom)
            for key, value in incoming_map.items():
                if value is None:
                    merged_custom.pop(key, None)
                else:
                    merged_custom[key] = value
        updates["custom_fields"] = await _normalize_custom_fields(
            db,
            merged_custom,
            # P2-04：同一请求修改 case_type 时按新类型校验字段适用性。
            case_type=str(updates.get("case_type", case.case_type)),
            incoming_keys=incoming_keys,
        )
    await _validate_references(db, updates, user=user)
    merged = {field: getattr(case, field) for field in SNAPSHOT_FIELDS}
    merged.update(updates)
    _validate_merged_case(case, merged, updates)
    _validate_strategy(merged)

    # 先采旧快照，确保自动退回 review_status 的变化被版本 Diff 准确记录。
    old_snapshot = build_snapshot(case)
    previous_review_status = str(case.review_status or "").upper()

    # 仅在契约/内容字段值真正发生变化时才自动退回待评审，避免仅改名称/标签/优先级也撤销审批。
    content_changed = any(
        getattr(case, field) != updates[field]
        for field in (_AUTO_RETURN_FIELDS & set(updates))
    )
    dataset_version_cleared = False
    if (
        previous_review_status == "APPROVED"
        and content_changed
        and str(updates.get("review_status") or "APPROVED").upper() == "APPROVED"
    ):
        updates["review_status"] = "PENDING"
        merged["review_status"] = "PENDING"
        # D2-05：内容已变更，与合流失效路径同口径——同时清空冻结数据集版本（系统动作，
        # 无需 case:freeze 权限），否则冻结数据集统计会出现 PENDING 用例。
        updates["dataset_version"] = None
        merged["dataset_version"] = None
        dataset_version_cleared = True
        summary = (summary + "；" if summary else "") + "内容变更，评审结论自动退回待评审"
    # R1-05 / P2-01：最终状态为 PENDING / REJECTED，或已审批用例被改为非 APPROVED
    # （含 NOT_REQUIRED）时一律不得携带冻结版本；原本即 NOT_REQUIRED 的普通编辑
    # 保持默认 dataset_version="v1"，不因普通字段编辑误清空。
    final_review_status = str(merged.get("review_status") or "").upper()
    if final_review_status in {"PENDING", "REJECTED"} or (
        previous_review_status == "APPROVED" and final_review_status != "APPROVED"
    ):
        if (
            not dataset_version_cleared
            and (
                case.dataset_version is not None
                or updates.get("dataset_version") is not None
            )
        ):
            summary = (
                (summary + "；" if summary else "")
                + "评审状态非 APPROVED，冻结数据集版本已清空"
            )
        updates["dataset_version"] = None
        merged["dataset_version"] = None
    ensure_review_gate(merged)

    for key, value in updates.items():
        setattr(case, key, value)
    next_review_status = str(case.review_status or "").upper()
    if next_review_status != previous_review_status:
        case.reviewed_by = operator if next_review_status == "APPROVED" else None
    case.updated_by = operator
    case.current_version += 1
    new_snapshot = build_snapshot(case)
    changes = diff_snapshots(old_snapshot, new_snapshot)
    await db.flush()
    if str(case.review_status or "").upper() in {"PENDING", "REJECTED"}:
        await _persist_cleared_dataset_version(db, case)
    await _add_revision(
        db,
        case,
        RevisionChangeType.UPDATE,
        operator,
        summary or summarize_changes(changes),
    )
    await refresh_template_refs(db)
    await db.commit()
    enriched = await _enrich_cases(db, [case])
    return enriched[0]


@router.post(
    "/batch-restore",
    response_model=CaseBatchRestoreResult,
    summary="批量恢复已删除用例",
    dependencies=[Depends(require_permission("case:delete"))],
)
async def batch_restore_cases(
    payload: CaseBatchRestoreRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaseBatchRestoreResult:
    """从回收站批量恢复软删除用例。

    支持两种口径：显式 ID 列表，或 ``select_all=True`` 恢复当前筛选
    （``keyword``）下的全部软删除用例。与单条恢复保持一致：清除
    ``deleted_at``、还原删除前状态、逐条写入 ``case:restore`` 审计；
    不存在、未删除或跨项目的 ID 进入 ``missing``，不会被静默恢复。
    """
    operator = user.username
    project_id = current_project_id()
    requested_ids = list(dict.fromkeys(int(case_id) for case_id in (payload.ids or [])))
    restored: list[tuple[int, str]] = []
    values = {
        "deleted_at": None,
        "status": func.coalesce(TestCase.deleted_from_status, "ACTIVE"),
        "deleted_from_status": None,
        "updated_by": operator,
    }

    if payload.select_all and project_id is None:
        raise ValidationError("恢复全部筛选结果必须在项目上下文中执行")

    base_conditions: list[Any] = [TestCase.deleted_at.is_not(None)]
    # 显式补项目条件：UPDATE 不走 ORM SELECT 的租户钩子（PG RLS 之外的双保险）。
    if project_id is not None:
        base_conditions.append(TestCase.project_id == project_id)

    if payload.select_all:
        keyword_clause = keyword_condition(
            (TestCase.code, TestCase.name, TestCase.owner), payload.keyword
        )
        if keyword_clause is not None:
            base_conditions.append(keyword_clause)
        target_rows = (
            await db.execute(
                select(TestCase.id, TestCase.code).where(*base_conditions)
            )
        ).all()
    else:
        target_rows = (
            await db.execute(
                select(TestCase.id, TestCase.code).where(
                    *base_conditions, TestCase.id.in_(requested_ids)
                )
            )
        ).all()
    target_ids = [int(row[0]) for row in target_rows]
    matched_count = len(target_ids)

    # R-03：全选恢复的确认数量必须与服务端当前匹配数量一致，防止
    # “确认 5 条、实际 1482 条”的 TOCTOU；超过阈值还需显式 confirm_all。
    if (
        payload.select_all
        and payload.expected_count is not None
        and matched_count != payload.expected_count
    ):
        raise ConflictError(
            f"筛选结果已变化（确认 {payload.expected_count} 条，"
            f"实际匹配 {matched_count} 条），请刷新后重试"
        )
    if payload.select_all and matched_count > 500 and not payload.confirm_all:
        raise ValidationError(
            f"本次将恢复 {matched_count} 条用例，影响面过大；"
            "请传 confirm_all=true 显式确认"
        )

    for start in range(0, len(target_ids), 500):
        chunk = target_ids[start : start + 500]
        conditions: list[Any] = [
            TestCase.id.in_(chunk),
            TestCase.deleted_at.is_not(None),
        ]
        if project_id is not None:
            conditions.append(TestCase.project_id == project_id)
        rows = (
            await db.execute(
                update(TestCase)
                .where(*conditions)
                .values(**values)
                .returning(TestCase.id, TestCase.code)
            )
        ).all()
        restored.extend((int(row[0]), str(row[1])) for row in rows)

    restored_ids = {case_id for case_id, _ in restored}
    missing = (
        []
        if payload.select_all
        else [case_id for case_id in requested_ids if case_id not in restored_ids]
    )

    if project_id is not None:
        db.add(
            SysAuditLog(
                project_id=int(project_id),
                actor_id=user.id,
                actor_username=operator,
                action="case:batch_restore",
                resource="test_case",
                resource_id=fit_audit_value(
                    "resource_id", f"batch:{len(restored)}:{matched_count}"
                ),
                success=True,
                detail=sanitize_audit_detail({
                    "mode": "select_all" if payload.select_all else "ids",
                    "keyword": payload.keyword if payload.select_all else None,
                    "restored": len(restored),
                    "matched_count": matched_count,
                    "missing_count": len(missing),
                    "confirm_all": payload.confirm_all,
                    "ids": None if payload.select_all else requested_ids[:200],
                    "truncated": (
                        False if payload.select_all else len(requested_ids) > 200
                    ),
                }),
            )
        )
    if project_id is not None and restored:
        db.add_all(
            [
                SysAuditLog(
                    project_id=int(project_id),
                    actor_id=user.id,
                    actor_username=operator,
                    action="case:restore",
                    resource="test_case",
                    resource_id=fit_audit_value("resource_id", str(case_id)),
                    success=True,
                    detail=sanitize_audit_detail(
                        {"case_id": case_id, "case_code": case_code, "batch": True}
                    ),
                )
                for case_id, case_code in restored
            ]
        )
    await refresh_template_refs(db)
    await db.commit()

    message = f"已恢复 {len(restored)} 条用例"
    if missing:
        message += f"，{len(missing)} 条不存在或未删除"
    return CaseBatchRestoreResult(
        restored=len(restored),
        missing=missing,
        message=message,
    )


@router.post(
    "/batch-delete",
    response_model=CaseBatchDeleteResult,
    summary="批量删除用例（软删除）",
    dependencies=[Depends(require_permission("case:delete"))],
)
async def batch_delete_cases(
    payload: CaseBatchDeleteRequest,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaseBatchDeleteResult:
    operator = user.username
    project_id = current_project_id()
    values = {
        "deleted_from_status": TestCase.status,
        "deleted_at": now(),
        "status": "DISABLED",
        "updated_by": operator,
    }
    deleted_ids: set[int] = set()
    matched_count = 0
    # R2-P2-05：影响面保护阈值；命中达到项目全量或 500 条时必须显式确认。
    CONFIRM_DELETE_THRESHOLD = 500
    WARN_DELETE_THRESHOLD = 50

    if payload.ids:
        # 按 ID 删除：分块 UPDATE，避免一次性传入过多主键触碰数据库参数上限。
        case_ids = list(dict.fromkeys(int(case_id) for case_id in payload.ids))
        count_conditions: list[Any] = [
            TestCase.id.in_(case_ids),
            TestCase.deleted_at.is_(None),
        ]
        if project_id is not None:
            count_conditions.append(TestCase.project_id == project_id)
        existing_ids = set(
            (
                await db.execute(select(TestCase.id).where(*count_conditions))
            ).scalars().all()
        )
        matched_count = len(existing_ids)
        missing = [case_id for case_id in case_ids if case_id not in existing_ids]
        project_total = 0
        if project_id is not None:
            project_total = int(
                await db.scalar(
                    select(func.count())
                    .select_from(TestCase)
                    .where(
                        TestCase.project_id == project_id,
                        TestCase.deleted_at.is_(None),
                    )
                )
                or 0
            )
        # R3-P3-03：ids 模式同样受影响面守卫约束，避免“先全选筛选结果再按
        # ids 删除”绕过 filters 模式的阈值。
        full_project = project_total > 0 and matched_count >= project_total
        if (
            not payload.confirm_full_project
            and not payload.dry_run
            and (
                (full_project and matched_count >= WARN_DELETE_THRESHOLD)
                or matched_count >= CONFIRM_DELETE_THRESHOLD
            )
        ):
            raise ValidationError(
                f"本次将软删除 {matched_count}/{project_total} 条用例，"
                "影响面过大；请传 confirm_full_project=true 确认，"
                "或传 dry_run=true 先预览"
            )
        if payload.dry_run:
            message = f"预演：将删除 {matched_count} 条用例（未执行）"
            if missing:
                message += f"，{len(missing)} 条不存在或已删除"
            return CaseBatchDeleteResult(
                deleted=0,
                missing=missing,
                matched_count=matched_count,
                dry_run=True,
                message=message,
            )
        for start in range(0, len(case_ids), 500):
            chunk = case_ids[start : start + 500]
            conditions: list[Any] = [
                TestCase.id.in_(chunk),
                TestCase.deleted_at.is_(None),
            ]
            # UPDATE 不走 ORM SELECT 的租户钩子，这里显式补项目条件（PG RLS 之外的双保险）。
            if project_id is not None:
                conditions.append(TestCase.project_id == project_id)
            rows = (
                await db.execute(
                    update(TestCase)
                    .where(*conditions)
                    .values(**values)
                    .returning(TestCase.id)
                )
            ).scalars().all()
            deleted_ids.update(int(row) for row in rows)
        deleted = len(deleted_ids)
        missing = [case_id for case_id in case_ids if case_id not in deleted_ids]
        message = f"已删除 {deleted} 条用例"
        if missing:
            message += f"，{len(missing)} 条不存在或已删除"
    else:
        # 按筛选条件删除：复用 ARCH-010 工作台筛选，与列表 / 导出严格同口径。
        conditions = _case_conditions(
            case_type=payload.case_type,
            status=payload.status,
            tag=payload.tag,
            environment_id=payload.environment_id,
            grading_mode=payload.grading_mode,
            review_status=payload.review_status,
            owner=payload.owner,
            keyword=payload.keyword,
            priority=payload.priority,
        )
        stat, join_condition = await _apply_case_workbench_filters(
            db,
            conditions,
            case_tier=payload.case_tier,
            risk_level=payload.risk_level,
            exec_env_id=payload.exec_env_id,
            exec_status=payload.exec_status,
            lucky_pass_only=payload.lucky_pass_only,
            custom_filters=payload.custom_filters,
        )
        # 以最终生成的条件数判定：空操作值（exec_env_id=0、
        # custom_filters="{}"、纯空白 keyword/owner/tag）不能退化为全量删除。
        if len(conditions) <= 1:
            raise ValidationError("请提供至少一个有效筛选条件，避免误删全部用例")
        if project_id is not None:
            conditions.append(TestCase.project_id == project_id)
        # R2-P2-05：删除前先按同一条件 COUNT，评估影响面；100% 全项目或
        # 超过 500 条必须显式确认，dry_run 则只预览不落库。
        matched_count = int(
            await db.scalar(
                select(func.count())
                .select_from(TestCase)
                .outerjoin(stat, join_condition)
                .where(*conditions)
            )
            or 0
        )
        project_total = 0
        if project_id is not None:
            project_total = int(
                await db.scalar(
                    select(func.count())
                    .select_from(TestCase)
                    .where(
                        TestCase.project_id == project_id,
                        TestCase.deleted_at.is_(None),
                    )
                )
                or 0
            )
        full_project = project_total > 0 and matched_count >= project_total
        if (
            (full_project or matched_count >= CONFIRM_DELETE_THRESHOLD)
            and not payload.confirm_full_project
            and not payload.dry_run
        ):
            raise ValidationError(
                f"本次将软删除 {matched_count}/{project_total} 条用例，"
                "影响面过大；请传 confirm_full_project=true 确认，"
                "或传 dry_run=true 先预览"
            )
        if payload.dry_run:
            return CaseBatchDeleteResult(
                deleted=0,
                missing=[],
                matched_count=matched_count,
                dry_run=True,
                message=(
                    f"预演：将删除 {matched_count}/{project_total} 条"
                    "符合条件的用例（未执行）"
                ),
            )
        # 单条 UPDATE + 子查询，避免“先查 ID 再分批更新”的 TOCTOU
        # 与全量 ID 物化；删除条件与筛选条件在同一语句内求值。
        rows = (
            await db.execute(
                update(TestCase)
                .where(
                    TestCase.id.in_(
                        select(TestCase.id)
                        .select_from(TestCase)
                        .outerjoin(stat, join_condition)
                        .where(*conditions)
                    )
                )
                .values(**values)
                .returning(TestCase.id)
            )
        ).scalars().all()
        deleted_ids.update(int(row) for row in rows)
        deleted = len(deleted_ids)
        missing = []
        message = f"已删除 {deleted} 条符合条件的用例"
        if deleted >= WARN_DELETE_THRESHOLD:
            message += f"（命中 {matched_count}/{project_total}）"

    await refresh_template_refs(db)
    if project_id is not None:
        filter_detail: dict[str, Any] = {
            "mode": "ids" if payload.ids else "filters",
            "case_count": deleted,
            "matched_count": matched_count,
            "confirm_full_project": payload.confirm_full_project,
            "dry_run": payload.dry_run,
            "case_ids": sorted(deleted_ids)[:200],
            "truncated": len(deleted_ids) > 200,
        }
        if not payload.ids:
            filter_detail["filters"] = payload.model_dump(
                exclude={"ids"}, exclude_none=True
            )
        db.add(
            SysAuditLog(
                project_id=int(project_id),
                actor_id=user.id,
                actor_username=user.username,
                action="case:batch_delete",
                resource="test_case",
                resource_id=fit_audit_value(
                    "resource_id", f"batch:{deleted}:{len(deleted_ids)}"
                ),
                success=True,
                detail=sanitize_audit_detail(filter_detail),
            )
        )
    await db.commit()
    if deleted_ids:
        from agent_eval.services.case_flow import service as case_flow_service

        await case_flow_service.invalidate_pending_flows_for_deleted_cases(
            list(deleted_ids), operator=user
        )
    return CaseBatchDeleteResult(
        deleted=deleted,
        missing=missing,
        matched_count=matched_count,
        dry_run=payload.dry_run,
        message=message,
    )


@router.delete(
    "/{case_id}",
    response_model=MessageResponse,
    summary="删除用例（软删除）",
    dependencies=[Depends(require_permission("case:delete"))],
)
async def delete_case(
    case_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> MessageResponse:
    operator = user.username
    case = await _get_case(db, case_id)
    deleted_id = int(case.id)
    case.deleted_from_status = case.status
    case.deleted_at = now()
    case.status = "DISABLED"
    case.updated_by = operator
    project_id = current_project_id()
    if project_id is not None:
        db.add(
            SysAuditLog(
                project_id=int(project_id),
                actor_id=user.id,
                actor_username=user.username,
                action="case:delete",
                resource="test_case",
                resource_id=fit_audit_value("resource_id", str(deleted_id)),
                success=True,
                detail=sanitize_audit_detail({"case_id": deleted_id, "case_code": case.code}),
            )
        )
    await refresh_template_refs(db)
    await db.commit()
    from agent_eval.services.case_flow import service as case_flow_service

    await case_flow_service.invalidate_pending_flows_for_deleted_cases(
        [deleted_id], operator=user
    )
    return MessageResponse(message=f"用例 {case.code} 已删除")


@router.post(
    "/{case_id}/restore",
    response_model=CaseOut,
    summary="恢复已删除用例",
    dependencies=[Depends(require_permission("case:delete"))],
)
async def restore_case(
    case_id: int,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> CaseOut:
    """从回收站恢复软删除用例。

    恢复即清除 ``deleted_at`` 并还原删除前状态（历史数据无原状态时按
    ``ACTIVE`` 兜底）；用例编号在删除期间始终被唯一索引占用，因此同项目
    内不会与新建用例冲突。历史执行记录、版本快照与血缘关系均保持不变。
    """
    case = await _get_case(db, case_id, include_deleted=True)
    if case.deleted_at is None:
        raise ConflictError("用例未删除，无需恢复")

    operator = user.username
    case.deleted_at = None
    case.status = case.deleted_from_status or "ACTIVE"
    case.deleted_from_status = None
    case.updated_by = operator
    project_id = current_project_id()
    if project_id is not None:
        db.add(
            SysAuditLog(
                project_id=int(project_id),
                actor_id=user.id,
                actor_username=operator,
                action="case:restore",
                resource="test_case",
                resource_id=fit_audit_value("resource_id", str(case.id)),
                success=True,
                detail=sanitize_audit_detail({"case_id": int(case.id), "case_code": case.code}),
            )
        )
    await refresh_template_refs(db)
    await db.commit()
    enriched = await _enrich_cases(db, [case])
    return enriched[0]


# ---------------------------------------------------------------------- #
# 变更审计
# ---------------------------------------------------------------------- #
@router.get(
    "/{case_id}/revisions", response_model=list[RevisionOut], summary="用例修改记录"
)
async def list_revisions(
    case_id: int,
    include_snapshot: bool = False,
    limit: int | None = Query(
        default=None, ge=1, le=200, description="仅返回最近 N 条修改记录"
    ),
    db: AsyncSession = Depends(get_db),
) -> list[RevisionOut]:
    await _ensure_case_exists(db, case_id)
    # 默认不取 snapshot（完整用例配置快照，随编辑次数线性增大的 JSON 列），
    # 只查 RevisionOut 的标量列；显式请求快照时才整行加载。
    if not include_snapshot:
        stmt = (
            select(
                TestCaseRevision.id,
                TestCaseRevision.case_id,
                TestCaseRevision.version,
                TestCaseRevision.change_type,
                TestCaseRevision.operator,
                TestCaseRevision.summary,
                TestCaseRevision.created_at,
            )
            .where(TestCaseRevision.case_id == case_id)
            .order_by(TestCaseRevision.version.desc())
        )
        if limit is not None:
            stmt = stmt.limit(int(limit))
        rows = (await db.execute(stmt)).all()
        return [RevisionOut(**row._mapping) for row in rows]
    stmt = (
        select(TestCaseRevision)
        .where(TestCaseRevision.case_id == case_id)
        .order_by(TestCaseRevision.version.desc())
    )
    if limit is not None:
        stmt = stmt.limit(int(limit))
    rows = (await db.execute(stmt)).scalars().all()
    items: list[RevisionOut] = []
    for row in rows:
        item = RevisionOut.model_validate(row)
        item.snapshot = row.snapshot
        items.append(item)
    return items


@router.get(
    "/{case_id}/revisions/diff", response_model=RevisionDiff, summary="版本字段级 Diff"
)
async def diff_revisions(
    case_id: int,
    from_version: int = Query(ge=1),
    to_version: int = Query(ge=1),
    db: AsyncSession = Depends(get_db),
) -> RevisionDiff:
    await _ensure_case_exists(db, case_id)
    rows = (
        await db.execute(
            select(TestCaseRevision).where(
                TestCaseRevision.case_id == case_id,
                TestCaseRevision.version.in_([from_version, to_version]),
            )
        )
    ).scalars().all()
    mapping = {row.version: row for row in rows}
    left = mapping.get(from_version)
    right = mapping.get(to_version)
    if left is None or right is None:
        raise NotFoundError("指定版本快照不存在")
    changes = diff_snapshots(left.snapshot, right.snapshot)
    return RevisionDiff(
        case_id=case_id,
        from_version=from_version,
        to_version=to_version,
        changes=[DiffChange(**item) for item in changes],
        total=len(changes),
    )


@router.post(
    "/{case_id}/rollback",
    response_model=CaseOut,
    summary="回滚至指定版本",
    dependencies=[Depends(require_permission("case:rollback"))],
)
async def rollback_case(
    case_id: int,
    payload: RollbackRequest,
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
    user: CurrentUser = Depends(get_current_user),
) -> CaseOut:
    case = await _get_case(db, case_id, for_update=True)
    target = (
        await db.execute(
            select(TestCaseRevision).where(
                TestCaseRevision.case_id == case_id,
                TestCaseRevision.version == payload.version,
            )
        )
    ).scalar_one_or_none()
    if target is None:
        raise NotFoundError(f"版本 v{payload.version} 不存在")
    snapshot = target.snapshot or {}
    await _validate_references(db, snapshot, user=user)
    _validate_strategy(snapshot)
    # 治理字段（review_status / dataset_version）不随回滚覆盖，防止绕过评审与冻结权限；
    # 若回滚改变了已审批用例的内容字段，自动退回待评审并清空评审人。
    governance_fields = {"review_status", "dataset_version"}
    content_changed = False
    updates: dict[str, Any] = {}
    for field in SNAPSHOT_FIELDS:
        if field in governance_fields or field not in snapshot:
            continue
        value = snapshot[field]
        if field == "request_variables":
            # 历史版本可能把数字存成 JSON number，回滚时统一转回字符串。
            value = normalize_request_variables(value)
        if field in _AUTO_RETURN_FIELDS and getattr(case, field) != value:
            content_changed = True
        setattr(case, field, value)
        updates[field] = value
    summary = payload.summary or f"回滚至 v{payload.version}"
    if content_changed and str(case.review_status or "").upper() == "APPROVED":
        case.review_status = "PENDING"
        case.reviewed_by = None
        # R1-A13：内容变化自动退回 PENDING 时同步清空冻结数据集版本，避免
        # 出现“待评审但仍在冻结数据集”的非法状态。
        case.dataset_version = None
        updates["review_status"] = "PENDING"
        updates["dataset_version"] = None
        summary = (
            (summary + "；" if summary else "")
            + "内容变更，评审结论自动退回待评审"
        )
    # D2-04：回滚写回的 custom_fields 必须按当前项目字段目录归一——目标项目未定义的键
    # 直接丢弃（否则后续任何带 custom_fields 的编辑都会 422「未识别的自定义字段」）。
    # R1-A08：回滚是历史快照写回，不是对已软删字段的新写入，历史值保留不报 422。
    if "custom_fields" in updates or case.custom_fields:
        case.custom_fields = await field_service.validate_custom_fields(
            db,
            dict(case.custom_fields or {}),
            case_type=str(case.case_type),
            enforce_required=False,
            project_id=int(case.project_id) if case.project_id else None,
            incoming_keys=set(),
            drop_unknown=True,
        )
        updates["custom_fields"] = case.custom_fields
    # AUDIT-023：回滚写回的快照必须通过与 update_case 相同的合并校验——当前
    # review_status=NOT_REQUIRED 而回滚目标 risk_level=HIGH 时按规则提升为 PENDING，
    # 不得借回滚制造 HIGH + NOT_REQUIRED 的非法不变量。
    merged = {field: getattr(case, field) for field in SNAPSHOT_FIELDS}
    _validate_merged_case(case, merged, updates)
    # 风险等级升高为 HIGH 时，无论判分模式都不得停留 NOT_REQUIRED（与审计口径一致）。
    if (
        str(merged.get("risk_level") or "").upper() == "HIGH"
        and str(merged.get("review_status") or "").upper() == "NOT_REQUIRED"
    ):
        updates["review_status"] = "PENDING"
        merged["review_status"] = "PENDING"
    # P2-02：最终评审状态为 PENDING / REJECTED 时统一清空冻结数据集版本
    # （包括 NOT_REQUIRED(v1) 回滚到 HIGH/待评审历史的升级路径）。
    if str(merged.get("review_status") or "").upper() in {"PENDING", "REJECTED"}:
        if case.dataset_version is not None and "dataset_version" not in updates:
            summary = (
                (summary + "；" if summary else "")
                + "评审状态非 APPROVED，冻结数据集版本已清空"
            )
        case.dataset_version = None
        updates["dataset_version"] = None
        merged["dataset_version"] = None
    for key in ("review_status", "turns", "dataset_version"):
        if key in updates and getattr(case, key, None) != updates[key]:
            setattr(case, key, updates[key])
    if str(case.review_status or "").upper() != "APPROVED":
        case.reviewed_by = None
    ensure_review_gate(merged)
    case.updated_by = operator
    case.current_version += 1
    await db.flush()
    await _add_revision(
        db,
        case,
        RevisionChangeType.ROLLBACK,
        operator,
        summary,
    )
    await refresh_template_refs(db)
    await db.commit()
    enriched = await _enrich_cases(db, [case])
    return enriched[0]


# ---------------------------------------------------------------------- #
# 历史执行与趋势
# ---------------------------------------------------------------------- #
@router.get(
    "/{case_id}/executions",
    response_model=Page[CaseExecutionItem],
    summary="用例历史执行记录",
)
async def case_executions(
    case_id: int,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> Page[CaseExecutionItem]:
    await _ensure_case_exists(db, case_id)
    conditions = [ExecutionRecord.case_id == case_id]
    if status:
        conditions.append(ExecutionRecord.status == status)
    total = (
        await db.execute(select(func.count()).select_from(ExecutionRecord).where(*conditions))
    ).scalar_one()
    # 列表序列化只用标量列 + self_check（取自检状态）；按列裁剪避免整行
    # 加载 case_snapshot / judge_result 等大 JSON 列。
    rows = (
        await db.execute(
            select(
                *EXECUTION_ITEM_COLUMNS,
                BatchTask.name.label("task_name"),
                ExecutionRecord.self_check,
                TestCase.owner.label("owner"),
            )
            .outerjoin(BatchTask, BatchTask.id == ExecutionRecord.task_id)
            .outerjoin(TestCase, TestCase.id == ExecutionRecord.case_id)
            .where(*conditions)
            .order_by(ExecutionRecord.started_at.desc(), ExecutionRecord.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items: list[CaseExecutionItem] = []
    for row in rows:
        self_check = row.self_check if isinstance(row.self_check, dict) else None
        items.append(
            CaseExecutionItem(
                id=row.id,
                task_id=row.task_id,
                task_name=row.task_name,
                case_id=case_id,
                owner=row.owner,
                source=row.source,
                status=row.status,
                attempt_no=row.attempt_no,
                error_kind=row.error_kind,
                pass_flag=row.pass_flag,
                total_score=row.total_score,
                case_version=row.case_version,
                turns_used=row.turns_used,
                latency_ms=row.latency_ms,
                ttft_ms=row.ttft_ms,
                started_at=row.started_at,
                finished_at=row.finished_at,
                self_check_status=(
                    str(self_check.get("status"))
                    if self_check and self_check.get("status")
                    else None
                ),
                manual_issue_type=row.manual_issue_type,
                manual_root_cause=row.manual_root_cause,
                marked_at=row.marked_at,
            )
        )
    return Page[CaseExecutionItem](
        items=items, total=int(total), page=page, page_size=page_size
    )


@router.get("/{case_id}/trend", response_model=CaseTrend, summary="用例近 20 次执行趋势")
async def case_trend(case_id: int, db: AsyncSession = Depends(get_db)) -> CaseTrend:
    await _ensure_case_exists(db, case_id)
    # 趋势点只用 7 个标量列，按列裁剪避免整行加载大 JSON 列。
    rows = (
        await db.execute(
            select(
                ExecutionRecord.id,
                ExecutionRecord.started_at,
                ExecutionRecord.total_score,
                ExecutionRecord.latency_ms,
                ExecutionRecord.status,
                ExecutionRecord.pass_flag,
                ExecutionRecord.turns_used,
            )
            .where(
                ExecutionRecord.case_id == case_id,
                # 草稿试跑只是调试实验，不纳入用例质量趋势
                ExecutionRecord.source != ExecutionSource.SANDBOX,
            )
            .order_by(ExecutionRecord.id.desc())
            .limit(20)
        )
    ).all()
    ordered = list(reversed(rows))
    points = [
        TrendPoint(
            execution_id=record.id,
            started_at=record.started_at,
            total_score=record.total_score,
            latency_ms=record.latency_ms,
            status=record.status,
            pass_flag=record.pass_flag,
            turns_used=record.turns_used,
        )
        for record in ordered
    ]
    # AUDIT-022 / D2-02：分母 = 有判定且非人工 / 系统终止的执行；历史数据中经由旧版
    # 孤儿收口写出的 ABORTED + pass_flag=False 行同样排除，与工作台 / pass-rate 接口口径一致。
    scored = [
        record
        for record in ordered
        if record.pass_flag is not None
        and str(record.status) != ExecutionStatus.ABORTED.value
    ]
    pass_rate = (
        round(sum(1 for record in scored if record.pass_flag) / len(scored) * 100, 2)
        if scored
        else 0.0
    )
    scores = [float(record.total_score) for record in ordered if record.total_score is not None]
    latencies = [float(record.latency_ms) for record in ordered if record.latency_ms is not None]
    flaky = len(scored) >= 3 and 0 < pass_rate < 100
    return CaseTrend(
        case_id=case_id,
        points=points,
        pass_rate=pass_rate,
        avg_score=round(sum(scores) / len(scores), 2) if scores else 0.0,
        avg_latency_ms=round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        flaky=flaky,
    )


@router.get("/compare/runs", response_model=RunCompare, summary="两次历史执行横向对比")
async def compare_runs(
    run_a: int = Query(description="基线执行 id"),
    run_b: int = Query(description="对比执行 id"),
    db: AsyncSession = Depends(get_db),
) -> RunCompare:
    records = (
        await db.execute(
            select(ExecutionRecord).where(ExecutionRecord.id.in_([run_a, run_b]))
        )
    ).scalars().all()
    mapping = {record.id: record for record in records}
    left = mapping.get(run_a)
    right = mapping.get(run_b)
    if left is None or right is None:
        raise NotFoundError("执行记录不存在")
    if left.case_id != right.case_id:
        raise ValidationError("只能对比同一条用例的执行记录")

    def _side(record: ExecutionRecord) -> RunCompareSide:
        last_turn = record.turns[-1] if record.turns else None
        sql = next(
            (turn.generated_sql for turn in reversed(record.turns) if turn.generated_sql), None
        )
        return RunCompareSide(
            execution_id=record.id,
            case_version=record.case_version,
            status=record.status,
            total_score=record.total_score,
            pass_flag=record.pass_flag,
            started_at=record.started_at,
            final_answer=last_turn.final_answer if last_turn else None,
            generated_sql=sql,
            raw_db_data=last_turn.raw_db_data if last_turn else None,
            judge_reason=(record.judge_result or {}).get("reason"),
            turns=[
                {
                    "turn_index": turn.turn_index,
                    "query": turn.query,
                    "final_answer": turn.final_answer,
                    "generated_sql": turn.generated_sql,
                    "raw_db_data": turn.raw_db_data,
                    "rule_check": turn.rule_check,
                    "judge_score": turn.judge_score,
                    "judge_pass": turn.judge_pass,
                    "dimension_scores": turn.dimension_scores,
                    "error_tags": turn.error_tags,
                    "judge_reason": turn.judge_reason,
                }
                for turn in record.turns
            ],
        )

    left_side = _side(left)
    right_side = _side(right)
    diffs: list[DiffChange] = []

    def _cmp(path: str, label: str, old: Any, new: Any) -> None:
        if old != new:
            if old is None:
                change_type = "added"
            elif new is None:
                change_type = "removed"
            else:
                change_type = "modified"
            diffs.append(
                DiffChange(
                    path=path,
                    label=label,
                    old=old,
                    new=new,
                    change_type=change_type,
                )
            )

    _cmp("case_version", "用例版本", left_side.case_version, right_side.case_version)
    _cmp("status", "执行状态", left_side.status, right_side.status)
    _cmp("total_score", "总分", left_side.total_score, right_side.total_score)
    _cmp("final_answer", "最终回复", left_side.final_answer, right_side.final_answer)
    _cmp("generated_sql", "生成 SQL", left_side.generated_sql, right_side.generated_sql)
    _cmp("raw_db_data", "底层取数", left_side.raw_db_data, right_side.raw_db_data)
    _cmp("judge_reason", "裁判理由", left_side.judge_reason, right_side.judge_reason)

    return RunCompare(
        case_id=left.case_id, left=left_side, right=right_side, diffs=diffs
    )


#: 草稿覆盖永不允许改写的标识 / 审计字段（R2 FINAL-15）
SNAPSHOT_OVERRIDE_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {"id", "code", "created_at", "updated_at", "created_by", "updated_by", "current_version"}
)


def sanitize_snapshot_override(
    override: dict[str, Any] | None,
) -> tuple[dict[str, Any], int | None]:
    """清洗 ``case_snapshot_override``，返回 ``(允许合并的字段, 覆盖中的环境 ID)``。

    * ``environment_id`` 不直接并入快照，而是交还给调用方与 ``payload.environment_id``
      / 用例绑定环境走**同一条** ``assert_environment_access`` 校验，杜绝借草稿覆盖
      使用他人 PERSONAL 环境的 IDOR；
    * 标识 / 审计字段（id、code、created_* 等）一律丢弃。
    """
    if not override:
        return {}, None
    cleaned: dict[str, Any] = {}
    override_env_id: int | None = None
    for key, value in override.items():
        if key in SNAPSHOT_OVERRIDE_FORBIDDEN_FIELDS:
            continue
        if key == "environment_id":
            if value in (None, ""):
                continue
            try:
                override_env_id = int(value)
            except (TypeError, ValueError) as exc:
                raise ValidationError("case_snapshot_override.environment_id 必须是有效的环境 ID") from exc
            continue
        cleaned[key] = value
    return cleaned, override_env_id


@router.post(
    "/{case_id}/debug",
    response_model=ExecutionDetail,
    summary="单条用例调试执行",
    dependencies=[Depends(require_permission("case:debug"))],
)
async def debug_case(
    case_id: int,
    payload: CaseDebugRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: CurrentUser = Depends(get_current_user),
) -> ExecutionDetail:
    case = await _get_case(db, case_id)
    revision = (
        await db.execute(
            select(TestCaseRevision).where(
                TestCaseRevision.case_id == case.id,
                TestCaseRevision.version == case.current_version,
            )
        )
    ).scalar_one_or_none()
    snapshot = dict(revision.snapshot) if revision is not None else build_snapshot(case)
    if snapshot.get("request_variables") is not None:
        snapshot["request_variables"] = normalize_request_variables(
            snapshot.get("request_variables")
        )
    override_env_id: int | None = None
    if payload.case_snapshot_override:
        # R2 FINAL-15：草稿覆盖不得绕过环境归属校验，也不得改写标识 / 审计字段。
        override, override_env_id = sanitize_snapshot_override(payload.case_snapshot_override)
        payload.case_snapshot_override = override
        snapshot = {**snapshot, **override}
        if snapshot.get("request_variables") is not None:
            snapshot["request_variables"] = normalize_request_variables(
                snapshot.get("request_variables")
            )
        # 草稿覆盖后必须重算 verified_facts，防止已删除/替换的 Must 事实从旧快照复活。
        snapshot["verified_facts"] = (
            build_verified_ledger(snapshot.get("answer_envelope"))
            if str(snapshot.get("grading_mode") or "LEGACY") == "ANSWER_CONTRACT"
            else []
        )
    executor = CaseExecutor()
    # 先结束当前事务，避免旧快照看不到执行器新写入的记录
    await db.commit()
    # 环境来源优先级：payload > 用例绑定 > 草稿覆盖；三者统一经过下方归属校验。
    effective_env_id = payload.environment_id or case.environment_id or override_env_id
    env_max_concurrency = 0
    if effective_env_id:
        env = await db.get(Environment, effective_env_id)
        if env is None or not env.is_active:
            raise ValidationError("指定环境不存在或已停用")
        assert_environment_access(env, user)
        env_max_concurrency = int(env.max_concurrency or 0)

    # 调试执行与批量任务共用项目 / 环境并发槽位：满额时短暂等待后 429，
    # 避免大量操作人员同时调试击穿被测 Agent；槽位持有至执行终态（含取消收口）。
    async with debug_concurrency_slots(
        project_id=current_project_id(),
        environment_id=effective_env_id,
        environment_limit=env_max_concurrency,
        holder=build_debug_holder("debug", case.id),
        ttl_seconds=float(settings.case_hard_timeout_seconds) + 60.0,
        wait_seconds=float(settings.debug_slot_wait_seconds),
    ) as acquired:
        if not acquired:
            raise AppError(
                "当前项目 / 环境并发已满（含批量任务与其他调试），请稍后再试",
                code="DEBUG_CONCURRENCY_LIMIT",
                status_code=429,
            )
        return await _run_debug_execution(
            request,
            db,
            executor,
            case=case,
            snapshot=snapshot,
            draft=payload.draft,
            effective_env_id=effective_env_id,
            enable_self_check=payload.enable_self_check,
        )


async def _run_debug_execution(
    request: Request,
    db: AsyncSession,
    executor: CaseExecutor,
    *,
    case: TestCase,
    snapshot: dict[str, Any],
    draft: bool,
    effective_env_id: int | None,
    enable_self_check: bool,
) -> ExecutionDetail:
    """在已持有调试并发槽位的前提下执行单条调试（硬超时 / 断连取消）。"""
    # P2-06：调试执行加硬超时，并监听客户端断开；超时 / 断连后取消执行并落 ERROR(HARD_TIMEOUT)
    started_execution_id: int | None = None

    async def _on_started(execution_id: int) -> None:
        nonlocal started_execution_id
        started_execution_id = execution_id

    # R2-P1-01：调试硬超时与队列模式对齐——取消前置位 timeout_event，
    # 执行器据此跳过 ABORTED 收口，记录保持 RUNNING，由下方统一落 ERROR(HARD_TIMEOUT)。
    timeout_event = asyncio.Event()
    execution_task = asyncio.create_task(
        executor.execute(
            case_id=case.id,
            case_version=case.current_version,
            snapshot=snapshot,
            # 草稿试跑标记为 SANDBOX：保留执行轨迹，但排除在趋势 / 通过率统计之外
            source=ExecutionSource.SANDBOX if draft else ExecutionSource.DEBUG,
            environment_id=effective_env_id,
            enable_self_check=enable_self_check,
            on_started=_on_started,
            timeout_event=timeout_event,
        )
    )
    disconnect_task = asyncio.create_task(_wait_client_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            {execution_task, disconnect_task},
            timeout=max(1, int(settings.case_hard_timeout_seconds)),
            return_when=asyncio.FIRST_COMPLETED,
        )
        cancelled_reason: str | None = None
        if execution_task not in done:
            cancelled_reason = (
                "客户端已断开" if disconnect_task in done else "调试执行超过硬超时"
            )
            # 先置位再 cancel：执行器在 CancelledError 分支看到 timeout_event
            # 已 set 时不会写 ABORTED，避免记录永久停留在 ABORTED。
            timeout_event.set()
            execution_task.cancel()
            await asyncio.gather(execution_task, return_exceptions=True)
        else:
            disconnect_task.cancel()
            await asyncio.gather(disconnect_task, return_exceptions=True)
        if cancelled_reason is not None:
            if started_execution_id is not None:
                await _mark_debug_execution_timeout(started_execution_id, cancelled_reason)
                record = await db.get(ExecutionRecord, started_execution_id)
                if record is not None:
                    return await build_execution_detail(
                        db, record, case_code=case.code, case_name=case.name
                    )
            raise ValidationError(f"{cancelled_reason}（{settings.case_hard_timeout_seconds}s）")
    finally:
        disconnect_task.cancel()
        await asyncio.gather(disconnect_task, return_exceptions=True)
    execution_id = await execution_task
    record = await db.get(ExecutionRecord, execution_id)
    if record is None:
        raise NotFoundError("调试执行记录生成失败")
    return await build_execution_detail(
        db, record, case_code=case.code, case_name=case.name
    )


async def _wait_client_disconnect(request: Request) -> None:
    """客户端断开时返回；否则一直等待直到被取消。"""
    while True:
        if await request.is_disconnected():
            return
        await asyncio.sleep(1.0)


async def _mark_debug_execution_timeout(execution_id: int, reason: str) -> None:
    """调试执行被取消后收口为 ERROR(HARD_TIMEOUT)，并刷新执行态读模型。"""
    async with open_bypass_session() as db:
        record = await db.get(ExecutionRecord, execution_id)
        scope: tuple[int, int, int | None] | None = None
        if (
            record is not None
            and record.project_id is not None
            and record.case_id is not None
        ):
            scope = (
                int(record.project_id),
                int(record.case_id),
                int(record.environment_id)
                if record.environment_id is not None
                else None,
            )
        await db.execute(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.id == execution_id,
                # R3-P2-01：debug_case 在取消前必置 timeout_event，执行器据此跳过
                # ABORTED 收口，正常调试取消只会看到 RUNNING/PENDING/QUEUED。
                # 真正的主动终止（ABORTED）必须原样保留，不能被硬超时覆盖，
                # 因此这里不再兼容旧执行器先写 ABORTED 的历史行为。
                ExecutionRecord.status.in_(["RUNNING", "PENDING", "QUEUED"]),
            )
            .values(
                status=ExecutionStatus.ERROR,
                error_kind="HARD_TIMEOUT",
                pass_flag=False,
                error_message=f"{reason}，已自动收口",
                finished_at=now(),
            )
        )
        await db.commit()
        if scope is not None:
            from agent_eval.services.case_workbench.exec_stats import (
                refresh_case_execution_stat_scopes,
            )

            try:
                await refresh_case_execution_stat_scopes(
                    db,
                    project_id=scope[0],
                    case_id=scope[1],
                    environment_ids=[scope[2]] if scope[2] else (),
                    commit=True,
                )
            except Exception:
                logger.warning(
                    "刷新执行态读模型失败 execution_id=%s", execution_id, exc_info=True
                )


# ---------------------------------------------------------------------- #
# 单用例历史执行导出（趋势报表）
# ---------------------------------------------------------------------- #
async def _load_case_history_records(
    db: AsyncSession,
    case: TestCase,
    *,
    include_sandbox: bool,
    after_id: int = 0,
    limit: int | None = None,
) -> list[ExecutionRecord]:
    """按 id 游标分页拉取单用例历史执行（仅 PG 窄表 + 轻量轮次，不含冷盘重字段）。"""
    conditions = [ExecutionRecord.case_id == case.id]
    if not include_sandbox:
        conditions.append(ExecutionRecord.source != ExecutionSource.SANDBOX)
    if after_id:
        conditions.append(ExecutionRecord.id > after_id)
    query = (
        select(ExecutionRecord)
        .where(*conditions)
        .order_by(ExecutionRecord.id.asc())
    )
    if limit:
        query = query.limit(limit)
    return list((await db.execute(query)).scalars().all())


class _CaseHistoryContext(NamedTuple):
    """一批历史执行共用的只读 lookup（任务名 / 尝试次数 / 环境名 / 模板名）。"""

    task_names: dict[int, str]
    attempts_by_task: dict[int, int]
    env_names: dict[int, str]
    template_names: dict[str, str]


async def _build_case_history_context(
    db: AsyncSession,
    case: TestCase,
    records: list[ExecutionRecord],
    *,
    include_sandbox: bool,
) -> _CaseHistoryContext:
    """为一批历史执行预先加载行渲染所需的轻量 lookup（与冷盘 Trace 无关）。"""
    task_ids = {record.task_id for record in records if record.task_id}
    task_names: dict[int, str] = {}
    if task_ids:
        task_names = {
            int(task_id): str(name)
            for task_id, name in (
                await db.execute(
                    select(BatchTask.id, BatchTask.name).where(
                        BatchTask.id.in_(task_ids)
                    )
                )
            ).all()
        }
    # 同一批次内该用例的总尝试次数（按 DB 全量 GROUP BY，避免 500 行分页截断偏差）。
    attempts_by_task: dict[int, int] = {}
    if task_ids:
        attempt_conds = [
            ExecutionRecord.case_id == case.id,
            ExecutionRecord.task_id.in_(task_ids),
        ]
        if not include_sandbox:
            attempt_conds.append(ExecutionRecord.source != ExecutionSource.SANDBOX)
        attempts_by_task = {
            int(tid): int(cnt)
            for tid, cnt in (
                await db.execute(
                    select(ExecutionRecord.task_id, func.count(ExecutionRecord.id))
                    .where(*attempt_conds)
                    .group_by(ExecutionRecord.task_id)
                )
            ).all()
            if tid is not None
        }

    env_ids = {record.environment_id for record in records if record.environment_id}
    env_names: dict[int, str] = {}
    if env_ids:
        env_names = {
            int(env_id): str(name)
            for env_id, name in (
                await db.execute(
                    select(Environment.id, Environment.name).where(
                        Environment.id.in_(env_ids)
                    )
                )
            ).all()
        }

    template_codes = {
        str(record.self_check["template_code"])
        for record in records
        if isinstance(record.self_check, dict)
        and record.self_check.get("template_code")
    }
    template_names: dict[str, str] = {}
    if template_codes:
        resolved_templates = await resolve_l2_map_by_codes(
            db,
            PromptTemplate,
            PromptTemplate.code,
            template_codes,
            project_id=current_project_id(),
            domain_id=current_domain_id(),
            active_only=False,
        )
        template_names = {
            str(code): str(template.name)
            for code, template in resolved_templates.items()
        }
    return _CaseHistoryContext(task_names, attempts_by_task, env_names, template_names)


def _build_case_history_rows(
    case: TestCase, records: list[ExecutionRecord], context: _CaseHistoryContext
) -> list[dict[str, Any]]:
    """把已完成冷盘 hydrate 的历史执行整理成导出行（纯内存渲染）。

    行结构与批次导出对齐，经 ``enrich_result_rows`` 补充派生字段，Excel 与 JSONL 共用。
    用例维度字段优先取各次执行绑定的快照（能看到改版前后的差异）。
    ``records`` 应为一个 hydrate 子批：调用方逐子批调用并在产出后释放。
    """
    task_names = context.task_names
    attempts_by_task = context.attempts_by_task
    env_names = context.env_names
    template_names = context.template_names
    rows: list[dict[str, Any]] = []
    for record in records:
        snapshot = record.case_snapshot or {}
        tags = _snapshot_value(snapshot, "tags", case.tags)
        final_answer = next(
            (
                turn.final_answer
                for turn in reversed(record.turns)
                if turn.final_answer not in (None, "")
            ),
            None,
        )
        self_check = record.self_check if isinstance(record.self_check, dict) else None
        sc = self_check or {}
        self_check_conclusion = (
            sc.get("conclusion") or sc.get("skip_reason") or sc.get("error")
        )
        template_code = sc.get("template_code")
        template_version = sc.get("template_version")
        template_name = (
            sc.get("template_name")
            or template_names.get(str(template_code))
            or ("用例自定义覆写" if template_code == "PROMPT_OVERRIDE" else template_code)
        )
        self_check_template = None
        if template_name:
            self_check_template = (
                f"{template_name}@v{template_version}"
                if template_version
                else str(template_name)
            )
        self_check_notes = (
            "；".join(str(note) for note in (sc.get("notes") or []) if str(note).strip())
            or None
        )
        rows.append(
            {
                "execution_id": record.id,
                "trace_uid": record.trace_uid,
                "case_id": record.case_id,
                "case_version": record.case_version,
                "case_code": _snapshot_value(snapshot, "code", case.code),
                "case_name": _snapshot_value(snapshot, "name", case.name),
                "case_type": case_type_label(
                    _snapshot_value(snapshot, "case_type", case.case_type)
                ),
                "priority": _snapshot_value(snapshot, "priority", case.priority),
                "case_status": case_status_label(
                    _snapshot_value(snapshot, "status", case.status)
                ),
                "tags": ",".join(tags) if isinstance(tags, list) else tags,
                "owner": _snapshot_value(snapshot, "owner", case.owner),
                "dataset_version": _snapshot_value(
                    snapshot, "dataset_version", case.dataset_version
                ),
                "as_of": _snapshot_value(snapshot, "as_of", record.as_of),
                "grading_mode": grading_mode_label(
                    record.grading_mode or _snapshot_value(snapshot, "grading_mode")
                ),
                "expected_answer": _snapshot_value(
                    snapshot, "expected_answer", case.expected_answer
                ),
                "query": _snapshot_value(snapshot, "query", case.query),
                "user_goal": _snapshot_value(snapshot, "user_goal", case.user_goal),
                "task_id": record.task_id,
                "task_name": task_names.get(int(record.task_id))
                if record.task_id
                else None,
                "source": source_label(record.source),
                "status": status_label(record.status),
                "status_code": record.status,
                "pass_flag": bool_text(record.pass_flag),
                "total_score": record.total_score,
                "termination_status": status_label(record.termination_status),
                "attempt_no": record.attempt_no,
                "attempt_count": attempts_by_task.get(int(record.task_id), 1)
                if record.task_id
                else 1,
                "error_kind": error_kind_label(record.error_kind),
                "root_cause": root_cause_label(record.root_cause),
                "manual_issue_type": manual_issue_type_label(record.manual_issue_type),
                "manual_root_cause": record.manual_root_cause,
                "manual_note": record.manual_note,
                "marked_by": record.marked_by,
                "marked_at": format_datetime(record.marked_at),
                "lucky_pass": bool_text(record.lucky_pass),
                "turns_used": record.turns_used,
                "max_turns": record.max_turns,
                "latency_ms": record.latency_ms,
                "ttft_ms": record.ttft_ms,
                "simulator_tokens": record.simulator_tokens,
                "judge_tokens": record.judge_tokens,
                "total_tokens": int(record.simulator_tokens or 0)
                + int(record.judge_tokens or 0),
                "grader_version": record.grader_version,
                "environment_id": record.environment_id,
                "environment_name": env_names.get(int(record.environment_id))
                if record.environment_id
                else None,
                "started_at": format_datetime(record.started_at),
                "finished_at": format_datetime(record.finished_at),
                "error_message": record.error_message,
                "judge_notes": _judge_notes(record),
                "final_answer": final_answer,
                "self_check_status": self_check_status_label(
                    str(sc.get("status")) if sc.get("status") else None
                ),
                "self_check_status_code": (
                    str(sc.get("status")) if sc.get("status") else None
                ),
                "self_check_trigger": sc.get("trigger"),
                "self_check_skip_reason": sc.get("skip_reason"),
                "self_check_conclusion": self_check_conclusion,
                "self_check_session_id": sc.get("session_id"),
                "self_check_template": self_check_template,
                "self_check_latency_ms": sc.get("latency_ms"),
                "self_check_performed_at": sc.get("performed_at"),
                "self_check_error": sc.get("error"),
                "self_check_notes": self_check_notes,
                "self_check_prompt": sc.get("prompt"),
                "self_check_request": sc.get("request_payload"),
                "self_check_response": sc.get("response_raw"),
                "rule_result": record.rule_result,
                "judge_result": record.judge_result,
                "answer_grading": record.answer_grading,
                "fact_results": record.fact_results,
                "diagnostics": record.diagnostics,
                "judges": [_judge_payload(judge) for judge in record.judges],
                "turns": [_turn_payload(turn) for turn in record.turns],
                "case_snapshot": snapshot,
                # ARCH-006：冷盘根键 telemetry（错误摘要 / 轨道元数据）hydrate 后原样导出，
                # 与单笔执行详情 / 批量任务导出行结构保持一致。
                "telemetry": getattr(record, "telemetry", None),
            }
        )
    # 追加人读派生字段（裁判结论 / 事实命中 / 诊断摘要 / 建议排查方向等）。
    return enrich_result_rows(
        rows, borderline_score=settings.report_borderline_score
    )


async def _iter_case_history_row_chunks(
    db: AsyncSession | None,
    case: TestCase,
    records: list[ExecutionRecord],
    context: _CaseHistoryContext,
) -> AsyncIterator[list[dict[str, Any]]]:
    """按冷盘解压体积把一批历史执行切成 hydrate 子批，逐子批回填 → 建行 → 产出。

    与任务导出（tasks.py）同口径：AUDIT-021 冷热分离后 request_payload /
    response_raw / tool_calls / final_answer 全文只在 ``.json.zst``，导出前按
    ``plan_hydrate_chunks`` 的字节预算分批回填，内存峰值由预算而非条数决定。
    ``db is None`` 时每个子批使用短生命周期 Session（仅版本快照回查需要）。
    """
    pending = deque(records)
    # 解除对整批列表的本地引用：回填值挂在 ORM 对象上，列表活着已产出子批就无法回收。
    records = []  # type: ignore[assignment]
    for size in await plan_hydrate_chunks(pending):
        chunk = [pending.popleft() for _ in range(size)]
        # 多用户并发下载：解压回填 + 建行受进程级闸门限制；yield 放在闸门外。
        async with hydrate_slot():
            if db is None:
                async with SessionLocal() as chunk_db:
                    await hydrate_execution_records(chunk_db, chunk)
            else:
                await hydrate_execution_records(db, chunk)
            rows = _build_case_history_rows(case, chunk, context)
            # 行数据只引用字段值：立即释放子批 ORM 上的重型回填。
            release_hydrated_records(db, chunk)
        chunk = None
        yield rows
        rows = None


async def _collect_case_history_rows(
    db: AsyncSession,
    case: TestCase,
    *,
    include_sandbox: bool,
    after_id: int = 0,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """收集一批单用例历史执行并整理成导出行（整批行同时驻留内存）。

    供小数据量 / 单元测试使用；流式导出请走 ``iter_case_history_rows``。
    """
    records = await _load_case_history_records(
        db, case, include_sandbox=include_sandbox, after_id=after_id, limit=limit
    )
    if not records:
        return []
    context = await _build_case_history_context(
        db, case, records, include_sandbox=include_sandbox
    )
    chunks = _iter_case_history_row_chunks(db, case, records, context)
    records = []
    rows: list[dict[str, Any]] = []
    async for chunk_rows in chunks:
        rows.extend(chunk_rows)
        chunk_rows = None
    return rows


async def iter_case_history_rows(
    db: AsyncSession | None,
    case: TestCase,
    *,
    include_sandbox: bool,
    batch_size: int = 100,
):
    """按 id 游标分批产出单用例历史执行行，供 JSONL / Excel 流式导出使用。

    两级分批：外层按 ``batch_size`` 条游标分页，内层按冷盘解压体积切 hydrate 子批，
    单条 Trace 十几 MB 时内存峰值也不会随条数线性增长。
    ``db is None`` 时每批 / 每子批使用短生命周期 ``SessionLocal``，避免慢下载长时间占用连接池。
    """
    after_id = 0
    while True:
        if db is None:
            async with SessionLocal() as batch_db:
                records = await _load_case_history_records(
                    batch_db,
                    case,
                    include_sandbox=include_sandbox,
                    after_id=after_id,
                    limit=batch_size,
                )
                if not records:
                    return
                context = await _build_case_history_context(
                    batch_db, case, records, include_sandbox=include_sandbox
                )
                # 剥离 ORM 会话：后续子批 hydrate / 建行不再依赖该连接。
                batch_db.expunge_all()
        else:
            records = await _load_case_history_records(
                db,
                case,
                include_sandbox=include_sandbox,
                after_id=after_id,
                limit=batch_size,
            )
            if not records:
                return
            context = await _build_case_history_context(
                db, case, records, include_sandbox=include_sandbox
            )
        after_id = int(records[-1].id)
        is_last_batch = len(records) < batch_size
        chunks = _iter_case_history_row_chunks(db, case, records, context)
        # 整批 ORM 对象只允许待处理队列持有，子批产出后才能逐个回收。
        records = []  # type: ignore[assignment]
        async for rows in chunks:
            # 逐个释放已产出行引用：消费方处理完一行后，子批列表不再持有重型 dict。
            for index in range(len(rows)):
                row = rows[index]
                rows[index] = None  # type: ignore[call-overload]
                yield row
                row = None
            rows = None
        if is_last_batch:
            return


async def _count_case_history_rows(
    db: AsyncSession, case: TestCase, *, include_sandbox: bool
) -> int:
    conditions = [ExecutionRecord.case_id == case.id]
    if not include_sandbox:
        conditions.append(ExecutionRecord.source != ExecutionSource.SANDBOX)
    return int(
        await db.scalar(
            select(func.count()).select_from(ExecutionRecord).where(*conditions)
        )
    )


async def _build_case_history_stats(
    db: AsyncSession, case: TestCase, *, include_sandbox: bool
) -> dict[str, Any]:
    """R4-A11：轻量 SQL 流式预聚合完整 JSONL ``meta.stats``（不读取重字段）。"""
    conditions = [ExecutionRecord.case_id == case.id]
    if not include_sandbox:
        conditions.append(ExecutionRecord.source != ExecutionSource.SANDBOX)
    stmt = (
        select(
            ExecutionRecord.status,
            ExecutionRecord.pass_flag,
            ExecutionRecord.total_score,
            ExecutionRecord.latency_ms,
            ExecutionRecord.case_version,
            ExecutionRecord.source,
            ExecutionRecord.started_at,
            Environment.name,
        )
        .outerjoin(Environment, Environment.id == ExecutionRecord.environment_id)
        .where(*conditions)
        .order_by(ExecutionRecord.id.asc())
    )
    accumulator = CaseHistoryStatsAccumulator()
    result = await db.stream(stmt)
    async for row in result:
        accumulator.add(
            {
                "status_code": row.status,
                "pass_flag": bool_text(row.pass_flag),
                "total_score": row.total_score,
                "latency_ms": row.latency_ms,
                "case_version": row.case_version,
                "source": source_label(row.source),
                "environment_name": row.name,
                "started_at": format_datetime(row.started_at),
            }
        )
    return accumulator.result()


@router.get(
    "/{case_id}/export/executions",
    summary="导出用例历史执行记录（趋势报表 Excel / 完整 JSONL）",
    dependencies=[Depends(require_any("execution:export", "case:export"))],
)
async def export_case_executions(
    case_id: int,
    format: Literal["xlsx", "jsonl"] = Query(
        default="xlsx",
        description=(
            "导出格式：xlsx 为人读趋势报表（概览 / 历史明细 / 口径说明），"
            "超长字段按 Excel 上限截断；jsonl 不截断，完整保留轮次轨迹等大字段"
        ),
    ),
    include_sandbox: bool = Query(
        default=False,
        description="是否包含草稿试跑（sandbox 调试执行）；默认与用例趋势口径一致：不含",
    ),
    db: AsyncSession = Depends(get_db),
    operator: str = Depends(get_current_operator),
) -> Response:
    case = await _get_case(db, case_id, include_deleted=True)
    row_count = await _count_case_history_rows(
        db, case, include_sandbox=include_sandbox
    )
    if not row_count:
        raise ValidationError("该用例暂无可导出的执行记录")
    exported_at = now()
    code_part = _safe_filename_part(case.code)
    if format == "jsonl":
        stats = await _build_case_history_stats(
            db, case, include_sandbox=include_sandbox
        )
        db.expunge_all()
        await db.rollback()
        return StreamingResponse(
            iter_case_history_jsonl(
                case,
                iter_case_history_rows(
                    None,
                    case,
                    include_sandbox=include_sandbox,
                ),
                include_sandbox=include_sandbox,
                exported_by=operator,
                exported_at=exported_at,
                row_count=int(stats.get("total") or 0),
                stats=stats,
            ),
            media_type="application/x-ndjson; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="case_{code_part}_history_'
                    f'{exported_at:%Y%m%d_%H%M%S}.jsonl"'
                ),
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    # XLSX 同样提前释放请求级事务，内部按游标短会话分批拉取，避免长时间写盘占连接池。
    db.expunge_all()
    await db.rollback()
    fd, temp_path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    try:
        await write_case_history_workbook(
            temp_path,
            case,
            iter_case_history_rows(
                None,
                case,
                include_sandbox=include_sandbox,
            ),
            exported_by=operator,
            exported_at=exported_at,
            include_sandbox=include_sandbox,
            total_rows=row_count,
            base_url=settings.report_base_url,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise
    return FileResponse(
        temp_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"case_{code_part}_history_{exported_at:%Y%m%d_%H%M%S}.xlsx",
        headers={"Access-Control-Expose-Headers": "Content-Disposition"},
        background=BackgroundTask(os.unlink, temp_path),
    )
