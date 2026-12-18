"""回归单测：全量人工逐行检视发现的 5 项后端缺陷修复。

覆盖：
1. SSE 纯文本流中出现 JSON 标量（数字/布尔/null）后，后续纯文本帧不得误判 malformed；
2. 日期归一化保留区间分隔符（~ / ～ / …）且日期正则具备数字边界，禁止从账期范围捏造假日期；
3. 通知通道 PATCH 遇到历史明文敏感 URL 时，升级加密的 url_encrypted 不得被回填旧明文覆盖；
4. BatchScheduler.start 行锁内发现 DB control_state=ABORTING 时，条件对齐 Redis 控制位为 ABORTING；
5. _lock_pending_asset_approvals / complete_pending_asset_approvals 在受控 bypass_rls 内执行并 flush。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_eval.api.v1 import notifications as notifications_api
from agent_eval.core.context import CurrentUser, rls_bypass_var
from agent_eval.core.control_store import ControlStore
from agent_eval.models.enums import ApprovalStatus, ControlState, TaskStatus
from agent_eval.schemas.case import FactAtom
from agent_eval.services.adapter.sse import consume_sse
from agent_eval.services.asset_collaboration import complete_pending_asset_approvals
from agent_eval.services.engine import scheduler as scheduler_mod
from agent_eval.services.grading.matchers import (
    _canonical_dates,
    _full_dates,
    match_banned,
    match_fact,
)
from agent_eval.services.grading.normalize import normalize_date_text


class _FakeSseResponse:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_sse_plain_text_scalar_chunks_do_not_trigger_malformed() -> None:
    """纯文本 SSE 流中出现数字 / 布尔等合法 JSON 标量后，后续纯文本帧必须正常拼接。"""
    resp = _FakeSseResponse(
        [
            b"data: 100\n\n",
            b"data: \xe5\x85\x83\n\n",
            b"data: true\n\n",
            b"data: \xef\xbc\x8c\xe5\xb7\xb2\xe7\xbb\x93\xe6\xb8\x85\n\n",
        ]
    )
    result = await consume_sse(resp, started_at=0.0)
    assert result.malformed_frames == 0
    assert result.content == "100元True，已结清"


@pytest.mark.asyncio
async def test_sse_structured_json_stream_still_detects_malformed_frames() -> None:
    """一旦流中解析出结构化 JSON 对象/数组，后续损坏帧仍必须计入 malformed_frames。"""
    resp = _FakeSseResponse(
        [
            b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\n',
            b"data: broken_plain_tail\n\n",
        ]
    )
    result = await consume_sse(resp, started_at=0.0)
    assert result.malformed_frames == 1
    assert result.content == "ok"


def test_date_range_separators_do_not_fabricate_phantom_dates() -> None:
    """账期区间 2025-03~2025-04 / 2025-03~05 / 2025-03—2025-04 不得捏造假完整日期。"""
    assert _full_dates("账期2025-03~2025-04") == set()
    assert _canonical_dates("账期2025-03~2025-04") == {"2025-03", "2025-04"}

    assert _full_dates("账期2025-03~05") == set()
    assert _canonical_dates("账期2025-03~05") == {"2025-03"}

    # 即使破折号被折叠为 '-'，(?!\d) 边界仍阻止把 2025 的前两位 '20' 切片为 20 日
    assert _full_dates("账期2025-03—2025-04") == set()
    assert _canonical_dates("账期2025-03—2025-04") == {"2025-03", "2025-04"}

    banned_20 = FactAtom(id="b20", kind="date", value="2025-03-20")
    banned_05 = FactAtom(id="b05", kind="date", value="2025-03-05")
    assert match_banned(banned_20, "账期2025-03~2025-04") is None
    assert match_banned(banned_05, "账期2025-03~05") is None
    assert match_banned(banned_20, "账期2025-03—2025-04") is None

    # 既有破折号/变体日期匹配与 MustNot 拦截仍正常生效
    assert normalize_date_text("账期 2025\u00af03\u00af05 到期") == "账期 2025-03-05 到期"
    assert match_banned(banned_05, "账期 2025—03—05 到期") == "2025-03-05"
    assert match_fact(banned_05, "账期 2025年3月5日 到期", [], is_gate=True).passed is True


@pytest.mark.asyncio
async def test_update_channel_preserves_newly_encrypted_legacy_plaintext_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史明文敏感 URL 在 PATCH 携带脱敏回显时，必须保留新加密的 url_encrypted，不得回填明文。"""
    legacy_channel = SimpleNamespace(
        id=11,
        user_id=7,
        channel_type="GENERIC_WEBHOOK",
        name="旧通道",
        is_active=True,
        quiet_hours=None,
        config_json={"url": "https://hook.example.com/notify?token=secret123"},
    )
    fake_plugin = SimpleNamespace(
        channel_type="GENERIC_WEBHOOK",
        config_schema={"properties": {"url": {"type": "string"}}},
    )

    class _FakeDb:
        async def get(self, _model, _pk):
            return legacy_channel

        async def scalar(self, _stmt):
            return legacy_channel

        async def commit(self) -> None:
            return None

        async def refresh(self, _obj) -> None:
            return None

    monkeypatch.setattr(
        notifications_api, "get_notification_channel", lambda _t: fake_plugin
    )
    monkeypatch.setattr(
        notifications_api, "_validate_channel_config", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        notifications_api,
        "_channel_out",
        lambda ch: {"config_json": dict(ch.config_json)},
    )

    payload = notifications_api.NotificationChannelUpdate(
        config={"url": "https://hook.example.com/notify?token=***"}
    )
    user = CurrentUser(
        id=7,
        username="alice",
        display_name="Alice",
        roles=frozenset(),
        permissions=frozenset(),
        is_admin=False,
    )
    await notifications_api.update_channel(
        channel_id=11, payload=payload, db=_FakeDb(), user=user  # type: ignore[arg-type]
    )

    assert "url_encrypted" in legacy_channel.config_json
    assert "url" not in legacy_channel.config_json
    assert "secret123" not in str(legacy_channel.config_json)


