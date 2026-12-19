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


# ---------------------------------------------------------------------------
# Final Direct Code Review Regression Tests (post-d066cce)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_final_review_grade_answer_and_canonical_dates_reject_malformed_boundaries() -> None:
    """rule_evaluator._DATE_PATTERN 与 matchers._canonical_dates 共同拦截畸形日期边界。"""
    from agent_eval.schemas.case import FactAtom
    from agent_eval.services.engine.rule_evaluator import extract_claim_atoms
    from agent_eval.services.grading.answer_grader import grade_answer
    from agent_eval.services.grading.claims import rule_claims
    from agent_eval.services.grading.matchers import _canonical_dates, match_banned, match_fact

    # rule_evaluator 不得从超长前后数字段提取假日期
    assert extract_claim_atoms("日期 2025-03-051") == []
    assert extract_claim_atoms("日期 12025-03-05") == []
    assert rule_claims("日期 2025-03-051") == []
    assert rule_claims("日期 12025-03-05") == []

    # 端到端 grade_answer 不得被 rule_claims 绕过
    snap = {"answer_envelope": {"must": [{"id": "d1", "kind": "date", "value": "2025-03-05"}]}}
    res1 = await grade_answer(snapshot=snap, turn_records=[{"final_answer": "日期 2025-03-051"}])
    res2 = await grade_answer(snapshot=snap, turn_records=[{"final_answer": "日期 12025-03-05"}])
    assert res1.passed is False
    assert res2.passed is False

    # 中文畸形日期 2025年3月051日 不得抽出假年月 2025-03，但合法中文日期与金额短语保留
    assert _canonical_dates("2025年3月051日") == set()
    assert match_fact(FactAtom(id="2", kind="date", value="2025-03"), "2025年3月051日", []).passed is False
    assert match_banned(FactAtom(id="2", kind="date", value="2025-03"), "2025年3月051日") is None
    assert _canonical_dates("2025年3月5日") == {"2025-03-05", "2025-03"}
    assert _canonical_dates("2025年3月100元") == {"2025-03"}
    assert _canonical_dates("2025年3月500笔") == {"2025-03"}


@pytest.mark.asyncio
async def test_final_review_load_promotion_for_update_uses_populate_existing() -> None:
    """_load_promotion_for_update 复用调用方 session 时必须 populate_existing 刷新行状态。"""
    from agent_eval.services.case_flow.service import _load_promotion_for_update

    seen_options: list[dict[str, object]] = []

    class _FakeScalarResult:
        def first(self):
            return None

        def scalar_one_or_none(self):
            return SimpleNamespace(id=10, status="REJECTED")

    class _FakeDb:
        async def execute(self, stmt):
            opts = dict(stmt.get_execution_options())
            seen_options.append(opts)
            return _FakeScalarResult()

    promo = await _load_promotion_for_update(_FakeDb(), 10)  # type: ignore[arg-type]
    assert promo.status == "REJECTED"
    assert any(opts.get("populate_existing") is True for opts in seen_options)


