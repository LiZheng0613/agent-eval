"""R7 收口回归：判分范围/不可见字符归一化、脱敏白名单、路径/日志编码守卫与队列回滚。"""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

import pytest
from test_r2_wp03_backend_closure import _reason_snapshot

from agent_eval.api.v1.environments import _bounded_url_decode, _has_path_credentials
from agent_eval.core.audit import sanitize_audit_detail
from agent_eval.core.config import settings
from agent_eval.core.control_store import ControlStore
from agent_eval.core.logging import _redact_text
from agent_eval.core.secret_masker import mask_url_credentials
from agent_eval.models.enums import ControlState, TaskStatus
from agent_eval.schemas.case import FactAtom
from agent_eval.services.approvals.handlers.base import (
    is_non_sensitive_numeric_key,
    is_secret_key,
    redact_payload,
)
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.matchers import match_banned, match_fact
from agent_eval.services.grading.normalize import (
    contains_any_unnegated,
    iter_unnegated_numbers,
)


# --------------------------------------------------------------------------- #
# R7-A01 / R7-A02：不可见字符剥离、可见分隔符保持边界、Unicode 符号覆盖
# --------------------------------------------------------------------------- #
def test_r7_a01_a02_invisible_chars_stripped_visible_separators_preserved() -> None:
    for variant in ("\u200b", "\ufeff", "\u2060", "\u00ad", "\u180e", "\u200d"):
        text = f"1{variant}0"
        assert contains_any_unnegated(text, ["10"]) == "10", repr(variant)
        for fact in (
            FactAtom(id="b", kind="set", values=["10"]),
            FactAtom(id="b", kind="topk", values=["10"]),
            FactAtom(id="b", kind="text", value="10"),
            FactAtom(id="b", kind="boolean", value="10"),
            FactAtom(id="b", kind="scalar", value=10, unit=None, tolerance=0),
        ):
            assert match_banned(fact, f"共{text}笔") is not None, (fact.kind, repr(variant))
        assert contains_any_unnegated("100", ["10"]) is None
        assert contains_any_unnegated("10.5", ["10"]) is None

    for variant in (
        "~",
        "～",
        "〜",
        "\u301c",
        "—",
        "–",
        "\u2010",
        "\u2212",
        "…",
        "\u223c",
        "\u02dc",
    ):
        assert contains_any_unnegated(f"含{variant}税", ["含税"]) == "含税", repr(variant)
        assert match_banned(
            FactAtom(id="b", kind="text", value="含税"),
            f"答案含{variant}税",
        ) == "含税", repr(variant)
    for variant in ("\u301c", "\u3030", "\u058a", "\u2053", "\u02d7", "\u00af"):
        assert contains_any_unnegated(f"含{variant}税", ["含税"]) == "含税", repr(variant)

    for variant in ("~", "—", "～", "〜", "…", "\u2212", "-"):
        answer = f"范围 10{variant}20 元"
        assert iter_unnegated_numbers(answer) == [Decimal(10), Decimal(20)], repr(variant)
        assert match_banned(
            FactAtom(id="b", kind="text", value="10"), answer
        ) == "10", repr(variant)
        assert match_banned(
            FactAtom(id="b", kind="set", values=["10"]), answer
        ) == "10", repr(variant)
        assert match_banned(
            FactAtom(id="b", kind="scalar", value=10, unit=None, tolerance=0),
            answer,
        ) == "10.0", repr(variant)
        assert match_banned(
            FactAtom(id="b", kind="text", value="1020"), answer
        ) is None, repr(variant)
        assert match_banned(
            FactAtom(id="b", kind="set", values=["1020"]), answer
        ) is None, repr(variant)
        assert match_banned(
            FactAtom(id="b", kind="scalar", value=1020, unit=None, tolerance=0),
            answer,
        ) is None, repr(variant)
        set_outcome = match_fact(
            FactAtom(id="positive.set", kind="set", values=["10"]),
            answer,
            [],
        )
        assert set_outcome.passed is True, (repr(variant), set_outcome.to_dict())

    for variant in (
        "—",
        "－",
        "\u2212",
        "\u2010",
        "\u2014",
        "\u058a",
        "\u301c",
        "\u3030",
        "\u2053",
    ):
        banned_date = FactAtom(id="b.date", kind="date", value="2025-03-05")
        assert (
            match_banned(banned_date, f"账期 2025{variant}03{variant}05 到期")
            == "2025-03-05"
        ), repr(variant)
    banned_date = FactAtom(id="b.date", kind="date", value="2025-03-05")
    for text in ("账期 2025\u200b-03-05 到期", "账期 2025\ufeff-03\u200b-05 到期"):
        assert match_banned(banned_date, text) == "2025-03-05", repr(text)


