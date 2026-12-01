"""定时执行：时间计算、参数校验、派发与任务克隆。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select

from billing_qa.core.control_store import control_store
from billing_qa.core.schedule_time import (
    compute_next_run,
    normalize_local,
    normalize_weekdays,
    parse_time_text,
)
from billing_qa.db.session import SessionLocal
from billing_qa.models.enums import TaskScheduleType, TaskStatus
from billing_qa.models.task import BatchTask
from billing_qa.schemas.task import TaskCreate
from billing_qa.services.engine.schedule import (
    _plan_trigger_lock_name,
    clone_for_run,
    clone_next_round,
    round_task_name,
    run_due_tasks,
)
from billing_qa.services.engine.scheduler import scheduler

MONDAY = datetime(2026, 11, 16)  # 2026-11-16 是周一


# --------------------------------------------------------------------- 时间计算
def test_daily_next_run_same_day_and_rollover() -> None:
    assert compute_next_run(
        schedule_type="DAILY",
        schedule_time="09:30",
        base=MONDAY.replace(hour=8, minute=0),
    ) == MONDAY.replace(hour=9, minute=30)
    # 当天时刻已过 → 顺延到次日
    assert compute_next_run(
        schedule_type="DAILY",
        schedule_time="09:30",
        base=MONDAY.replace(hour=10, minute=0),
    ) == MONDAY.replace(hour=9, minute=30) + timedelta(days=1)


def test_weekly_next_run_picks_selected_weekday() -> None:
    # 周一 10:00，选周一/三/五 09:00 → 周三 09:00
    assert compute_next_run(
        schedule_type="WEEKLY",
        schedule_time="09:00",
        weekdays=[1, 3, 5],
        base=MONDAY.replace(hour=10, minute=0),
    ) == datetime(2026, 11, 18, 9, 0)
    # 周一 08:00 未到当天时刻 → 当天 09:00
    assert compute_next_run(
        schedule_type="WEEKLY",
        schedule_time="09:00",
        weekdays=[1, 3],
        base=MONDAY.replace(hour=8, minute=0),
    ) == MONDAY.replace(hour=9, minute=0)
    # 只有周一，且当天已过 → 下周一
    assert compute_next_run(
        schedule_type="WEEKLY",
        schedule_time="09:00",
        weekdays=[1],
        base=MONDAY.replace(hour=10, minute=0),
    ) == MONDAY.replace(hour=9, minute=0) + timedelta(days=7)


def test_weekday_and_time_normalization() -> None:
    assert normalize_weekdays([5, 1, 5, 3]) == [1, 3, 5]
    with pytest.raises(ValueError):
        normalize_weekdays([])
    with pytest.raises(ValueError):
        normalize_weekdays([0])
    with pytest.raises(ValueError):
        normalize_weekdays([8])
    assert parse_time_text("00:00").hour == 0
    assert parse_time_text("23:59").minute == 59
    for bad in ("24:00", "9:00", "09:60", "", "09-00"):
        with pytest.raises(ValueError):
            parse_time_text(bad)


def test_normalize_local_strips_timezone() -> None:
    aware = datetime(2026, 11, 16, 9, 0).astimezone()
    assert normalize_local(aware) == datetime(2026, 11, 16, 9, 0)
    assert normalize_local(None) is None


# --------------------------------------------------------------------- 参数校验
def _payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "name": "定时回归",
        "case_scope": "ALL_ACTIVE",
        "schedule_type": "IMMEDIATE",
    }
    base.update(overrides)
    return base


def test_create_immediate_clears_schedule_fields() -> None:
    data = TaskCreate(
        **_payload(scheduled_at=datetime.now() + timedelta(hours=1), schedule_time="09:00")
    )
    assert data.scheduled_at is None
    assert data.schedule_time is None
    assert data.schedule_weekdays == []


def test_create_scheduled_requires_future_time() -> None:
    with pytest.raises(ValidationError):
        TaskCreate(**_payload(schedule_type="SCHEDULED"))
    with pytest.raises(ValidationError):
        TaskCreate(
            **_payload(
                schedule_type="SCHEDULED", scheduled_at=datetime.now() - timedelta(minutes=1)
            )
        )
    moment = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
    data = TaskCreate(**_payload(schedule_type="SCHEDULED", scheduled_at=moment))
    assert data.scheduled_at == moment
    assert data.schedule_time is None


def test_create_periodic_validates_time_and_weekdays() -> None:
    with pytest.raises(ValidationError):
        TaskCreate(**_payload(schedule_type="DAILY"))
    with pytest.raises(ValidationError):
        TaskCreate(**_payload(schedule_type="DAILY", schedule_time="25:00"))

    daily = TaskCreate(**_payload(schedule_type="DAILY", schedule_time="09:05"))
    assert daily.schedule_time == "09:05"
    assert daily.schedule_weekdays == []

    with pytest.raises(ValidationError):
        TaskCreate(**_payload(schedule_type="WEEKLY", schedule_time="09:05"))
    weekly = TaskCreate(
        **_payload(schedule_type="WEEKLY", schedule_time="09:05", schedule_weekdays=[5, 1, 5])
    )
    assert weekly.schedule_weekdays == [1, 5]
    assert weekly.scheduled_at is None


# --------------------------------------------------------------------- 派发
def test_clone_for_run_isolates_history() -> None:
    plan = BatchTask(
        id=42,
        code="PLAN-1",
        name="每日回归",
        status=TaskStatus.SCHEDULED,
        control_state="RUNNING",
        case_ids=[1, 2],
        total_cases=2,
        concurrency=4,
        qps_limit=2.5,
        retry_on_env_error=False,
        max_env_retries=1,
        retry_on_error=True,
        max_error_retries=1,
        retry_backoff_seconds=9,
        schedule_type=TaskScheduleType.DAILY,
        schedule_time="09:00",
        schedule_active=True,
        created_by="admin",
    )
    run = clone_for_run(plan, current=datetime(2026, 11, 17, 9, 0))
    assert run.code != plan.code
    assert run.schedule_type == TaskScheduleType.IMMEDIATE
    assert run.schedule_source_id == 42
    assert run.schedule_active is False
    assert run.case_ids == [1, 2]
    assert run.total_cases == 2
    assert run.concurrency == 4
    assert run.qps_limit == 2.5
    assert run.retry_on_env_error is False
    assert run.retry_on_error is True
    assert run.max_error_retries == 1
    assert run.status == TaskStatus.PENDING
    assert run.created_by == "admin"
    assert run.next_run_at is None
    assert "11-17 09:00" in run.name


def test_clone_for_run_marks_first_round_for_multi_round_plan() -> None:
    plan = BatchTask(
        id=43,
        code="PLAN-2",
        name="指定时间三轮",
        status=TaskStatus.SCHEDULED,
        control_state="RUNNING",
        case_ids=[1],
        total_cases=1,
        schedule_type=TaskScheduleType.SCHEDULED,
        scheduled_at=datetime(2026, 11, 17, 22, 0),
        schedule_active=True,
        repeat_rounds=3,
        created_by="admin",
    )
    run = clone_for_run(plan, current=datetime(2026, 11, 17, 22, 0))
    assert run.round_index == 1
    assert run.repeat_rounds == 3
    assert run.schedule_source_id == 43
    assert "第 1/3 轮" in run.name


def test_round_task_name_keeps_first_round_and_avoids_stacking() -> None:
    assert round_task_name("回归任务", 1, 3) == "回归任务 · 第 1/3 轮"
    assert round_task_name("回归任务 · 第 1/3 轮", 2, 3) == "回归任务 · 第 2/3 轮"
    # 单轮任务保持原名，不追加轮次标识
    assert round_task_name("单轮任务", 1, 1) == "单轮任务"


def test_clone_next_round_increments_index() -> None:
    previous = BatchTask(
        id=7,
        code="RUN-1",
        name="回归任务",
        status=TaskStatus.COMPLETED,
        control_state="FINISHED",
        case_ids=[1, 2],
        total_cases=2,
        concurrency=2,
        qps_limit=4,
        retry_on_env_error=True,
        max_env_retries=2,
        retry_on_error=True,
        max_error_retries=2,
        retry_backoff_seconds=3,
        schedule_type=TaskScheduleType.IMMEDIATE,
        schedule_active=False,
        schedule_source_id=42,
        repeat_rounds=3,
        round_index=1,
    )
    clone = clone_next_round(previous, plan_id=42, round_index=2)
    assert clone.round_index == 2
    assert clone.repeat_rounds == 3
    assert clone.schedule_source_id == 42
    assert clone.round_prev_id == 7
    assert clone.schedule_type == TaskScheduleType.IMMEDIATE
    assert clone.schedule_active is False
    assert clone.status == TaskStatus.PENDING
    assert clone.case_ids == [1, 2]
    assert clone.retry_on_error is True
    assert clone.max_error_retries == 2
    assert "第 2/3 轮" in clone.name

    # 名称始终基于原始任务名，不逐轮叠加
    chained = clone_next_round(
        BatchTask(
            code="RUN-2",
            name=f"{previous.name} · 第 2/3 轮",
            status=TaskStatus.COMPLETED,
            control_state="FINISHED",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.IMMEDIATE,
            schedule_active=False,
            schedule_source_id=42,
            repeat_rounds=3,
            round_index=2,
        ),
        plan_id=42,
        round_index=3,
    )
    assert chained.name == f"{previous.name} · 第 3/3 轮"


@pytest.mark.asyncio
async def test_scheduler_chains_next_round(monkeypatch: pytest.MonkeyPatch) -> None:
    """上一轮正常完成后自动开始下一轮，轮次跑满后不再派生。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    code = f"ROUNDS-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        root = BatchTask(
            code=code,
            name="连续三轮",
            status=TaskStatus.COMPLETED,
            control_state="FINISHED",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.IMMEDIATE,
            schedule_active=True,
            repeat_rounds=3,
            round_index=1,
        )
        db.add(root)
        await db.commit()
        root_id = root.id
    created: list[int] = []
    try:
        await scheduler._start_next_round(root_id)
        assert len(started) == 1
        round2_id = started[0]
        created.append(round2_id)
        async with SessionLocal() as db:
            round2 = await db.get(BatchTask, round2_id)
            assert round2 is not None
            assert round2.round_index == 2
            assert round2.repeat_rounds == 3
            assert round2.schedule_source_id == root_id
            # 模拟第二轮跑完
            round2.status = TaskStatus.COMPLETED
            await db.commit()

        await scheduler._start_next_round(round2_id)
        assert len(started) == 2
        round3_id = started[1]
        created.append(round3_id)
        async with SessionLocal() as db:
            round3 = await db.get(BatchTask, round3_id)
            assert round3 is not None
            assert round3.round_index == 3
            assert round3.repeat_rounds == 3
            round3.status = TaskStatus.COMPLETED
            await db.commit()

        # 最后一轮完成后不再派生新轮次
        await scheduler._start_next_round(round3_id)
        assert len(started) == 2
    finally:
        await _cleanup(root_id, *created)


