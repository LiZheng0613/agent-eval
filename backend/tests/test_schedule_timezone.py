"""P2-18：定时计划时区支持（IANA 时区 / ISO-8601 带偏移归一化）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from agent_eval.core.schedule_time import (
    compute_next_run,
    normalize_local,
    resolve_timezone,
)
from agent_eval.schemas.task import TaskCreate, TaskScheduleUpdate

pytestmark = pytest.mark.asyncio


def test_same_instant_with_different_offsets_normalizes_identically() -> None:
    a = normalize_local(datetime.fromisoformat("2026-12-05T02:00:00+00:00"))
    b = normalize_local(datetime.fromisoformat("2026-12-05T10:00:00+08:00"))
    c = normalize_local(datetime.fromisoformat("2026-12-04T21:00:00-05:00"))
    assert a == b == c
    assert a.tzinfo is None


def test_compute_next_run_respects_timezone() -> None:
    base_local = datetime(2026, 12, 4, 12, 0, 0)  # 服务器本地 12:00
    server_tz = base_local.astimezone().tzinfo
    base_instant = base_local.replace(tzinfo=server_tz)
    results = {
        name: compute_next_run(
            schedule_type="DAILY", schedule_time="09:00", base=base_local, timezone=name
        )
        for name in ("Asia/Shanghai", "Asia/Tokyo", "UTC")
    }
    # D1-01：期望值按真实瞬时独立推导——目标时区当天 09:00 若不晚于 base 则顺延次日。
    # （旧断言 utc - shanghai == 8h 把「UTC 09:00 尚在未来却顺延到次日」固化成了预期。）
    for name, value in results.items():
        expected = datetime(2026, 12, 4, 9, 0, tzinfo=ZoneInfo(name))
        if expected <= base_instant:
            expected += timedelta(days=1)
        assert value == expected.astimezone(server_tz).replace(tzinfo=None), name
        assert value.tzinfo is None
    # 同一墙钟 09:00 在不同时区对应不同瞬间：东京比上海早 1 小时
    assert (
        results["Asia/Shanghai"].replace(tzinfo=server_tz)
        - results["Asia/Tokyo"].replace(tzinfo=server_tz)
        == timedelta(hours=1)
    )
    assert len(set(results.values())) == 3


def test_compute_next_run_without_timezone_uses_server_local() -> None:
    base_local = datetime(2026, 12, 4, 12, 0, 0)
    plain = compute_next_run(schedule_type="DAILY", schedule_time="09:00", base=base_local)
    assert plain == datetime(2026, 12, 5, 9, 0, 0)


def test_compute_next_run_weekly_with_timezone() -> None:
    base_local = datetime(2026, 12, 4, 12, 0, 0)  # 周五
    local_zone = datetime.now().astimezone().tzinfo
    expected_in_tz = datetime(2026, 12, 7, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))  # 下周一 09:00
    value = compute_next_run(
        schedule_type="WEEKLY",
        schedule_time="09:00",
        weekdays=[1],
        base=base_local,
        timezone="Asia/Shanghai",
    )
    assert value == expected_in_tz.astimezone(local_zone).replace(tzinfo=None)


def test_resolve_timezone_rejects_invalid_names() -> None:
    assert resolve_timezone(None) is None
    assert resolve_timezone("  ") is None
    assert str(resolve_timezone("Asia/Shanghai")) == "Asia/Shanghai"
    with pytest.raises(ValueError):
        resolve_timezone("Mars/Olympus_Mons")
    with pytest.raises(ValueError):
        resolve_timezone("not a tz")


def test_task_create_accepts_timezone_and_iso_offset() -> None:
    created = TaskCreate(
        name="tz",
        schedule_type="DAILY",
        schedule_time="09:00",
        schedule_timezone="Asia/Shanghai",
    )
    assert created.schedule_timezone == "Asia/Shanghai"
    with pytest.raises(ValidationError):
        TaskCreate(name="tz", schedule_type="DAILY", schedule_time="09:00", schedule_timezone="Nope/Nope")
    # 一次性定时：ISO-8601 带偏移被归一化为服务器本地 naive，且清空时区
    future = datetime.now(UTC) + timedelta(days=2)
    one_shot = TaskCreate(
        name="once",
        schedule_type="SCHEDULED",
        scheduled_at=future.isoformat(),
        schedule_timezone="Asia/Shanghai",
    )
    assert one_shot.scheduled_at.tzinfo is None
    assert one_shot.scheduled_at == future.astimezone().replace(tzinfo=None)
    assert one_shot.schedule_timezone is None
    update = TaskScheduleUpdate(schedule_timezone="Europe/Berlin")
    assert update.schedule_timezone == "Europe/Berlin"
    with pytest.raises(ValidationError):
        TaskScheduleUpdate(schedule_timezone="Bad/Zone")
