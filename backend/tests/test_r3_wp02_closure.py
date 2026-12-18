"""R3-WP02 回归：判分否定、SSE 大整数、大报文聚合、路径凭据与 ABORTING/重跑并发。"""

from __future__ import annotations

import time
import uuid
from typing import ClassVar

import pytest
from sqlalchemy import delete, select
from test_r2_wp03_backend_closure import _reason_snapshot

from agent_eval.api.v1.environments import _has_path_credentials
from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.core.secret_masker import is_sensitive_key
from agent_eval.db.session import open_bypass_session
from agent_eval.models.enums import ControlState, TaskStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.schemas.case import FactAtom
from agent_eval.services.adapter import extractor as extractor_module
from agent_eval.services.adapter.extraction import ExtractionContext
from agent_eval.services.adapter.sse import consume_sse
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.matchers import match_banned
from agent_eval.services.grading.normalize import contains_any_unnegated

pytestmark = [pytest.mark.asyncio]


class _SseResponse:
    status_code = 200
    headers: ClassVar[dict[str, str]] = {"content-type": "text/event-stream"}

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def aiter_bytes(self):  # type: ignore[no-untyped-def]
        async def _gen():
            for chunk in self._chunks:
                yield chunk

        return _gen()


# --------------------------------------------------------------------------- #
# R3-A09：否定守卫紧邻前缀 + MustNot 安全闸门
# --------------------------------------------------------------------------- #
async def test_r3_a09_negation_guard_no_false_negation_and_blocks_mustnot() -> None:
    assert contains_any_unnegated("268.5 元（不含税）", ["含税"]) is None
    assert contains_any_unnegated("268.5 元（含税）", ["含税"]) == "含税"
    assert contains_any_unnegated("非会员价，含税", ["含税"]) == "含税"
    assert contains_any_unnegated("无优惠，含税", ["含税"]) == "含税"
    assert contains_any_unnegated("不是不含税，实际含税", ["含税"]) == "含税"
    assert contains_any_unnegated("按当前账期口径，账单总额是 268.5 元（非会员价，含税）。", ["含税"]) == "含税"

    banned = FactAtom(id="banned.tax", kind="set", values=["含税"], aliases=[], value_aliases=[])
    assert match_banned(banned, "账单总额 268.5 元，非会员价含税。") == "含税"
    assert match_banned(banned, "含税") == "含税"
    assert match_banned(banned, "账单总额 268.5 元（不含税）。") is None

    for answer in (
        "按当前账期口径，账单总额是 268.5 元（非会员价，含税）。",
        "按当前账期口径，账单总额是 268.5 元（无优惠，含税）。",
    ):
        result = await grade_answer(
            snapshot=_reason_snapshot(),
            turn_records=[{"query": "账单多少？", "final_answer": answer}],
        )
        assert result.passed is True, (answer, result.to_dict())
        assert result.gates["facts"] is True
    negative = await grade_answer(
        snapshot=_reason_snapshot(),
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "按当前账期口径，账单总额是 268.5 元（不含税）。",
            }
        ],
    )
    assert negative.passed is False and negative.gates["facts"] is False


# --------------------------------------------------------------------------- #
# R3-A10：SSE 超大整数非法帧不得抛裸 ValueError
# --------------------------------------------------------------------------- #
async def test_r3_a10_sse_huge_integer_frame_is_malformed() -> None:
    payload = ('data: {"n":' + "9" * 5000 + "}\n\n").encode()
    result = await consume_sse(_SseResponse([payload]), time.perf_counter())
    assert result.malformed_frames == 1
    assert result.content == ""

    # 多 data 行中夹杂超大整数同样整事件标 malformed
    lines = ('data: {"ok":1}\ndata: {"n":' + "9" * 5000 + "}\n\n").encode()
    multi = await consume_sse(_SseResponse([lines]), time.perf_counter())
    assert multi.malformed_frames == 1


# --------------------------------------------------------------------------- #
# R3-A11：非 SSE 大报文 aggregate 规则显式拒绝并写错误 Trace
# --------------------------------------------------------------------------- #
AGGREGATE_SPEC = {
    "rules": [
        {
            "id": "stream-answer",
            "path": "$._frames[*].data",
            "aggregate": {
                "modes": [
                    {
                        "when": {"path": "$.event", "in": ["answer"]},
                        "op": "append",
                        "value": ["$.content"],
                    }
                ],
                "separator": "",
            },
        }
    ],
    "fallback_content": False,
}