@pytest.mark.asyncio
async def test_start_next_round_skips_stopped_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停止计划后不再派生下一轮。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _complete_root(3, name="已停止连续多轮")
    try:
        async with SessionLocal() as db:
            root = await db.get(BatchTask, root_id)
            root.schedule_active = False
            await db.commit()
        await scheduler._start_next_round(root_id)
        assert started == []
        async with SessionLocal() as db:
            children = (
                (
                    await db.execute(
                        select(BatchTask).where(BatchTask.round_prev_id == root_id)
                    )
                )
                .scalars()
                .all()
            )
        assert children == []
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_resume_round_chains_aborts_pending_after_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """计划停止后，恢复扫描不会拉起待执行轮次，并把它作废。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _complete_root(3, name="停止后待恢复")
    child_id: int | None = None
    try:
        async with SessionLocal() as db:
            root = await db.get(BatchTask, root_id)
            root.schedule_active = False
            child = BatchTask(
                code=f"STOPPED-{uuid.uuid4().hex[:6]}",
                name="停止后待恢复 · 第 2/3 轮",
                status=TaskStatus.PENDING,
                control_state="RUNNING",
                case_ids=[1],
                total_cases=1,
                schedule_type=TaskScheduleType.IMMEDIATE,
                schedule_active=False,
                schedule_source_id=root_id,
                repeat_rounds=3,
                round_index=2,
                round_prev_id=root_id,
            )
            db.add(child)
            await db.commit()
            child_id = int(child.id)

        await scheduler.resume_round_chains()
        assert child_id not in started
        async with SessionLocal() as db:
            child = await db.get(BatchTask, child_id)
            assert child is not None
            assert child.status == TaskStatus.ABORTED
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()


async def _complete_root(rounds: int, name: str = "连续多轮") -> int:
    async with SessionLocal() as db:
        root = BatchTask(
            code=f"{name}-{uuid.uuid4().hex[:6]}",
            name=name,
            status=TaskStatus.COMPLETED,
            control_state="FINISHED",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.IMMEDIATE,
            schedule_active=True,
            repeat_rounds=rounds,
            round_index=1,
            finished_at=datetime.now(),
        )
        db.add(root)
        await db.commit()
        return int(root.id)


@pytest.mark.asyncio
async def test_start_next_round_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """重复触发（重跑 / 恢复扫描）不会重复派生下一轮。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _complete_root(2)
    try:
        await scheduler._start_next_round(root_id)
        await scheduler._start_next_round(root_id)
        await scheduler._start_next_round(root_id)
        async with SessionLocal() as db:
            children = (
                (
                    await db.execute(
                        select(BatchTask).where(BatchTask.round_prev_id == root_id)
                    )
                )
                .scalars()
                .all()
            )
        assert len(children) == 1
        assert children[0].round_index == 2
        assert children[0].round_prev_id == root_id
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_start_next_round_retries_after_creation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建下一轮 transient 失败时会自动重试并最终成功（自愈）。"""
    from billing_qa.services.engine import schedule as schedule_module

    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    real_clone = schedule_module.clone_next_round
    calls = {"count": 0}

    def flaky_clone(*args: object, **kwargs: object) -> BatchTask:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("模拟创建下一轮失败")
        return real_clone(*args, **kwargs)

    monkeypatch.setattr(schedule_module, "clone_next_round", flaky_clone)
    root_id = await _complete_root(2, name="连续多轮重试")
    try:
        await scheduler._start_next_round(root_id)
        assert calls["count"] >= 2
        assert started, "重试成功后应启动下一轮"
        async with SessionLocal() as db:
            children = (
                (
                    await db.execute(
                        select(BatchTask).where(BatchTask.round_prev_id == root_id)
                    )
                )
                .scalars()
                .all()
            )
        assert len(children) == 1
        assert children[0].round_index == 2
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_start_next_round_does_not_rerun_executed_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对已完成轮次重跑时，不应把已执行过的下一轮再次拉起。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _complete_root(2, name="连续多轮重跑")
    try:
        async with SessionLocal() as db:
            child = BatchTask(
                code=f"DONE-{uuid.uuid4().hex[:6]}",
                name="连续多轮重跑 · 第 2/2 轮",
                status=TaskStatus.COMPLETED,
                control_state="FINISHED",
                case_ids=[1],
                total_cases=1,
                schedule_type=TaskScheduleType.IMMEDIATE,
                schedule_active=False,
                schedule_source_id=root_id,
                repeat_rounds=2,
                round_index=2,
                round_prev_id=root_id,
            )
            db.add(child)
            await db.commit()

        await scheduler._start_next_round(root_id)
        assert started == []
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_resume_round_chains_starts_pending_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """下一轮已创建但启动失败/重启后停在 PENDING，恢复扫描会拉起。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _complete_root(3, name="连续多轮待恢复")
    child_id: int | None = None
    try:
        async with SessionLocal() as db:
            child = BatchTask(
                code=f"PENDING-{uuid.uuid4().hex[:6]}",
                name="连续多轮待恢复 · 第 2/3 轮",
                status=TaskStatus.PENDING,
                control_state="RUNNING",
                case_ids=[1],
                total_cases=1,
                schedule_type=TaskScheduleType.IMMEDIATE,
                schedule_active=False,
                schedule_source_id=root_id,
                repeat_rounds=3,
                round_index=2,
                round_prev_id=root_id,
            )
            db.add(child)
            await db.commit()
            child_id = int(child.id)

        await scheduler.resume_round_chains()
        async with SessionLocal() as db:
            child_status = (
                await db.execute(
                    select(BatchTask.status).where(BatchTask.id == child_id)
                )
            ).scalar_one_or_none()
        # 由本进程恢复，或已被后台扫描启动
        assert child_id in started or child_status != TaskStatus.PENDING.value
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_resume_round_chains_creates_missing_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上一轮已完成但下一轮未创建（进程异常），恢复扫描会补齐并启动。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _complete_root(2, name="连续多轮补链")
    try:
        # 宽限期外（模拟内联补链已失败一段时间）
        async with SessionLocal() as db:
            root = await db.get(BatchTask, root_id)
            root.finished_at = datetime.now() - timedelta(minutes=5)
            await db.commit()
        await scheduler.resume_round_chains()
        async with SessionLocal() as db:
            children = (
                (
                    await db.execute(
                        select(BatchTask).where(BatchTask.round_prev_id == root_id)
                    )
                )
                .scalars()
                .all()
            )
        assert len(children) == 1
        assert children[0].round_index == 2
        assert (
            int(children[0].id) in started
            or children[0].status != TaskStatus.PENDING.value
        )
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()


