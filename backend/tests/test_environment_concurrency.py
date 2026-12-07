"""ARCH-008 WP-01/WP-02：环境并发、超时上限与队列按环境公平抢占。"""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select, text, update

from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.models.enums import ExecutionStatus
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.schemas.environment import (
    EnvironmentBase,
    EnvironmentCreate,
    EnvironmentOut,
    EnvironmentUpdate,
)
from agent_eval.services.engine import queue as queue_module


def _base_payload(**overrides):
    payload = {
        "code": "ENV-ARCH008",
        "name": "ARCH-008 env",
        "base_url": "https://example.com",
        "health_path": "/health",
        "api_path": "/api/chat",
    }
    payload.update(overrides)
    return payload


def test_environment_schema_defaults_and_bounds() -> None:
    env = EnvironmentBase(**_base_payload())
    assert env.max_concurrency == 10
    assert env.timeout_seconds == 60.0

    upper = EnvironmentCreate(**_base_payload(max_concurrency=1000, timeout_seconds=3600))
    assert upper.max_concurrency == 1000
    assert upper.timeout_seconds == 3600.0

    with pytest.raises(ValidationError):
        EnvironmentBase(**_base_payload(max_concurrency=0))
    with pytest.raises(ValidationError):
        EnvironmentBase(**_base_payload(max_concurrency=1001))
    with pytest.raises(ValidationError):
        EnvironmentBase(**_base_payload(timeout_seconds=3601))


def test_environment_update_allows_partial_concurrency() -> None:
    update = EnvironmentUpdate(max_concurrency=42)
    assert update.max_concurrency == 42
    assert update.timeout_seconds is None
    with pytest.raises(ValidationError):
        EnvironmentUpdate(max_concurrency=1001)


def test_environment_out_defaults_for_legacy_rows() -> None:
    # 存量行没有新字段时，序列化必须回退默认 10，而不是报错。
    assert EnvironmentOut.model_fields["max_concurrency"].default == 10


def test_protocol_sync_does_not_overwrite_concurrency() -> None:
    from agent_eval.api.v1.environment_collab import _PROTOCOL_FIELDS

    assert "max_concurrency" not in _PROTOCOL_FIELDS


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _project_id() -> int:
    async with open_bypass_session() as db:
        project_id = await db.scalar(
            select(Project.id).where(Project.code == settings.default_project_code)
        )
        if project_id is None:
            project_id = await db.scalar(select(Project.id).order_by(Project.id))
        assert project_id is not None
        return int(project_id)


async def _project_id_by_code(code: str) -> int:
    async with open_bypass_session() as db:
        project_id = await db.scalar(select(Project.id).where(Project.code == code))
        assert project_id is not None, f"项目 {code} 不存在"
        return int(project_id)


async def _create_env(project_id: int, code: str, max_concurrency: int) -> int:
    async with open_bypass_session() as db:
        env = Environment(
            project_id=project_id,
            code=code,
            name=code,
            base_url="http://127.0.0.1:8002",
            health_path="/health",
            api_method="POST",
            api_path="/chat",
            session_mode="SERVER_RETURNED",
            timeout_seconds=60,
            max_concurrency=max_concurrency,
            verify_ssl=False,
            is_active=True,
            visibility="SHARED",
        )
        db.add(env)
        await db.commit()
        return int(env.id)


async def _cleanup_envs(env_ids: list[int], case_id: int | None = None) -> None:
    if not env_ids and case_id is None:
        return
    async with open_bypass_session() as db:
        if env_ids:
            await db.execute(
                delete(ExecutionRecord).where(
                    ExecutionRecord.environment_id.in_(env_ids)
                )
            )
            await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
        if case_id is not None:
            await db.execute(delete(TestCase).where(TestCase.id == case_id))
        await db.commit()


async def _create_case(project_id: int) -> int:
    marker = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        case = TestCase(
            project_id=project_id,
            code=f"ARCH008-CASE-{marker}",
            name="ARCH-008 case",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            current_version=1,
            dedupe_hash=f"arch008-{marker}",
        )
        db.add(case)
        await db.commit()
        return int(case.id)


