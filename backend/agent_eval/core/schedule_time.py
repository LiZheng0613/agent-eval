"""定时执行的时间计算（服务器本地时间，naive datetime）。

批量任务支持四种执行方式：

- ``IMMEDIATE``：立即执行
- ``SCHEDULED``：指定时间执行一次
- ``DAILY``：每天固定时刻执行
- ``WEEKLY``：每周固定几天、固定时刻执行（1=周一 … 7=周日）

所有时间都按服务器本地时间解释，与 ``agent_eval.db.base.now`` 保持一致。
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
#: IANA 时区名校验（宽松：Region/City 或 UTC）
_TZ_PATTERN = re.compile(r"^[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+){0,3}$")


def normalize_local(value: datetime | None) -> datetime | None:
    """把带时区的时间转为服务器本地时间的 naive datetime。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone().replace(tzinfo=None)


def resolve_timezone(name: str | None) -> ZoneInfo | None:
    """解析 IANA 时区名；为空返回 None（按服务器本地时间），非法抛 ``ValueError``。"""
    text = (name or "").strip()
    if not text:
        return None
    if not _TZ_PATTERN.match(text):
        raise ValueError(f"时区格式不合法: {name!r}，需为 IANA 时区名（如 Asia/Shanghai）")
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"不支持的时区: {name!r}") from exc


def parse_time_text(value: str) -> time:
    """解析 ``HH:MM``，格式非法时抛 ``ValueError``。"""
    match = TIME_PATTERN.match((value or "").strip())
    if match is None:
        raise ValueError("时刻格式需为 HH:MM（24 小时制）")
    return time(int(match.group(1)), int(match.group(2)))


def normalize_weekdays(value: list[int] | None) -> list[int]:
    """去重并升序排列星期（1=周一 … 7=周日）。"""
    days = sorted({int(item) for item in (value or [])})
    if not days:
        raise ValueError("每周执行至少需要选择一个星期")
    invalid = [item for item in days if item < 1 or item > 7]
    if invalid:
        raise ValueError("星期取值为 1~7（1=周一 … 7=周日）")
    return days


def compute_next_run(
    *,
    schedule_type: str,
    schedule_time: str,
    weekdays: list[int] | None = None,
    base: datetime | None = None,
    timezone: str | ZoneInfo | None = None,
) -> datetime:
    """计算严格晚于 ``base`` 的下一次触发时间（返回服务器本地 naive datetime）。

    ``timezone`` 指定 ``schedule_time`` 所在的 IANA 时区（P2-18）：先在该时区的
    墙钟下计算候选时刻，再换算回服务器本地时间；为空时按服务器本地时间解释。
    """
    current_local = base or datetime.now()
    at = parse_time_text(schedule_time)
    tz = timezone if isinstance(timezone, ZoneInfo) else resolve_timezone(timezone)

    def _to_local(wall_clock: datetime) -> datetime:
        if tz is None:
            return wall_clock
        if wall_clock.tzinfo is None:
            wall_clock = wall_clock.replace(tzinfo=tz)
        return wall_clock.astimezone().replace(tzinfo=None)

    # D1-01：必须用真实瞬时比较——先把服务器本地墙钟按本机时区锚定，再换算到目标时区；
    # 直接 replace(tzinfo=tz) 会把「服务器 07:00」误标为「东京 07:00」，导致 next_run_at
    # 落到过去（重复触发）或跳过一次触发。
    current = current_local.astimezone().astimezone(tz) if tz is not None else current_local

    if schedule_type == "DAILY":
        candidate = datetime.combine(current.date(), at, tzinfo=tz)
        if candidate <= current:
            candidate = (candidate + timedelta(days=1)).replace(tzinfo=tz)
        return _to_local(candidate)

    if schedule_type == "WEEKLY":
        days = normalize_weekdays(weekdays)
        for offset in range(0, 8):
            day = current.date() + timedelta(days=offset)
            # Python 的 isoweekday() 天然是 1=周一 … 7=周日
            if day.isoweekday() not in days:
                continue
            candidate = datetime.combine(day, at, tzinfo=tz)
            if candidate > current:
                return _to_local(candidate)
        # 理论上不会走到这里，留给极端边界兜底
        return _to_local(datetime.combine(current.date() + timedelta(days=7), at, tzinfo=tz))

    raise ValueError(f"不支持的周期执行方式: {schedule_type}")