@pytest.mark.asyncio
async def test_run_due_tasks_clones_first_round_for_multi_round_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连续多轮的一次性计划：到点先克隆第 1 轮，计划行本身不执行。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr("billing_qa.services.engine.schedule.scheduler.start", fake_start)
    reference = datetime.now().replace(microsecond=0)
    code = f"PLAN-ROUNDS-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        plan = BatchTask(
            code=code,
            name="指定时间三轮",
            status=TaskStatus.SCHEDULED,
            control_state="RUNNING",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.SCHEDULED,
            scheduled_at=reference - timedelta(seconds=5),
            next_run_at=reference - timedelta(seconds=5),
            schedule_active=True,
            repeat_rounds=3,
        )
        db.add(plan)
        await db.commit()
        plan_id = plan.id
    try:
        await run_due_tasks(reference)
        assert len(started) == 1
        run_id = started[0]
        assert run_id != plan_id
        async with SessionLocal() as db:
            plan = await db.get(BatchTask, plan_id)
            run = await db.get(BatchTask, run_id)
            assert plan is not None and run is not None
            assert plan.status == TaskStatus.COMPLETED
            # 多轮计划的 schedule_active 表示轮次链继续，直到跑满或手动停止
            assert plan.schedule_active is True
            assert plan.next_run_at is None
            assert plan.last_run_at is not None
            assert run.schedule_source_id == plan_id
            assert run.round_index == 1
            assert run.repeat_rounds == 3
    finally:
        await _cleanup(plan_id, *started)