def _queued_record(project_id: int, case_id: int, environment_id: int) -> ExecutionRecord:
    return ExecutionRecord(
        project_id=project_id,
        project_stage="DEV",
        trace_uid=str(uuid.uuid4()),
        case_id=case_id,
        case_version=1,
        environment_id=environment_id,
        source="DEBUG",
        status=ExecutionStatus.QUEUED.value,
        attempt_no=1,
        started_at=now(),
    )


@pytest.mark.asyncio
async def test_eligible_environments_returns_per_env_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _project_id()
    marker = uuid.uuid4().hex[:8]
    env_a = await _create_env(project_id, f"ARCH008-A-{marker}", 1)
    env_b = await _create_env(project_id, f"ARCH008-B-{marker}", 5)
    try:
        async with open_bypass_session() as db:
            env_b_row = await db.get(Environment, env_b)
            assert env_b_row is not None
            env_b_row_code = env_b_row.code
            eligible = await queue_module._eligible_environments(db, [project_id])
        assert env_a in eligible and eligible[env_a] == 1
        assert eligible[env_b] == 5
        assert env_b_row_code
    finally:
        await _cleanup_envs([env_a, env_b])


@pytest.mark.asyncio
async def test_claim_candidates_caps_low_concurrency_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _project_id()
    marker = uuid.uuid4().hex[:8]
    case_id = await _create_case(project_id)
    env_a = await _create_env(project_id, f"ARCH008-QA-{marker}", 1)
    env_b = await _create_env(project_id, f"ARCH008-QB-{marker}", 5)
    try:
        async with open_bypass_session() as db:
            for _ in range(30):
                db.add(
                    ExecutionRecord(
                        project_id=project_id,
                        project_stage="DEV",
                        trace_uid=str(uuid.uuid4()),
                        case_id=case_id,
                        case_version=1,
                        environment_id=env_a,
                        source="DEBUG",
                        status=ExecutionStatus.QUEUED.value,
                        attempt_no=1,
                        started_at=now(),
                    )
                )
            for _ in range(5):
                db.add(
                    ExecutionRecord(
                        project_id=project_id,
                        project_stage="DEV",
                        trace_uid=str(uuid.uuid4()),
                        case_id=case_id,
                        case_version=1,
                        environment_id=env_b,
                        source="DEBUG",
                        status=ExecutionStatus.QUEUED.value,
                        attempt_no=1,
                        started_at=now(),
                    )
                )
            await db.commit()

        async with open_bypass_session() as db:
            candidates = await queue_module._claim_candidates(
                db,
                [
                    ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                    ExecutionRecord.project_id == project_id,
                    ExecutionRecord.environment_id.in_([env_a, env_b]),
                ],
                [project_id],
                per_project_cap=30,
                scan_limit=10,
                env_budget={env_a: 1, env_b: 5},
            )
        by_env: dict[int, int] = {}
        for _, _, _, environment_id in candidates:
            by_env[environment_id] = by_env.get(environment_id, 0) + 1
        assert by_env.get(env_a, 0) == 1
        assert by_env.get(env_b, 0) >= 1
    finally:
        await _cleanup_envs([env_a, env_b], case_id)


