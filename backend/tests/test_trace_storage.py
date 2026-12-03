"""Trace 冷数据落盘引擎与透明读取测试。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import pytest

from billing_qa.core.config import settings
from billing_qa.core.context import project_context
from billing_qa.models.execution import ExecutionRecord, TurnTrace
from billing_qa.services.storage.hydrate import (
    hydrate_execution_detail,
    hydrate_turns,
    load_case_snapshot,
)
from billing_qa.services.storage.trace_store import (
    HEAVY_TRACE_FIELDS,
    TraceStorageError,
    trace_store,
)

pytestmark = pytest.mark.asyncio


def _payload() -> dict[str, object]:
    return {
        "request_payload": {"body": {"query": "本月账单"}},
        "response_raw": {"body": {"answer": "合计 100 元"}},
        "raw_db_data": {"rows": [1, 2]},
        "tool_calls": [{"kind": "SQL"}],
        "evidence": [{"fact": "amount", "value": 100}],
        "rendered_prompt": "prompt",
        "simulator_thought": "thought",
        "hidden_context_released": [{"key": "amount"}],
        "generated_sql": "SELECT 100",
        "api_params": {"user_id": "1"},
    }


async def test_write_read_zstd_roundtrip_and_path_contract() -> None:
    ref = await trace_store.write_turn_payload(
        project_id=7,
        execution_id=99,
        task_id=5,
        turn_index=1,
        payload=_payload(),
    )
    assert ref.ref.startswith("p_7/")
    assert ref.ref.endswith("t_5/exec_99.json.zst")
    assert ref.size_bytes > 0
    assert ref.ref.count("/") == 3

    data = await trace_store.read_execution_trace(project_id=7, ref=ref.ref)
    assert data is not None
    assert data["schema"] == "billing-qa/execution-trace"
    assert data["project_id"] == 7
    assert data["turns"]["1"]["generated_sql"] == "SELECT 100"
    assert data["turns"]["1"]["request_payload"]["body"]["query"] == "本月账单"


async def test_append_turns_merges_instead_of_overwrite() -> None:
    ref = await trace_store.write_turn_payload(
        project_id=1,
        execution_id=1,
        task_id=None,
        turn_index=1,
        payload={"query": "第一轮"},
    )
    ref2 = await trace_store.write_turn_payload(
        project_id=1,
        execution_id=1,
        task_id=None,
        turn_index=2,
        payload={"query": "第二轮"},
        trace_ref=ref.ref,
    )
    assert ref2.ref == ref.ref
    data = await trace_store.read_execution_trace(project_id=1, ref=ref.ref)
    assert data is not None
    assert set(data["turns"]) == {"1", "2"}
    assert data["turns"]["2"]["query"] == "第二轮"


async def test_path_traversal_and_project_prefix_are_rejected() -> None:
    with pytest.raises(TraceStorageError):
        await trace_store.read_execution_trace(
            project_id=1, ref="../../etc/passwd.json.zst"
        )
    with pytest.raises(TraceStorageError):
        await trace_store.read_execution_trace(
            project_id=1, ref="p_2/2026-12/t_1/exec_1.json.zst"
        )
    with pytest.raises(TraceStorageError):
        await trace_store.read_execution_trace(
            project_id=1, ref="/abs/p_1/2026-12/t_1/exec_1.json.zst"
        )


async def test_delete_expired_removes_files_and_empty_dirs() -> None:
    ref = await trace_store.write_turn_payload(
        project_id=11,
        execution_id=1,
        task_id=2,
        turn_index=1,
        payload={"query": "old"},
    )
    path = trace_store.root / ref.ref
    old = (datetime.now() - timedelta(days=40)).timestamp()
    os.utime(path, (old, old))
    assert await trace_store.count_expired(
        project_id=11, cutoff=datetime.now() - timedelta(days=14)
    ) == 1
    removed = await trace_store.delete_expired(
        project_id=11, cutoff=datetime.now() - timedelta(days=14)
    )
    assert removed == 1
    assert not path.exists()
    assert not (trace_store.root / "p_11").exists()


async def test_hydrate_turns_and_snapshot_from_blob() -> None:
    ref = await trace_store.write_turn_payload(
        project_id=3,
        execution_id=8,
        task_id=4,
        turn_index=1,
        payload=_payload(),
    )
    turn = TurnTrace(
        project_id=3,
        execution_id=8,
        turn_index=1,
        query="q",
        trace_blob_ref=ref.ref,
    )
    for field in HEAVY_TRACE_FIELDS:
        assert getattr(turn, field) is None
    assert await hydrate_turns([turn]) == 1
    assert turn.generated_sql == "SELECT 100"
    assert turn.request_payload["body"]["query"] == "本月账单"

    await trace_store.append_or_save_execution_trace(
        project_id=3,
        execution_id=8,
        task_id=4,
        trace_ref=ref.ref,
        payload={"case_snapshot": {"code": "CASE-1"}},
    )
    record = ExecutionRecord(
        project_id=3,
        trace_uid="trace-8",
        case_id=1,
        case_version=1,
        case_snapshot=None,
        trace_blob_ref=ref.ref,
        status="PASS",
        started_at=datetime.now(),
    )
    snapshot = await load_case_snapshot(None, record)  # type: ignore[arg-type]
    assert snapshot["code"] == "CASE-1"


async def test_hydrate_keeps_legacy_inline_fields() -> None:
    turn = TurnTrace(
        project_id=3,
        execution_id=9,
        turn_index=1,
        query="q",
        request_payload={"legacy": True},
        trace_blob_ref=None,
    )
    assert await hydrate_turns([turn]) == 0
    assert turn.request_payload == {"legacy": True}


async def test_hydrate_restores_full_final_answer() -> None:
    full_answer = "长答案" * 800
    ref = await trace_store.write_turn_payload(
        project_id=3,
        execution_id=10,
        task_id=None,
        turn_index=1,
        payload={"final_answer": full_answer, "generated_sql": "SELECT 1"},
    )
    turn = TurnTrace(
        project_id=3,
        execution_id=10,
        turn_index=1,
        query="q",
        final_answer=full_answer[:1000],
        trace_blob_ref=ref.ref,
    )
    assert await hydrate_turns([turn]) == 1
    assert turn.final_answer == full_answer
    assert len(turn.final_answer) > 1000


async def test_trace_storage_uses_settings_root() -> None:
    assert str(trace_store.root) == str(settings.trace_storage_dir)


async def test_team_physical_partition_and_cross_team_read_rejected() -> None:
    dev_ref = await trace_store.write_turn_payload(
        project_id=1001,
        execution_id=1,
        task_id=1,
        turn_index=1,
        payload={"query": "dev"},
        domain_code="ask-bill",
        stage="DEV",
    )
    qa_ref = await trace_store.write_turn_payload(
        project_id=1002,
        execution_id=2,
        task_id=2,
        turn_index=1,
        payload={"query": "qa"},
        domain_code="ask-bill",
        stage="QA",
    )
    assert dev_ref.ref.startswith("ask-bill/dev/p_1001/")
    assert qa_ref.ref.startswith("ask-bill/qa/p_1002/")

    with pytest.raises(TraceStorageError):
        await trace_store.read_execution_trace(
            project_id=1002,
            ref=dev_ref.ref,
            domain_code="ask-bill",
            stage="QA",
        )
    with pytest.raises(TraceStorageError):
        await trace_store.read_execution_trace(
            project_id=1001,
            ref=dev_ref.ref,
            domain_code="ask-bill",
            stage="QA",
        )


async def test_legacy_ref_remains_readable_under_team_context() -> None:
    legacy = await trace_store.write_turn_payload(
        project_id=1003,
        execution_id=3,
        task_id=None,
        turn_index=1,
        payload={"query": "legacy"},
    )
    assert legacy.ref.startswith("p_1003/")
    data = await trace_store.read_execution_trace(
        project_id=1003,
        ref=legacy.ref,
        domain_code="ask-plan",
        stage="DEV",
    )
    assert data is not None
    assert data["turns"]["1"]["query"] == "legacy"


async def test_team_ttl_cleanup_does_not_touch_sibling_stage() -> None:
    dev_ref = await trace_store.write_turn_payload(
        project_id=2001,
        execution_id=1,
        task_id=1,
        turn_index=1,
        payload={"query": "dev-old"},
        domain_code="ask-bill",
        stage="DEV",
    )
    qa_ref = await trace_store.write_turn_payload(
        project_id=2002,
        execution_id=2,
        task_id=2,
        turn_index=1,
        payload={"query": "qa-old"},
        domain_code="ask-bill",
        stage="QA",
    )
    old = (datetime.now() - timedelta(days=15)).timestamp()
    dev_path = trace_store.root / dev_ref.ref
    qa_path = trace_store.root / qa_ref.ref
    os.utime(dev_path, (old, old))
    os.utime(qa_path, (old, old))

    removed = await trace_store.delete_expired(
        project_id=2001,
        cutoff=datetime.now() - timedelta(days=14),
        domain_code="ask-bill",
        stage="DEV",
    )
    assert removed == 1
    assert not dev_path.exists()
    assert qa_path.exists()


async def test_expired_trace_degrades_without_error() -> None:
    ref = await trace_store.write_turn_payload(
        project_id=3001,
        execution_id=4,
        task_id=None,
        turn_index=1,
        payload={"query": "expired"},
        domain_code="ask-bill",
        stage="DEV",
    )
    path = trace_store.root / ref.ref
    path.unlink()
    record = ExecutionRecord(
        project_id=3001,
        trace_uid="trace-expired",
        case_id=None,
        case_version=None,
        case_snapshot=None,
        trace_blob_ref=ref.ref,
        status="PASS",
        total_score=88.0,
        started_at=datetime.now(),
    )
    with project_context(
        3001, "DEV", domain_id=1, domain_code="ask-bill"
    ):
        await hydrate_execution_detail(None, record)  # type: ignore[arg-type]
    assert record.trace_expired is True
    assert record.status == "PASS"
    assert record.total_score == 88.0