@pytest.mark.asyncio
async def test_final_review_lock_user_rows_refreshes_and_reject_checks_post_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_lock_user_rows_for_update 刷新 SysUser 实例，reject_registration 在锁后复核 PENDING。"""
    from agent_eval.core.exceptions import ConflictError
    from agent_eval.models.enums import UserStatus
    from agent_eval.services.auth import service as auth_service

    seen_stmt: list[object] = []

    class _FakeDb:
        async def execute(self, stmt):
            seen_stmt.append(stmt)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    await auth_service._lock_user_rows_for_update(_FakeDb(), [7], include_active_admins=True)  # type: ignore[arg-type]
    assert len(seen_stmt) == 1
    stmt = seen_stmt[0]
    assert dict(stmt.get_execution_options()).get("populate_existing") is True  # type: ignore[attr-defined]
    # 必须是整行 ORM SysUser 锁而非仅标量 SysUser.id
    compiled_sql = str(stmt.compile())  # type: ignore[attr-defined]
    assert "token_version" in compiled_sql

    # reject_registration：锁前读到 PENDING，加锁刷新变为 ACTIVE 后必须抛 ConflictError
    user_obj = SimpleNamespace(
        id=7,
        username="u7",
        display_name="U7",
        status=UserStatus.PENDING.value,
        token_version=1,
    )

    async def _fake_get_user(_db, _uid):
        return user_obj

    async def _fake_lock(_db, _uids, **_kw):
        user_obj.status = UserStatus.ACTIVE.value
        user_obj.token_version = 2

    monkeypatch.setattr(auth_service, "get_user", _fake_get_user)
    monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", _fake_lock)

    with pytest.raises(ConflictError, match="仅待审批账号可以拒绝"):
        await auth_service.reject_registration(
            _FakeDb(),  # type: ignore[arg-type]
            user_id=7,
            actor=CurrentUser(
                id=1,
                username="admin",
                display_name="Admin",
                roles=frozenset({"SYSTEM_ADMIN"}),
                permissions=frozenset(),
                is_admin=True,
            ),
        )
    assert user_obj.status == UserStatus.ACTIVE.value


@pytest.mark.asyncio
async def test_final_review_abort_terminal_alignment_runs_before_db_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """scheduler.abort 终态控制面对齐必须在 db.commit() 释放行锁前执行。"""
    import contextlib

    from agent_eval.core.control_store import control_store
    from agent_eval.services.engine import scheduler as sched_mod

    events: list[str] = []
    fake_task = SimpleNamespace(id=77, status="COMPLETED", control_state="FINISHED")

    class _FakeDb:
        async def scalar(self, _stmt):
            return fake_task

        async def commit(self) -> None:
            events.append("db.commit")

        async def rollback(self) -> None:
            events.append("db.rollback")

    @contextlib.asynccontextmanager
    async def _fake_session_local():
        yield _FakeDb()

    async def _fake_transition(_tid, target, *, expected):
        events.append(f"redis.transition:{target}")
        return True

    monkeypatch.setattr(sched_mod, "SessionLocal", _fake_session_local)
    monkeypatch.setattr(control_store, "transition", _fake_transition)
    monkeypatch.setattr(sched_mod.settings, "inline_worker_enabled", True)

    sched = sched_mod.BatchScheduler()
    sched._workers[77] = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    await sched.abort(77)

    assert events == ["redis.transition:FINISHED", "db.commit"]


# ---------------------------------------------------------------------------
# Committer Full-Branch Review Regression Tests (post-20f5c44)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_committer_sse_plain_text_markdown_brackets_do_not_flip_saw_json() -> None:
    """纯文本 SSE 流中的 Markdown 标记 [1] / [] 不得将流切入 JSON 模式导致后续帧报错。"""
    import time

    from agent_eval.services.adapter.sse import consume_sse

    class _FakeStream:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def aiter_bytes(self):
            for chunk in self._chunks:
                yield chunk

    stream = _FakeStream(
        [
            b"data: \xe6\xa0\xb9\xe6\x8d\xae\xe6\x96\x87\xe6\xa1\xa3\n\n",
            b"data: [1]\n\n",
            b"data: \xe6\x89\x80\xe8\xbf\xb0\xef\xbc\x8c\xe7\xad\x94\xe6\xa1\x88\xe5\xa6\x82\xe4\xb8\x8b\n\n",
            b"data: []\n\n",
            b"data: \xe7\xbb\x93\xe6\x9d\x9f\n\n",
        ]
    )
    res = await consume_sse(stream, time.perf_counter())
    assert res.malformed_frames == 0
    assert "根据文档" in res.content
    assert "[1]" in res.content
    assert "所述，答案如下" in res.content
    assert "结束" in res.content


def test_committer_normalize_fullwidth_punctuation_and_chinese_comma_numbers() -> None:
    """_normalize_with_index 保留全角标点不绕过 MustNot；中文全角逗号不粘连相邻数字。"""
    from decimal import Decimal

    from agent_eval.schemas.case import FactAtom
    from agent_eval.services.grading.matchers import match_banned
    from agent_eval.services.grading.normalize import (
        contains_any_unnegated,
        iter_unnegated_numbers,
    )

    assert (
        match_banned(
            FactAtom(id="x", kind="text", value="user@corp.com"),
            "联系 user＠corp．com",
        )
        is not None
    )
    assert contains_any_unnegated("税率5％", ["5%"]) == "5%"
    assert iter_unnegated_numbers("分别是10，200和300") == [
        Decimal(10),
        Decimal(200),
        Decimal(300),
    ]
    assert contains_any_unnegated("分别是10，20", ["1020"]) is None
    assert iter_unnegated_numbers("金额 10,200 元") == [Decimal(10200)]


def test_committer_strict_value_equal_int_float_vs_bool() -> None:
    """strict_value_equal 允许 10 == 10.0，同时严格拒绝 1 == True / 0 == False。"""
    from agent_eval.services.case_workbench.fields import strict_value_equal

    assert strict_value_equal(1, 1.0) is True
    assert strict_value_equal({"score": 10}, {"score": 10.0}) is True
    assert strict_value_equal([1, 2.0], [1.0, 2]) is True
    assert strict_value_equal(1, True) is False
    assert strict_value_equal(0, False) is False
    assert strict_value_equal(1.0, True) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["local", "remote"])
async def test_committer_abort_local_and_remote_transition_redis_before_commit(
    branch: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """scheduler.abort 分支 1/2 必须在 db.commit 释放行锁前条件写入 Redis ABORTING。"""
    import contextlib

    from agent_eval.core.control_store import control_store
    from agent_eval.services.engine import scheduler as sched_mod

    events: list[str] = []
    fake_task = SimpleNamespace(
        id=88,
        status="RUNNING",
        control_state="RUNNING",
        schedule_type="IMMEDIATE",
        schedule_source_id=None,
        repeat_rounds=1,
        schedule_active=True,
    )

    class _FakeDb:
        async def scalar(self, _stmt):
            return fake_task

        async def commit(self) -> None:
            events.append("db.commit")

        async def rollback(self) -> None:
            events.append("db.rollback")

    @contextlib.asynccontextmanager
    async def _fake_session_local():
        yield _FakeDb()

    async def _fake_get_state(_tid):
        return "RUNNING"

    async def _fake_transition(_tid, target, *, expected):
        events.append(f"redis.transition:{target}")
        return True

    async def _fake_acquire_lock(_name, _tok, _ttl):
        return False

    async def _fake_publish(_self, _task):
        events.append("publish")

    monkeypatch.setattr(sched_mod, "SessionLocal", _fake_session_local)
    monkeypatch.setattr(control_store, "get_state", _fake_get_state)
    monkeypatch.setattr(control_store, "transition", _fake_transition)
    monkeypatch.setattr(control_store, "acquire_lock", _fake_acquire_lock)
    monkeypatch.setattr(sched_mod.BatchScheduler, "_publish_status", _fake_publish)

    sched = sched_mod.BatchScheduler()
    if branch == "local":
        sched._workers[88] = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    await sched.abort(88)
    assert events == ["redis.transition:ABORTING", "db.commit", "publish"], branch


@pytest.mark.asyncio
async def test_committer_unlock_user_locks_and_rejects_concurrently_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """unlock_user 必须先锁并刷新 SysUser，防止复活并发已停用的 DISABLED 账号。"""
    from agent_eval.core.exceptions import ConflictError
    from agent_eval.models.enums import UserStatus
    from agent_eval.services.auth import service as auth_service

    user_obj = SimpleNamespace(
        id=19,
        username="u19",
        display_name="U19",
        status=UserStatus.LOCKED.value,
        token_version=1,
    )
    locked_ids: list[list[int]] = []

    async def _fake_get_user(_db, _uid):
        return user_obj

    async def _fake_manage(_db, _actor, _uid):
        return None

    async def _fake_lock(_db, uids, **_kw):
        locked_ids.append(list(uids))
        user_obj.status = UserStatus.DISABLED.value

    monkeypatch.setattr(auth_service, "get_user", _fake_get_user)
    monkeypatch.setattr(auth_service, "_ensure_can_manage_target_user", _fake_manage)

    async def _fake_is_system_admin(_db, _uid):
        return False

    monkeypatch.setattr(auth_service, "_is_system_admin", _fake_is_system_admin)
    monkeypatch.setattr(auth_service, "_lock_user_rows_for_update", _fake_lock)

    with pytest.raises(ConflictError, match="账号已被禁用"):
        await auth_service.unlock_user(
            SimpleNamespace(),  # type: ignore[arg-type]
            user_id=19,
            actor=CurrentUser(
                id=1,
                username="admin",
                display_name="Admin",
                roles=frozenset({"SYSTEM_ADMIN"}),
                permissions=frozenset(),
                is_admin=True,
            ),
        )
    assert locked_ids == [[19]]


@pytest.mark.asyncio
async def test_committer_streaming_excel_section_font_and_batch_trace_reset(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """流式 Excel 分节标题使用深色 SECTION_FONT；批量冷盘清场单次遍历删除全部目标文件。"""
    from openpyxl import Workbook, load_workbook

    from agent_eval.core.config import settings
    from agent_eval.services.io.execution_excel import SECTION_FONT
    from agent_eval.services.io.streaming_excel import _append_overview
    from agent_eval.services.storage.trace_store import (
        JOURNAL_SUFFIX,
        SECRETS_SUFFIX,
        TRACE_SUFFIX,
        TraceFileStore,
    )

    wb = Workbook(write_only=True)
    ws = wb.create_sheet("概览")
    _append_overview(ws, [("汇总", [("指标", 1)])])
    out_xlsx = tmp_path / "overview.xlsx"
    wb.save(out_xlsx)
    wb.close()

    loaded = load_workbook(out_xlsx)
    try:
        header_cell = loaded["概览"]["A1"]
        assert header_cell.font.color.rgb.endswith(SECTION_FONT.color.rgb[-6:])
    finally:
        loaded.close()

    monkeypatch.setattr(settings, "trace_storage_dir", str(tmp_path))
    store = TraceFileStore()
    sub = tmp_path / "p_99" / "2026-12"
    sub.mkdir(parents=True)
    for eid in (101, 102):
        (sub / f"exec_{eid}{TRACE_SUFFIX}").write_bytes(b"a")
        (sub / f"exec_{eid}{JOURNAL_SUFFIX}").write_bytes(b"b")
        (sub / f"exec_{eid}{SECRETS_SUFFIX}").write_bytes(b"c")
    keep = sub / f"exec_999{TRACE_SUFFIX}"
    keep.write_bytes(b"keep")

    removed = await store.reset_execution_traces_batch(project_id=99, execution_ids=[101, 102])
    assert removed == 6
    assert keep.exists() is True