@pytest.mark.asyncio
async def test_claim_batch_uses_environment_limit_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _project_id()
    marker = uuid.uuid4().hex[:8]
    case_id = await _create_case(project_id)
    env_id = await _create_env(project_id, f"ARCH008-S-{marker}", 2)
    store = control_store
    monkeypatch.setattr(store, "_redis", None)
    monkeypatch.setattr(store, "_connected", False)
    store._local_slots.clear()
    try:
        async with open_bypass_session() as db:
            for _ in range(4):
                db.add(
                    ExecutionRecord(
                        project_id=project_id,
                        project_stage="DEV",
                        trace_uid=str(uuid.uuid4()),
                        case_id=case_id,
                        case_version=1,
                        environment_id=env_id,
                        source="DEBUG",
                        status=ExecutionStatus.QUEUED.value,
                        attempt_no=1,
                        started_at=now(),
                    )
                )
            await db.commit()
        claims = await queue_module.claim_batch(
            f"arch008-{marker}", stage_filter="ALL", limit=4
        )
        env_claims = [claim for claim in claims if claim.environment_id == env_id]
        assert env_claims
        assert all(claim.environment_limit == 2 for claim in env_claims)
        async with open_bypass_session() as db:
            running = await db.scalar(
                select(func.count(ExecutionRecord.id)).where(
                    ExecutionRecord.environment_id == env_id,
                    ExecutionRecord.status == ExecutionStatus.RUNNING.value,
                )
            )
        assert int(running or 0) <= 2
    finally:
        await _cleanup_envs([env_id], case_id)


@pytest.mark.asyncio
async def test_claim_candidates_cross_project_fairness_with_many_envs() -> None:
    """ARCH-008 P1-1：多环境项目不得在 rn=1 层饿死另一项目。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_a = await _project_id()
    try:
        project_b = await _project_id_by_code("ask-cause-qa")
    except AssertionError:
        pytest.skip("缺少第二个测试项目 ask-cause-qa")
    if project_a == project_b:
        pytest.skip("需要两个不同的测试项目")
    marker = uuid.uuid4().hex[:8]
    case_a = await _create_case(project_a)
    case_b = await _create_case(project_b)
    # 项目 A：10 个环境各排 3 条，环境 ID 均小于项目 B；项目 B：1 个高并发环境。
    # 若外层仅按 env_rn/env_id 排序，scan_limit 会全部被 A 的低 ID 环境占满。
    envs_a = [
        await _create_env(project_a, f"ARCH008-MA-{marker}-{index}", 1)
        for index in range(10)
    ]
    env_b = await _create_env(project_b, f"ARCH008-MB-{marker}", 50)
    try:
        async with open_bypass_session() as db:
            for env_id in envs_a:
                for _ in range(3):
                    db.add(_queued_record(project_a, case_a, env_id))
            db.add(_queued_record(project_b, case_b, env_b))
            await db.commit()

        async with open_bypass_session() as db:
            candidates = await queue_module._claim_candidates(
                db,
                [
                    ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                    ExecutionRecord.project_id.in_([project_a, project_b]),
                    ExecutionRecord.environment_id.in_([*envs_a, env_b]),
                ],
                [project_a, project_b],
                per_project_cap=12,
                scan_limit=5,
            )
        assert len(candidates) == 5
        by_project: dict[int, int] = {}
        for _, pid, _, _ in candidates:
            by_project[pid] = by_project.get(pid, 0) + 1
        # 两个项目在同一批次都必须拿到候选，且多环境项目不得独占 scan_limit。
        assert by_project.get(project_b, 0) >= 1
        assert by_project.get(project_a, 0) < 5
    finally:
        await _cleanup_envs(envs_a, case_a)
        await _cleanup_envs([env_b], case_b)


@pytest.mark.asyncio
async def test_claim_candidates_rotates_projects_when_projects_exceed_scan_limit() -> None:
    """R2-P1-1：项目数 > scan_limit 时，批次必须轮转覆盖全部项目，零饥饿。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    codes = ("ask-bill-qa", "ask-plan-qa", "ask-cause-qa")
    project_ids: list[int] = []
    try:
        for code in codes:
            project_ids.append(await _project_id_by_code(code))
    except AssertionError:
        pytest.skip("缺少三个演示项目，无法验证跨项目轮转")
    project_ids = sorted(set(project_ids))
    if len(project_ids) < 3:
        pytest.skip("需要至少三个不同项目")

    marker = uuid.uuid4().hex[:8]
    cases = {pid: await _create_case(pid) for pid in project_ids}
    envs: dict[int, int] = {}
    try:
        for pid in project_ids:
            envs[pid] = await _create_env(pid, f"ARCH008-ROT-{marker}-{pid}", 10)
        async with open_bypass_session() as db:
            for pid in project_ids:
                for _ in range(10):
                    db.add(_queued_record(pid, cases[pid], envs[pid]))
            await db.commit()

        seen: dict[int, int] = {pid: 0 for pid in project_ids}
        rotation_key = f"test-rotation-{marker}"
        for _ in range(6):
            async with open_bypass_session() as db:
                candidates = await queue_module._claim_candidates(
                    db,
                    [
                        ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                        ExecutionRecord.project_id.in_(project_ids),
                    ],
                    project_ids,
                    per_project_cap=4,
                    scan_limit=2,
                    rotation_key=rotation_key,
                )
            assert len(candidates) == 2
            for _, pid, _, _ in candidates:
                assert pid in seen
                seen[pid] += 1
            async with open_bypass_session() as db:
                await db.execute(
                    update(ExecutionRecord)
                    .where(
                        ExecutionRecord.id.in_(
                            [exec_id for exec_id, _, _, _ in candidates]
                        )
                    )
                    .values(status=ExecutionStatus.RUNNING.value)
                )
                await db.commit()

        assert all(count >= 1 for count in seen.values()), seen
        assert min(seen.values()) >= 2, seen
    finally:
        await _cleanup_envs(list(envs.values()))
        for case_id in cases.values():
            await _cleanup_envs([], case_id)