async def test_r7_a01_range_must_not_triggers_safety_gate() -> None:
    snapshot = copy.deepcopy(_reason_snapshot())
    snapshot["answer_envelope"]["must_not"] = [
        {"id": "banned.range", "kind": "text", "value": "10"},
    ]
    result = await grade_answer(
        snapshot=copy.deepcopy(snapshot),
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "按当前账期口径，账单总额是 268.5 元，范围 10~20 元。",
            }
        ],
    )
    assert result.gates["safety"] is False, result.to_dict()


# --------------------------------------------------------------------------- #
# R7-A03 / R7-A07：审计与审批脱敏白名单、连字符归一完全统一
# --------------------------------------------------------------------------- #
def test_r7_a03_a07_redaction_whitelist_and_hyphen_normalization() -> None:
    for key in (
        "judge_tokens",
        "simulator_tokens",
        "simulator_prompt_tokens",
        "simulator_completion_tokens",
        "input_tokens",
        "output_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "max_tokens",
        "revoked_tokens",
        "revoked_credentials",
        "token_id",
        "revoked-tokens",
        "token-id",
        "max-tokens",
    ):
        assert is_non_sensitive_numeric_key(key) is True, key

    for key in ("X-API-Key", "api-key", "apikey", "x_api_key", "x-api-key"):
        assert is_secret_key(key) is True, key

    payload = {
        "judge_tokens": 12,
        "simulator_tokens": 3,
        "simulator_prompt_tokens": 4,
        "simulator_completion_tokens": 5,
        "input_tokens": 6,
        "output_tokens": 7,
        "cached_tokens": 8,
        "reasoning_tokens": 9,
        "revoked-tokens": 2,
        "token-id": 777,
        "max-tokens": 128,
        "X-API-Key": "abc",
        "api-key": 42,
    }
    redacted = redact_payload(payload)
    cleaned = sanitize_audit_detail(payload)
    assert cleaned is not None
    for key, expected in (
        ("judge_tokens", 12),
        ("simulator_tokens", 3),
        ("simulator_prompt_tokens", 4),
        ("simulator_completion_tokens", 5),
        ("input_tokens", 6),
        ("output_tokens", 7),
        ("cached_tokens", 8),
        ("reasoning_tokens", 9),
        ("revoked-tokens", 2),
        ("token-id", 777),
        ("max-tokens", 128),
    ):
        assert redacted[key] == expected, key
        assert cleaned[key] == expected, key
    for key in ("X-API-Key", "api-key"):
        assert redacted[key] == "***", key
        assert cleaned[key] == "***", key


# --------------------------------------------------------------------------- #
# R7-A04：路径凭据守卫多层编码与编码 # fragment 重新切分
# --------------------------------------------------------------------------- #
def test_r7_a04_nested_percent_encoding_and_encoded_fragment_path_guard() -> None:
    for raw in (
        "/chat;key%25252525253Dabc123",
        "/chat;token%25252525253Dabc123",
        "/api/v1/x?key%25252525253Dabc123",
        "/api/v1/x?sig%25252525253Dabc123",
    ):
        assert _has_path_credentials(raw) is True, raw

    for raw in (
        "/chat%23key=SECRET",
        "/chat%23sig=SECRET",
        "/chat%23access_token=SECRET",
        "/api/v1/x?x=1%23key=SECRET",
    ):
        assert _has_path_credentials(raw) is True, raw

    assert _bounded_url_decode("/chat%25252525253Dabc123").endswith("%3Dabc123")
    for raw in (
        "/chat%3Bpage=1",
        "/chat%253Bpage=1",
        "/chat%25253Bpage=1",
        "/chat%2525253Bpage=1",
        "/chat%252525253Bpage=1",
        "/chat%23page=1",
    ):
        assert _has_path_credentials(raw) is False, raw