async def _cleanup(*task_ids: int) -> None:
    async with SessionLocal() as db:
        await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))
        await db.commit()


@pytest.mark.asyncio
async def test_run_due_tasks_fires_one_off_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr("billing_qa.services.engine.schedule.scheduler.start", fake_start)
    reference = datetime.now().replace(microsecond=0)
    code = f"PLAN-ONCE-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        problem = BatchTask(
            code=code,
            name="一次性定时",
            status=TaskStatus.SCHEDULED,
            control_state="RUNNING",
            case_ids=[],
            total_cases=0,
            schedule_type=TaskScheduleType.SCHEDULED,
            scheduled_at=reference - timedelta(seconds=5),
            next_run_at=reference - timedelta(seconds=5),
            schedule_active=True,
        )
        db.add(problem)
        await db.commit()
        problem_id = problem.id
    try:
        await run_due_tasks(reference)
        assert len(started) == 1
        assert started[0] != problem_id
        run_id = started[0]
        async with SessionLocal() as db:
            plan = await db.get(BatchTask, problem_id)
            run = await db.get(BatchTask, run_id)
            assert plan is not None and run is not None
            # 指定时间单轮计划也克隆独立执行行，计划行只保留配置。
            assert plan.status == TaskStatus.COMPLETED
            assert plan.schedule_active is False
            assert plan.next_run_at is None
            assert plan.last_run_at is not None
            assert plan.finished_at is not None
            assert run.schedule_source_id == problem_id
            assert run.round_index == 1
    finally:
        await _cleanup(problem_id, *started)