async def test_r3_a11_non_streaming_large_aggregate_rejected_with_trace() -> None:
    huge = ExtractionContext(
        payload={
            "data": {"answer": "hidden"},
            "pad": "p" * (extractor_module.EXTRACT_MAX_DOCUMENT_BYTES + 1024),
        },
        content="text",
    )
    answer, _fields, trace = await extractor_module.extract_response(
        huge, {"final_answer": AGGREGATE_SPEC}
    )
    assert answer is None
    assert trace["final_answer"]["error"] == extractor_module.LARGE_EXTRACT_ERROR

    # 流式上下文（pre_aggregated 缺失为空）保持不拒绝、不报错
    streaming = ExtractionContext(
        payload={
            "data": {"answer": "hidden"},
            "pad": "p" * (extractor_module.EXTRACT_MAX_DOCUMENT_BYTES + 1024),
        },
        content="text",
        streaming=True,
    )
    # A3-01：流式上下文 pre_aggregated 缺失时保持不拒绝、不报错；legacy_fallback
    # 默认 false 且 fallback_content=false，因此不得回退到历史 FALLBACK_ANSWER_PATHS。
    s_answer, _s_fields, s_trace = await extractor_module.extract_response(
        streaming, {"final_answer": AGGREGATE_SPEC}
    )
    assert s_answer is None
    assert s_trace.get("final_answer", {}).get("error") != extractor_module.LARGE_EXTRACT_ERROR


# --------------------------------------------------------------------------- #
# R3-A12：路径凭据守卫简写键 / 矩阵参数 / 模板路径
# --------------------------------------------------------------------------- #
def test_r3_a12_path_guard_matrix_keys_and_template_paths() -> None:
    assert _has_path_credentials("/chat?key=SECRET") is True
    assert _has_path_credentials("/chat?sig=SECRET") is True
    assert _has_path_credentials("/chat?signature=SECRET") is True
    assert _has_path_credentials("/chat;api_key=SECRET") is True
    assert _has_path_credentials("/chat;key=SECRET") is True
    assert _has_path_credentials("/auth/{{auth_token}}") is True
    assert _has_path_credentials("/auth/***") is True
    assert _has_path_credentials("/v1/chat?userid=u_alice") is False
    assert _has_path_credentials("/chat?page=1") is False
    assert is_sensitive_key("key") is True
    assert is_sensitive_key("sig") is True
    assert is_sensitive_key("signature") is True
    assert is_sensitive_key("access_token") is True
    assert is_sensitive_key("monkey_business") is False


# --------------------------------------------------------------------------- #
# R3-A13：ABORTING 拒绝 resume/retry；ABORTED 恢复并同步控制面
# --------------------------------------------------------------------------- #
async def test_r3_a13_aborting_rejects_resume_and_transitions_control_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    stamp = uuid.uuid4().hex[:8]
    task_id: int | None = None
    case_id: int | None = None
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            case = TestCase(
                project_id=int(project.id),
                code=f"R3A13-{stamp}",
                name="R3A13 用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=int(project.id),
                code=f"R3A13-T-{stamp}",
                name="R3A13 任务",
                status=TaskStatus.ABORTED.value,
                control_state=ControlState.ABORTED.value,
                case_ids=[case_id],
                total_cases=1,
                concurrency=5,
                retry_on_error=True,
                max_error_retries=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            await db.commit()

        await control_store.set_state(task_id, ControlState.ABORTING.value)
        assert await queue_module.request_task_start(task_id, resume=True) is False
        async with open_bypass_session() as db:
            queued = int(
                await db.scalar(
                    select(ExecutionRecord.id).where(
                        ExecutionRecord.task_id == task_id,
                        ExecutionRecord.status == "QUEUED",
                    )
                )
                is not None
            )
            assert queued == 0

        await control_store.set_state(task_id, ControlState.ABORTED.value)
        assert await queue_module.request_task_start(task_id, resume=True) is True
        assert await control_store.get_state(task_id) == ControlState.RUNNING.value
        async with open_bypass_session() as db:
            rows = (
                await db.execute(
                    select(ExecutionRecord.status).where(
                        ExecutionRecord.task_id == task_id
                    )
                )
            ).scalars().all()
            assert "QUEUED" in list(rows)
            task_row = await db.get(BatchTask, task_id)
            assert task_row is not None and task_row.status == TaskStatus.RUNNING.value
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
            async with open_bypass_session() as db:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
                )
                await db.execute(
                    delete(CaseRetryRequest).where(CaseRetryRequest.task_id == task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
                await db.commit()
        if case_id is not None:
            async with open_bypass_session() as db:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()