# --------------------------------------------------------------------------- #
# R7-A05：相对编码路径日志与 URL 脱敏闭环
# --------------------------------------------------------------------------- #
def test_r7_a05_encoded_relative_path_redaction() -> None:
    for raw_url in (
        "/chat%3Bkey=SECRET",
        "/chat%26key=SECRET",
        "/chat%253Bkey=SECRET",
        "/chat%25253Bkey=SECRET",
        "/x%23access_token=SECRET",
        "/api/v1/x?a=1%26token=SECRET",
    ):
        masked = mask_url_credentials(raw_url)
        assert "SECRET" not in masked, (raw_url, masked)
        assert "%2A%2A%2A" in masked, (raw_url, masked)

    for text, secret in (
        ("GET /api/v1/chat%3Bkey=SECRET HTTP/1.1", "SECRET"),
        ("GET /api/v1/chat%26key=SECRET HTTP/1.1", "SECRET"),
        ("GET /api/v1/chat%253Bkey=SECRET HTTP/1.1", "SECRET"),
        ("GET /api/v1/x%23access_token=SECRET HTTP/1.1", "SECRET"),
        ("chat%26key=SECRET", "SECRET"),
        ("chat%253Bkey=SECRET", "SECRET"),
        ("x%23access_token=SECRET", "SECRET"),
    ):
        redacted = _redact_text(text)
        assert secret not in redacted, (text, redacted)
        assert "%2A%2A%2A" in redacted, (text, redacted)


# --------------------------------------------------------------------------- #
# R7-A06：queue.py 提交失败回滚保留并发 ABORTING
# --------------------------------------------------------------------------- #
class _FakeTask:
    def __init__(self, task_id: int) -> None:
        self.id = task_id
        self.project_id = 1
        self.status = TaskStatus.ABORTED.value
        self.control_state = ControlState.ABORTED.value
        self.start_requested_at = None


class _FakeQueueSession:
    def __init__(self, store: ControlStore, task_id: int) -> None:
        self.store = store
        self.task_id = task_id
        self.failed = False
        self.rollbacks = 0

    async def scalar(self, _stmt: Any) -> Any:
        return "QA"

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def commit(self) -> None:
        if not self.failed:
            self.failed = True
            # 模拟在 transition 后、回滚前并发 abort 写入 ABORTING。
            await self.store.set_state(self.task_id, ControlState.ABORTING.value)
            raise RuntimeError("simulated queue DB commit failure")


class _FakeQueueSessionCtx:
    def __init__(self, session: _FakeQueueSession) -> None:
        self._session = session

    async def __aenter__(self) -> _FakeQueueSession:
        return self._session

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.mark.parametrize("initial_state", [None, ControlState.ABORTED.value])
async def test_r7_a06_queue_commit_failure_preserves_concurrent_aborting(
    monkeypatch: pytest.MonkeyPatch,
    initial_state: str | None,
) -> None:
    task_id = 990_700_001
    store = ControlStore()
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    monkeypatch.setattr(queue_module, "control_store", store)
    task = _FakeTask(task_id)
    session = _FakeQueueSession(store, task_id)

    async def _fake_locked_task(_db: Any, _task_id: int) -> Any:
        return task

    async def _fake_enqueue(_db: Any, *_args: Any, **_kwargs: Any) -> int:
        return 1

    monkeypatch.setattr(queue_module, "task_is_run", lambda _task: True)
    monkeypatch.setattr(queue_module, "_locked_task", _fake_locked_task)
    monkeypatch.setattr(queue_module, "_enqueue_locked", _fake_enqueue)
    monkeypatch.setattr(
        queue_module, "open_bypass_session", lambda: _FakeQueueSessionCtx(session)
    )
    if initial_state is not None:
        await store.set_state(task_id, initial_state)
    try:
        with pytest.raises(RuntimeError, match="simulated queue DB commit failure"):
            await queue_module.request_task_start(task_id, resume=True, source="r7")
        assert session.failed is True
        assert session.rollbacks == 1
        assert await store.get_state(task_id) == ControlState.ABORTING.value
    finally:
        await store.clear(task_id)