@pytest.mark.asyncio
async def test_run_due_tasks_clones_periodic_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr("billing_qa.services.engine.schedule.scheduler.start", fake_start)
    reference = datetime(2026, 11, 16, 10, 0)
    code = f"PLAN-DAILY-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        plan = BatchTask(
            code=code,
            name="每日回归",
            status=TaskStatus.SCHEDULED,
            control_state="RUNNING",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.DAILY,
            schedule_time="09:00",
            next_run_at=reference - timedelta(minutes=1),
            schedule_active=True,
        )
        db.add(plan)
        await db.commit()
        plan_id = plan.id
    run_ids: list[int] = []
    try:
        await run_due_tasks(reference)
        assert len(started) == 1
        run_id = started[0]
        assert run_id != plan_id
        run_ids.append(run_id)
        async with SessionLocal() as db:
            plan = await db.get(BatchTask, plan_id)
            run = await db.get(BatchTask, run_id)
            assert plan is not None and run is not None
            assert plan.schedule_type == TaskScheduleType.DAILY
            assert plan.status == TaskStatus.SCHEDULED
            assert plan.next_run_at == datetime(2026, 11, 17, 9, 0)
            assert plan.last_run_at == reference
            assert run.schedule_source_id == plan_id
            assert run.schedule_type == TaskScheduleType.IMMEDIATE
            assert run.case_ids == [1]
    finally:
        await _cleanup(plan_id, *run_ids)


