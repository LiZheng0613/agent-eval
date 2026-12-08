"""Trace 冷数据落盘引擎与透明读取测试。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import pytest

from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.models.execution import ExecutionRecord, TurnTrace
from agent_eval.services.storage.hydrate import (
    hydrate_execution_detail,
    hydrate_turns,
    load_case_snapshot,
)
from agent_eval.services.storage.trace_store import (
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
    assert data["schema"] == "agent-eval/execution-trace"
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


async def test_discard_turn_payload_removes_own_first_turn_when_no_concurrent_write() -> None:
    """P2 修复：无并发写入时，首轮孤儿文件仍应被正常回滚删除。"""
    ref = trace_store.build_ref(4101, 1)
    marks = await trace_store.turn_file_marks(
        project_id=4101, execution_id=1, trace_ref=ref
    )
    assert marks.main_size is None and marks.main_ident is None
    written = await trace_store.write_turn_payload(
        project_id=4101,
        execution_id=1,
        task_id=None,
        turn_index=1,
        payload={"query": "A"},
        trace_ref=ref,
    )
    await trace_store.discard_turn_payload(
        project_id=4101,
        execution_id=1,
        trace_ref=ref,
        marks=marks,
        written=written,
    )
    assert not (trace_store.root / ref).exists()
    assert await trace_store.read_execution_trace(project_id=4101, ref=ref) is None


async def test_discard_turn_payload_preserves_concurrent_first_turn() -> None:
    """P2 修复：Worker B 在 A 写后追加轮次时，A 的回滚必须跳过，不能删掉 B 的数据。"""
    ref = trace_store.build_ref(4102, 2)
    marks = await trace_store.turn_file_marks(
        project_id=4102, execution_id=2, trace_ref=ref
    )
    assert marks.main_size is None
    written_a = await trace_store.write_turn_payload(
        project_id=4102,
        execution_id=2,
        task_id=None,
        turn_index=1,
        payload={"query": "A"},
        trace_ref=ref,
    )
    await trace_store.write_turn_payload(
        project_id=4102,
        execution_id=2,
        task_id=None,
        turn_index=2,
        payload={"query": "B"},
        trace_ref=ref,
    )
    await trace_store.discard_turn_payload(
        project_id=4102,
        execution_id=2,
        trace_ref=ref,
        marks=marks,
        written=written_a,
    )
    data = await trace_store.read_execution_trace(project_id=4102, ref=ref)
    assert data is not None
    assert data["turns"]["2"]["query"] == "B"


async def test_discard_turn_payload_truncates_own_journal_only() -> None:
    """P2 修复：追加 journal 的回滚按写后身份判断，正常路径仍截回写前水位。"""
    ref = trace_store.build_ref(4103, 3)
    await trace_store.write_turn_payload(
        project_id=4103,
        execution_id=3,
        task_id=None,
        turn_index=1,
        payload={"query": "base"},
        trace_ref=ref,
    )
    marks = await trace_store.turn_file_marks(
        project_id=4103, execution_id=3, trace_ref=ref
    )
    assert marks.main_ident is not None and marks.journal_ident is None
    written = await trace_store.write_turn_payload(
        project_id=4103,
        execution_id=3,
        task_id=None,
        turn_index=2,
        payload={"query": "discarded"},
        trace_ref=ref,
    )
    await trace_store.discard_turn_payload(
        project_id=4103,
        execution_id=3,
        trace_ref=ref,
        marks=marks,
        written=written,
    )
    data = await trace_store.read_execution_trace(project_id=4103, ref=ref)
    assert data is not None
    assert set(data["turns"]) == {"1"}


async def test_discard_turn_payload_skips_when_concurrent_journal_append() -> None:
    """P2 修复：A 追加 journal 后 B 又追加，A 的回滚跳过截断，B 的轮次保留。"""
    ref = trace_store.build_ref(4104, 4)
    await trace_store.write_turn_payload(
        project_id=4104,
        execution_id=4,
        task_id=None,
        turn_index=1,
        payload={"query": "base"},
        trace_ref=ref,
    )
    marks = await trace_store.turn_file_marks(
        project_id=4104, execution_id=4, trace_ref=ref
    )
    written_a = await trace_store.write_turn_payload(
        project_id=4104,
        execution_id=4,
        task_id=None,
        turn_index=2,
        payload={"query": "A"},
        trace_ref=ref,
    )
    await trace_store.write_turn_payload(
        project_id=4104,
        execution_id=4,
        task_id=None,
        turn_index=3,
        payload={"query": "B"},
        trace_ref=ref,
    )
    await trace_store.discard_turn_payload(
        project_id=4104,
        execution_id=4,
        trace_ref=ref,
        marks=marks,
        written=written_a,
    )
    data = await trace_store.read_execution_trace(project_id=4104, ref=ref)
    assert data is not None
    # 无法只截掉 A 的帧而保留 B 的帧：保守跳过回滚，B 的最后状态必须保留。
    assert set(data["turns"]) == {"1", "2", "3"}
    assert data["turns"]["3"]["query"] == "B"
