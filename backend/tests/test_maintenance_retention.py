"""数据保留策略与清理服务入口的单元测试。"""

from __future__ import annotations

from datetime import datetime

import pytest

from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.core.exceptions import ConflictError, ValidationError
from agent_eval.services.maintenance.cleanup import (
    ALL_CATEGORIES,
    CleanupService,
    normalize_categories,
)
from agent_eval.services.maintenance.dispatcher import next_cleanup_at
from agent_eval.services.maintenance.retention import RetentionPolicy


def test_retention_policy_accepts_defaults() -> None:
    policy = RetentionPolicy(
        trace_retention_days=14,
        execution_retention_days=30,
        task_retention_days=30,
    )
    reference = datetime(2026, 11, 30, 12, 0, 0)
    assert policy.cutoff(14, reference) > policy.cutoff(30, reference)
    assert policy.cutoff(30, reference) == policy.cutoff(30, reference)


@pytest.mark.parametrize(
    "trace, execution, task",
    [
        (0, 30, 30),
        (14, 7, 30),
        (14, 30, 14),
    ],
)
def test_retention_policy_rejects_invalid_windows(
    trace: int, execution: int, task: int
) -> None:
    with pytest.raises(ValidationError):
        RetentionPolicy(
            trace_retention_days=trace,
            execution_retention_days=execution,
            task_retention_days=task,
        ).validate()


def test_retention_cutoff_uses_explicit_reference() -> None:
    policy = RetentionPolicy(
        trace_retention_days=7,
        execution_retention_days=30,
        task_retention_days=30,
    )
    reference = datetime(2026, 11, 30, 12, 0, 0)
    assert policy.cutoff(7, reference) == datetime(2026, 11, 23, 12, 0, 0)
    assert policy.cutoff(30, reference) == datetime(2026, 10, 31, 12, 0, 0)


def test_next_cleanup_at_rolls_to_next_day(monkeypatch) -> None:
    monkeypatch.setattr(settings, "cleanup_run_at", "03:00")
    assert next_cleanup_at(datetime(2026, 11, 30, 1, 0)) == datetime(
        2026, 11, 30, 3, 0
    )
    assert next_cleanup_at(datetime(2026, 11, 30, 4, 0)) == datetime(
        2026, 12, 1, 3, 0
    )


def test_normalize_categories_accepts_aliases() -> None:
    assert normalize_categories(None) == set(ALL_CATEGORIES)
    assert normalize_categories(["trace"]) == {"trace_compaction"}
    assert normalize_categories(["execution", "task"]) == {
        "execution_delete",
        "task_delete",
    }


def test_normalize_categories_rejects_unknown() -> None:
    with pytest.raises(ValidationError):
        normalize_categories(["unknown"])


async def test_cleanup_run_returns_conflict_when_lock_held(monkeypatch) -> None:
    async def _never_acquire(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(control_store, "acquire_lock", _never_acquire)
    service = CleanupService(
        RetentionPolicy(
            trace_retention_days=14,
            execution_retention_days=30,
            task_retention_days=30,
        )
    )
    with pytest.raises(ConflictError):
        await service.run(dry_run=True)