@pytest.mark.asyncio
async def test_periodic_plan_skips_when_previous_run_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr("billing_qa.services.engine.schedule.scheduler.start", fake_start)
    reference = datetime(2026, 11, 16, 10, 0)
    code = f"PLAN-BUSY-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        plan = BatchTask(
            code=code,
            name="每天回归（上一轮未结束）",
            status=TaskStatus.SCHEDULED,
            control_state="RUNNING",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.DAILY,
            schedule_time="09:00",
            next_run_at=reference - timedelta(minutes=1),
            schedule_active=True,
        )
        db.add(plan)
        await db.commit()
        await db.refresh(plan)
        busy = clone_for_run(plan, current=reference - timedelta(hours=2))
        busy.status = TaskStatus.RUNNING
        db.add(busy)
        await db.commit()
        plan_id, busy_id = plan.id, busy.id
    try:
        await run_due_tasks(reference)
        assert started == []
        async with SessionLocal() as db:
            plan = await db.get(BatchTask, plan_id)
            assert plan is not None
            assert plan.next_run_at == datetime(2026, 11, 17, 9, 0)
            clones = (
                (
                    await db.execute(
                        select(BatchTask).where(BatchTask.schedule_source_id == plan_id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(clones) == 1
    finally:
        await _cleanup(plan_id, busy_id)


# --------------------------------------------------------------------- 派发并发防护
@pytest.mark.asyncio
async def test_run_due_tasks_skips_dispatch_when_trigger_lock_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """其他实例已持有该计划该触发时刻的锁时，本实例跳过派发，不重复克隆。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr("billing_qa.services.engine.schedule.scheduler.start", fake_start)
    reference = datetime(2026, 11, 16, 10, 0)
    due = reference - timedelta(minutes=1)
    code = f"PLAN-LOCK-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as db:
        plan = BatchTask(
            code=code,
            name="每日回归（锁竞争）",
            status=TaskStatus.SCHEDULED,
            control_state="RUNNING",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.DAILY,
            schedule_time="09:00",
            next_run_at=due,
            schedule_active=True,
        )
        db.add(plan)
        await db.commit()
        plan_id = plan.id
    async with SessionLocal() as db:
        plan = await db.get(BatchTask, plan_id)
        lock_name = _plan_trigger_lock_name(plan)
    token = uuid.uuid4().hex
    try:
        assert await control_store.acquire_lock(lock_name, token, 60.0)
        await run_due_tasks(reference)
        assert started == []
        async with SessionLocal() as db:
            plan = await db.get(BatchTask, plan_id)
            assert plan is not None
            # 未派发：触发时刻未推进，也没有克隆批次
            assert plan.next_run_at == due
            clones = (
                (
                    await db.execute(
                        select(BatchTask.id).where(BatchTask.schedule_source_id == plan_id)
                    )
                )
                .scalars()
                .all()
            )
            assert clones == []

        await control_store.release_lock(lock_name, token)
        await run_due_tasks(reference)
        assert len(started) == 1
        async with SessionLocal() as db:
            plan = await db.get(BatchTask, plan_id)
            assert plan is not None
            assert plan.next_run_at == datetime(2026, 11, 17, 9, 0)
    finally:
        await control_store.release_lock(lock_name, token)
        await _cleanup(plan_id, *started)


# --------------------------------------------------------------------- 孤儿批次恢复
async def _make_periodic_root(*, active: bool, name: str = "每日回归孤儿") -> int:
    async with SessionLocal() as db:
        root = BatchTask(
            code=f"ROOT-{uuid.uuid4().hex[:6]}",
            name=name,
            status=TaskStatus.SCHEDULED,
            control_state="RUNNING",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.DAILY,
            schedule_time="09:00",
            next_run_at=datetime.now() + timedelta(hours=1),
            schedule_active=active,
        )
        db.add(root)
        await db.commit()
        return int(root.id)


@pytest.mark.asyncio
async def test_resume_orphaned_plan_runs_starts_periodic_orphan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """周期计划派发的首批克隆停在 PENDING（进程在派发与启动间退出），恢复扫描拉起。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _make_periodic_root(active=True)
    async with SessionLocal() as db:
        orphan = clone_for_run(
            await db.get(BatchTask, root_id), current=datetime.now()
        )
        orphan.status = TaskStatus.PENDING
        db.add(orphan)
        await db.commit()
        orphan_id = int(orphan.id)
    try:
        await scheduler.resume_orphaned_plan_runs()
        assert orphan_id in started
    finally:
        await _cleanup(root_id, orphan_id)


@pytest.mark.asyncio
async def test_resume_orphaned_plan_runs_aborts_stopped_plan_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连续多轮计划已停止时，派发后未启动的批次不自动拉起，收口为已终止。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    async with SessionLocal() as db:
        root = BatchTask(
            code=f"STOPPED-ROOT-{uuid.uuid4().hex[:6]}",
            name="已停止连续多轮",
            status=TaskStatus.COMPLETED,
            control_state="FINISHED",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.SCHEDULED,
            next_run_at=None,
            schedule_active=False,
            repeat_rounds=3,
            round_index=1,
        )
        db.add(root)
        await db.commit()
        root_id = int(root.id)
        orphan = clone_for_run(root, current=datetime.now())
        orphan.status = TaskStatus.PENDING
        db.add(orphan)
        await db.commit()
        orphan_id = int(orphan.id)
    try:
        await scheduler.resume_orphaned_plan_runs()
        assert orphan_id not in started
        async with SessionLocal() as db:
            orphan = await db.get(BatchTask, orphan_id)
            assert orphan is not None
            assert orphan.status == TaskStatus.ABORTED
    finally:
        await _cleanup(root_id, orphan_id)


@pytest.mark.asyncio
async def test_resume_orphaned_one_shot_plan_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次性定时计划派发后（last_run_at 已写）进程退出，恢复扫描重新拉起。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    async with SessionLocal() as db:
        plan = BatchTask(
            code=f"ONESHOT-{uuid.uuid4().hex[:6]}",
            name="一次性定时孤儿",
            status=TaskStatus.PENDING,
            control_state="RUNNING",
            case_ids=[1],
            total_cases=1,
            schedule_type=TaskScheduleType.SCHEDULED,
            next_run_at=None,
            last_run_at=datetime.now() - timedelta(minutes=1),
            schedule_active=False,
        )
        db.add(plan)
        await db.commit()
        plan_id = plan.id
    try:
        await scheduler.resume_orphaned_plan_runs()
        assert plan_id in started
    finally:
        await _cleanup(plan_id)


@pytest.mark.asyncio
async def test_resume_round_chains_respects_abort_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """待执行轮次带终止意图（控制面 ABORTING）：不拉起，收口为已终止。"""
    started: list[int] = []

    async def fake_start(task_id: int, **_: object) -> bool:
        started.append(task_id)
        return True

    monkeypatch.setattr(scheduler, "start", fake_start)
    root_id = await _complete_root(3, name="连续多轮终止意图")
    child_id: int | None = None
    try:
        async with SessionLocal() as db:
            child = BatchTask(
                code=f"PENDING-ABORT-{uuid.uuid4().hex[:6]}",
                name="连续多轮终止意图 · 第 2/3 轮",
                status=TaskStatus.PENDING,
                control_state="RUNNING",
                case_ids=[1],
                total_cases=1,
                schedule_type=TaskScheduleType.IMMEDIATE,
                schedule_active=False,
                schedule_source_id=root_id,
                repeat_rounds=3,
                round_index=2,
                round_prev_id=root_id,
            )
            db.add(child)
            await db.commit()
            child_id = int(child.id)

        await control_store.set_state(child_id, "ABORTING")
        await scheduler.resume_round_chains()
        assert child_id not in started
        async with SessionLocal() as db:
            child = await db.get(BatchTask, child_id)
            assert child is not None
            assert child.status == TaskStatus.ABORTED
    finally:
        if child_id is not None:
            await control_store.clear(child_id)
        async with SessionLocal() as db:
            await db.execute(
                delete(BatchTask).where(
                    (BatchTask.round_prev_id == root_id) | (BatchTask.id == root_id)
                )
            )
            await db.commit()
