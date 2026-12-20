"""ORM → Schema 序列化辅助。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, select
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.asset_scope import resolve_l2_by_code
from agent_eval.core.crypto import decrypt_value, mask_value
from agent_eval.core.secret_masker import (
    mask_cookies_template,
    mask_mapping,
    mask_nested,
    mask_pre_hook,
)
from agent_eval.db.session import current_domain_id, current_project_id
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.schemas.case import CaseOut
from agent_eval.schemas.environment import (
    BasicAuthOut,
    EnvironmentOut,
    EnvVariableOut,
    MtlsAuthOut,
)
from agent_eval.schemas.model_config import ModelConfigOut
from agent_eval.schemas.task import ExecutionDetail, ExecutionListItem, TaskOut
from agent_eval.services.engine.task_state import available_actions as task_available_actions
from agent_eval.services.storage.hydrate import hydrate_execution_detail


def env_variable_to_out(variable: Any, *, reveal: bool = False) -> EnvVariableOut:
    raw = decrypt_value(variable.value_encrypted) or ""
    return EnvVariableOut(
        id=variable.id,
        key=variable.key,
        value_masked=mask_value(raw) if variable.is_secret else raw,
        value_plain=raw if (reveal or not variable.is_secret) else None,
        is_secret=variable.is_secret,
        description=variable.description,
        updated_at=variable.updated_at,
    )


def env_to_out(env: Environment, *, reveal: bool = False) -> EnvironmentOut:
    # 显式组装：variables 需要按掩码规则转换，basic_auth 需要屏蔽密码
    fields = {
        name: getattr(env, name)
        for name in EnvironmentOut.model_fields
        if name not in {"variables", "basic_auth", "mtls"} and hasattr(env, name)
    }
    if not reveal:
        # P1-05：无 environment:secret_read 时，headers_template / pre_hook 中的凭据明文必须脱敏
        fields["headers_template"] = mask_mapping(fields.get("headers_template"))
        fields["pre_hook"] = mask_pre_hook(fields.get("pre_hook"))
        fields["pre_hooks"] = mask_pre_hook(fields.get("pre_hooks"))
        fields["cookies_template"] = mask_cookies_template(fields.get("cookies_template"))
        # AUDIT-018：body_template 中的敏感字面量（app_secret 等）同样必须掩码
        fields["body_template"] = mask_nested(fields.get("body_template"))
    if fields.get("visibility") is None:
        fields["visibility"] = "SHARED"
    if fields.get("is_archived") is None:
        fields["is_archived"] = False
    if fields.get("max_concurrency") is None:
        # 存量行 / 测试桩可能未设置新字段：按服务端默认并发 10 序列化。
        fields["max_concurrency"] = 10
    basic = env.basic_auth or {}
    basic_out = (
        BasicAuthOut(
            username=str(basic.get("username") or ""),
            password_set=bool(basic.get("password_encrypted")),
            password=(
                decrypt_value(basic.get("password_encrypted")) if reveal else None
            ),
        )
        if basic.get("username")
        else None
    )
    mtls = env.mtls or {}
    cert_set = bool(mtls.get("client_cert_encrypted"))
    key_set = bool(mtls.get("client_key_encrypted"))
    mtls_out = (
        MtlsAuthOut(
            enabled=bool(cert_set and key_set),
            cert_set=cert_set,
            key_set=key_set,
            key_password_set=bool(mtls.get("key_password_encrypted")),
            ca_set=bool(mtls.get("ca_cert_encrypted")),
            client_cert_pem=(
                decrypt_value(mtls.get("client_cert_encrypted")) if reveal else None
            ),
            client_key_pem=(
                decrypt_value(mtls.get("client_key_encrypted")) if reveal else None
            ),
            key_password=(
                decrypt_value(mtls.get("key_password_encrypted")) if reveal else None
            ),
            ca_cert_pem=(
                decrypt_value(mtls.get("ca_cert_encrypted")) if reveal else None
            ),
        )
        if (cert_set or key_set or mtls.get("ca_cert_encrypted"))
        else None
    )
    return EnvironmentOut(
        **fields,
        basic_auth=basic_out,
        mtls=mtls_out,
        variables=[
            env_variable_to_out(item, reveal=reveal) for item in env.variables
        ],
    )


def model_to_out(model: ModelConfig, *, reveal: bool = False) -> ModelConfigOut:
    data = ModelConfigOut.model_validate(model)
    raw_key = decrypt_value(model.api_key_encrypted)
    data.api_key_masked = mask_value(raw_key) if raw_key else ""
    raw_serve_password = decrypt_value(model.serve_password_encrypted)
    data.serve_password_masked = mask_value(raw_serve_password) if raw_serve_password else ""
    if reveal:
        data.api_key = raw_key or None
        data.serve_password = raw_serve_password or None
    else:
        # P2-12：extra_params 可能承载 api_key / authorization 等自定义请求头，递归脱敏
        data.extra_params = mask_nested(model.extra_params)
    return data


def case_to_out(
    case: TestCase,
    *,
    env_name: str | None = None,
    simulator_code: str | None = None,
    judge_code: str | None = None,
    simulator_name: str | None = None,
    judge_name: str | None = None,
    exec_stat: Any | None = None,
) -> CaseOut:
    data = CaseOut.model_validate(case)
    data.environment_name = env_name
    data.simulator_template_code = simulator_code
    data.judge_template_code = judge_code
    data.simulator_template_name = simulator_name
    data.judge_template_name = judge_name
    if exec_stat is not None:
        data.exec_stat = exec_stat
    return data


def execution_to_item(
    record: ExecutionRecord | Row,
    *,
    task_name: str | None = None,
    case_code: str | None = None,
    case_name: str | None = None,
    owner: str | None = None,
) -> ExecutionListItem:
    """列表/明细条目序列化。

    ``record`` 既接受整行 ORM 对象，也接受按 EXECUTION_ITEM_COLUMNS 裁剪
    后的轻量 Row（字段按列名访问，二者属性读法一致）。
    """
    return ExecutionListItem(
        id=record.id,
        task_id=record.task_id,
        task_name=task_name,
        case_id=record.case_id,
        case_code=case_code,
        case_name=case_name,
        owner=owner,
        case_version=record.case_version,
        source=record.source,
        status=record.status,
        attempt_no=record.attempt_no,
        error_kind=record.error_kind,
        error_message=record.error_message,
        pass_flag=record.pass_flag,
        total_score=record.total_score,
        termination_status=record.termination_status,
        turns_used=record.turns_used,
        latency_ms=record.latency_ms,
        ttft_ms=record.ttft_ms,
        simulator_tokens=record.simulator_tokens,
        judge_tokens=record.judge_tokens,
        grading_mode=record.grading_mode,
        lucky_pass=record.lucky_pass,
        root_cause=record.root_cause,
        first_error_turn=getattr(record, "first_error_turn", None),
        trajectory_flags=getattr(record, "trajectory_flags", None),
        manual_issue_type=record.manual_issue_type,
        manual_root_cause=record.manual_root_cause,
        manual_note=record.manual_note,
        marked_by=record.marked_by,
        marked_at=record.marked_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        telemetry_status=str(getattr(record, "telemetry_status", "NONE") or "NONE"),
        telemetry_attempts=int(getattr(record, "telemetry_attempts", 0) or 0),
        telemetry_next_retry_at=getattr(record, "telemetry_next_retry_at", None),
    )


#: 列表/分页序列化（execution_to_item）实际用到的标量列。
#: 列表查询用它替代整行 ORM 加载，避免把 case_snapshot / judge_result /
#: answer_grading / diagnostics / self_check 等大 JSON 列带进分页结果。
EXECUTION_ITEM_COLUMNS: tuple[ColumnElement[Any], ...] = (
    ExecutionRecord.id,
    ExecutionRecord.task_id,
    ExecutionRecord.case_id,
    ExecutionRecord.case_version,
    ExecutionRecord.source,
    ExecutionRecord.status,
    ExecutionRecord.attempt_no,
    ExecutionRecord.error_kind,
    ExecutionRecord.error_message,
    ExecutionRecord.pass_flag,
    ExecutionRecord.total_score,
    ExecutionRecord.termination_status,
    ExecutionRecord.turns_used,
    ExecutionRecord.latency_ms,
    ExecutionRecord.ttft_ms,
    ExecutionRecord.simulator_tokens,
    ExecutionRecord.judge_tokens,
    ExecutionRecord.grading_mode,
    ExecutionRecord.lucky_pass,
    ExecutionRecord.root_cause,
    ExecutionRecord.first_error_turn,
    ExecutionRecord.trajectory_flags,
    ExecutionRecord.manual_issue_type,
    ExecutionRecord.manual_root_cause,
    ExecutionRecord.manual_note,
    ExecutionRecord.marked_by,
    ExecutionRecord.marked_at,
    ExecutionRecord.started_at,
    ExecutionRecord.finished_at,
    ExecutionRecord.telemetry_status,
    ExecutionRecord.telemetry_attempts,
    ExecutionRecord.telemetry_next_retry_at,
)


async def _self_check_with_template_name(
    db: AsyncSession, payload: dict | None
) -> dict | None:
    """给历史自检结果补齐模板名称，界面不再直接展示模板编码。"""
    if not isinstance(payload, dict):
        return payload
    data = dict(payload)
    code = data.get("template_code")
    if not code or data.get("template_name"):
        return data
    if str(code) == "PROMPT_OVERRIDE":
        data["template_name"] = "用例自定义覆写"
        return data
    template = await resolve_l2_by_code(
        db,
        PromptTemplate,
        PromptTemplate.code,
        str(code),
        project_id=current_project_id(),
        domain_id=current_domain_id(),
        active_only=False,
    )
    if template is not None:
        data["template_name"] = template.name
    return data


async def build_execution_detail(
    db: AsyncSession,
    record: ExecutionRecord,
    *,
    task_name: str | None = None,
    case_code: str | None = None,
    case_name: str | None = None,
    owner: str | None = None,
) -> ExecutionDetail:
    # 冷热分离透明读取：先还原轮次重型字段与用例快照，再按原结构序列化。
    await hydrate_execution_detail(db, record, record.turns)
    base = execution_to_item(
        record, task_name=task_name, case_code=case_code, case_name=case_name, owner=owner
    )
    environment_name: str | None = None
    if record.environment_id:
        environment_name = await db.scalar(
            select(Environment.name).where(Environment.id == record.environment_id)
        )
    raw_payloads = [
        {
            "turn": turn.turn_index,
            "request": turn.request_payload,
            "response": turn.response_raw,
        }
        for turn in record.turns
    ]
    return ExecutionDetail(
        **base.model_dump(),
        environment_id=record.environment_id,
        environment_name=environment_name,
        max_turns=record.max_turns,
        simulator_template_version=record.simulator_template_version,
        judge_template_version=record.judge_template_version,
        rule_result=record.rule_result,
        judge_result=record.judge_result,
        case_snapshot=record.case_snapshot or {},
        trace_uid=record.trace_uid,
        trace_expired=bool(getattr(record, "trace_expired", False)),
        turns=record.turns,
        judges=record.judges,
        answer_grading=record.answer_grading,
        fact_results=record.fact_results,
        diagnostics=record.diagnostics,
        grader_version=record.grader_version,
        as_of=record.as_of,
        self_check=await _self_check_with_template_name(db, record.self_check),
        raw_request_response=raw_payloads,
        telemetry=getattr(record, "telemetry", None),
    )


def task_to_out(
    task: BatchTask,
    *,
    env_name: str | None = None,
    run_count: int = 0,
    unfinished_cases: int = 0,
    retry_failed_targets: int = 0,
    retry_case_targets: int = 0,
    retrying_cases: list[int] | None = None,
    chain_status: str | None = None,
    active_run_id: int | None = None,
    active_run_status: str | None = None,
    chain_finished_rounds: int = 0,
    include_case_ids: bool = True,
) -> TaskOut:
    data = TaskOut.model_validate(task)
    if not include_case_ids:
        # R2 FINAL-20：列表接口瘦身——case_ids 可能长达数千个，列表只给 total_cases；
        # 详情 / 复制等需要完整 ID 列表的场景仍默认返回。
        data.case_ids = []
    from agent_eval.services.engine.task_state import task_role as resolve_task_role

    data.task_role = resolve_task_role(task)
    data.available_actions = task_available_actions(
        task,
        unfinished_cases=unfinished_cases,
        retry_failed_targets=retry_failed_targets,
        retry_case_targets=retry_case_targets,
        retrying_cases=len(retrying_cases or []),
        active_run_status=active_run_status,
        chain_status=chain_status,
    )
    data.environment_name = env_name
    data.run_count = run_count
    data.unfinished_cases = unfinished_cases
    data.chain_status = chain_status
    data.active_run_id = active_run_id
    data.active_run_status = active_run_status
    data.chain_finished_rounds = chain_finished_rounds
    if retrying_cases is not None:
        data.retrying_cases = retrying_cases
    return data