@pytest.mark.asyncio
async def test_claim_candidates_sql_env_budget_does_not_waste_scan_limit() -> None:
    """R2-P1-1：低额度环境在 SQL 层截断，scan_limit 不被无效候选浪费。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    project_id = await _project_id()
    marker = uuid.uuid4().hex[:8]
    case_id = await _create_case(project_id)
    env_a = await _create_env(project_id, f"ARCH008-BUD-A-{marker}", 1)
    env_b = await _create_env(project_id, f"ARCH008-BUD-B-{marker}", 20)
    try:
        async with open_bypass_session() as db:
            for _ in range(20):
                db.add(_queued_record(project_id, case_id, env_a))
                db.add(_queued_record(project_id, case_id, env_b))
            await db.commit()

        async with open_bypass_session() as db:
            candidates = await queue_module._claim_candidates(
                db,
                [
                    ExecutionRecord.status == ExecutionStatus.QUEUED.value,
                    ExecutionRecord.project_id == project_id,
                    ExecutionRecord.environment_id.in_([env_a, env_b]),
                ],
                [project_id],
                per_project_cap=20,
                scan_limit=10,
                env_budget={env_a: 1, env_b: 20},
                rotation_key=f"test-budget-{marker}",
            )
        assert len(candidates) == 10
        by_env: dict[int, int] = {}
        for _, _, _, env_id in candidates:
            assert env_id is not None
            by_env[env_id] = by_env.get(env_id, 0) + 1
        assert by_env.get(env_a, 0) == 1
        assert by_env.get(env_b, 0) == 9
    finally:
        await _cleanup_envs([env_a, env_b], case_id)


@pytest.mark.asyncio
async def test_max_concurrency_check_constraint_exact_names() -> None:
    """ARCH-008 P2-1：命名规范只加一层前缀，实库约束名与设计名精确一致。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT conrelid::regclass::text AS table_name, conname "
                    "FROM pg_constraint "
                    "WHERE conname IN ("
                    "'ck_environment_max_concurrency', "
                    "'ck_telemetry_provider_max_concurrency')"
                )
            )
        ).all()
        double_prefixed = await db.scalar(
            text(
                "SELECT count(*) FROM pg_constraint "
                "WHERE conname IN ("
                "'ck_environment_ck_environment_max_concurrency', "
                "'ck_telemetry_provider_ck_telemetry_provider_max_concurrency')"
            )
        )
    names = {(str(table).strip('"'), str(constraint)) for table, constraint in rows}
    assert ("environment", "ck_environment_max_concurrency") in names
    assert (
        "telemetry_provider",
        "ck_telemetry_provider_max_concurrency",
    ) in names
    assert int(double_prefixed or 0) == 0