@pytest.mark.asyncio
async def test_scheduler_start_aligns_redis_to_aborting_when_db_is_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """retry_failed 启动期间 DB 行锁发现 control_state=ABORTING 时，必须将 Redis 对齐回 ABORTING。"""
    store = ControlStore()
    task_id = 4041
    await store.set_state(task_id, ControlState.ABORTED.value)

    first_row = SimpleNamespace(
        id=task_id,
        status=TaskStatus.ABORTED.value,
        control_state=ControlState.ABORTED.value,
        start_requested_at=None,
    )
    # 模拟拿到租约后、再次进 DB 行锁时并发 abort 已把 DB control_state 写为 ABORTING
    second_row = SimpleNamespace(
        id=task_id,
        status=TaskStatus.ABORTED.value,
        control_state=ControlState.ABORTING.value,
        start_requested_at=None,
    )
    rows = [first_row, second_row, second_row]

    class _FakeResult:
        def __init__(self, row) -> None:
            self._row = row

        def scalar_one_or_none(self):
            return self._row

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, _stmt):
            return _FakeResult(rows.pop(0))

        async def commit(self) -> None:
            return None

    monkeypatch.setattr(scheduler_mod, "control_store", store)
    monkeypatch.setattr(scheduler_mod, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(scheduler_mod, "task_is_run", lambda _t: True)

    sched = scheduler_mod.BatchScheduler()
    monkeypatch.setattr(sched, "_acquire_run_lease", AsyncMock(return_value=True))
    monkeypatch.setattr(sched, "_release_run_lease", AsyncMock(return_value=None))

    started = await sched.start(task_id, retry_failed=True)
    assert started is False
    assert await store.get_state(task_id) == ControlState.ABORTING.value


@pytest.mark.asyncio
async def test_complete_pending_asset_approvals_runs_and_flushes_inside_bypass_rls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直办自动完结在途审批必须在受控 temporary_bypass_rls 内查询、更新并 flush。"""
    bypass_seen: list[bool] = []
    flushed_in_bypass: list[bool] = []
    approval = SimpleNamespace(
        id=99,
        kind="ASSET_PUBLISH",
        status=ApprovalStatus.PENDING.value,
        target_project_id=None,
        source_project_id=10,
        target_domain_id=3,
        source_domain_id=3,
        reviewer_id=None,
        reviewer_name=None,
        review_comment=None,
        reviewed_at=None,
        last_error="old",
        result_resource_id=None,
    )

    @asynccontextmanager
    async def _fake_bypass(_db):
        token = rls_bypass_var.set(True)
        try:
            yield
        finally:
            rls_bypass_var.reset(token)

    class _FakeResult:
        def scalars(self):
            return self

        def all(self):
            return [approval]

    class _FakeDb:
        async def execute(self, _stmt):
            bypass_seen.append(bool(rls_bypass_var.get()))
            return _FakeResult()

        def add(self, _obj) -> None:
            return None

        async def flush(self) -> None:
            flushed_in_bypass.append(bool(rls_bypass_var.get()))

    import agent_eval.db.session as db_session_mod

    monkeypatch.setattr(db_session_mod, "temporary_bypass_rls", _fake_bypass)

    reviewer = CurrentUser(
        id=1,
        username="owner",
        display_name="Owner",
        roles=frozenset(),
        permissions=frozenset(),
        is_admin=False,
    )
    completed = await complete_pending_asset_approvals(
        _FakeDb(),  # type: ignore[arg-type]
        kind="ASSET_PUBLISH",
        resource_type="prompt_template",
        resource_id=55,
        reviewer=reviewer,
        result_resource_id=88,
        target_domain_id=3,
    )

    assert len(completed) == 1
    assert approval.status == ApprovalStatus.APPROVED.value
    assert approval.result_resource_id == 88
    assert bypass_seen == [True]
    assert flushed_in_bypass == [True]
    assert bool(rls_bypass_var.get()) is False
