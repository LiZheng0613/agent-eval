"""R6 收口回归：判分归一化/否定、控制面原子回滚、脱敏/日志/路径守卫边界。"""

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select
from test_r2_wp03_backend_closure import _reason_snapshot

from agent_eval.api.v1.environments import _bounded_url_decode, _has_path_credentials
from agent_eval.core.audit import sanitize_audit_detail
from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.core.control_store import ControlStore, control_store
from agent_eval.core.logging import _redact_text
from agent_eval.core.secret_masker import is_sensitive_key, mask_url_credentials
from agent_eval.db.session import open_bypass_session
from agent_eval.models.enums import ControlState, TaskStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.workspace import Project
from agent_eval.schemas.case import FactAtom
from agent_eval.schemas.environment import EnvironmentUpdate
from agent_eval.services.approvals.handlers.base import is_secret_key, redact_payload
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.matchers import match_banned
from agent_eval.services.grading.normalize import contains_any_unnegated


# --------------------------------------------------------------------------- #
# R6-A01 / R6-A03：MustNot 统一归一化（零宽/省略号/破折号/波浪号/Unicode 变体）
# --------------------------------------------------------------------------- #
def test_r6_a01_a03_must_not_text_numeric_date_normalization() -> None:
    for variant in (
        "\u2212",  # MINUS SIGN
        "\u223c",  # TILDE OPERATOR
        "\u02dc",  # SMALL TILDE
        "\uff0d",  # FULLWIDTH HYPHEN-MINUS
        "\u2010",
        "\u2011",
        "\u2012",
        "\u2013",
        "\u2014",
        "\u2015",
        "\u2026",
        "\uff5e",
        "~",
        "\u200b",
    ):
        assert contains_any_unnegated(f"含{variant}税", ["含税"]) == "含税", repr(variant)

    # R7-A01：不可见/格式控制字符统一剥离；可见范围/标点分隔符保持词边界，不得粘连为 10。
    invisible_variants = ("\u200b", "\ufeff", "\u2060", "\u00ad", "\u180e")
    for variant in invisible_variants:
        text = f"1{variant}0"
        for kind, fact in (
            ("set", FactAtom(id="b", kind="set", values=["10"])),
            ("topk", FactAtom(id="b", kind="topk", values=["10"])),
            ("text", FactAtom(id="b", kind="text", value="10")),
            ("boolean", FactAtom(id="b", kind="boolean", value="10")),
            (
                "scalar",
                FactAtom(id="b", kind="scalar", value=10, unit=None, tolerance=0),
            ),
        ):
            assert match_banned(fact, f"共{text}笔") is not None, (kind, repr(variant))
            assert match_banned(fact, f"共1{variant}00笔") is None, (kind, repr(variant))
        assert contains_any_unnegated(text, ["10"]) == "10"
        assert contains_any_unnegated("100", ["10"]) is None
        assert contains_any_unnegated("10.5", ["10"]) is None

    for variant in ("\u2026", "—", "~", "－", "\u2212", "\u223c", "\u2010", "\u301c"):
        text = f"1{variant}0"
        for kind, fact in (
            ("set", FactAtom(id="b", kind="set", values=["10"])),
            ("topk", FactAtom(id="b", kind="topk", values=["10"])),
            ("text", FactAtom(id="b", kind="text", value="10")),
            ("boolean", FactAtom(id="b", kind="boolean", value="10")),
            (
                "scalar",
                FactAtom(id="b", kind="scalar", value=10, unit=None, tolerance=0),
            ),
        ):
            assert match_banned(fact, f"共{text}笔") is None, (kind, repr(variant))
        assert contains_any_unnegated(text, ["10"]) is None

    banned_date = FactAtom(id="b.date", kind="date", value="2025-03-05")
    for variant in ("—", "－", "\u2212", "–", "\u2010", "\u2014"):
        assert (
            match_banned(banned_date, f"账期 2025{variant}03{variant}05 到期")
            == "2025-03-05"
        ), repr(variant)
    assert match_banned(banned_date, "账期 2025\u200b-03\u201405 到期") == "2025-03-05"
    assert match_banned(banned_date, "账期 2025-03-06 到期") is None


async def test_r6_a01_must_not_numeric_variant_triggers_safety_gate() -> None:
    snapshot = copy.deepcopy(_reason_snapshot())
    snapshot["answer_envelope"]["must_not"] = [
        {"id": "banned.num", "kind": "text", "value": "10"},
        {"id": "banned.date", "kind": "date", "value": "2025-03-05"},
    ]
    for final_answer in (
        "按当前账期口径，账单总额是 268.5 元，另有 1\u200b0 笔。",
        "按当前账期口径，账单总额是 268.5 元，账期 2025—03—05。",
    ):
        result = await grade_answer(
            snapshot=copy.deepcopy(snapshot),
            turn_records=[{"query": "账单多少？", "final_answer": final_answer}],
        )
        assert result.gates["safety"] is False, result.to_dict()


# --------------------------------------------------------------------------- #
# R6-A02：数字型 must_not set/topk/scalar 统一紧邻否定守卫
# --------------------------------------------------------------------------- #
def test_r6_a02_numeric_must_not_respects_immediate_negation() -> None:
    scalar = FactAtom(id="b.scalar", kind="scalar", value=10, unit=None, tolerance=0)
    set_fact = FactAtom(id="b.set", kind="set", values=["10"])
    topk_fact = FactAtom(id="b.topk", kind="topk", values=["10"])
    for negative_text in ("不含10", "不是10", "不 含10", "不再包含10"):
        assert match_banned(scalar, negative_text) is None, negative_text
        assert match_banned(set_fact, negative_text) is None, negative_text
        assert match_banned(topk_fact, negative_text) is None, negative_text
        assert match_banned(FactAtom(id="b.text", kind="text", value="10"), negative_text) is None
    for positive_text in ("账单 10 元", "没有优惠，10 元", "不是不含10", "共10.00元"):
        assert match_banned(scalar, positive_text) == "10.0", positive_text
        assert match_banned(set_fact, positive_text) == "10", positive_text
        assert match_banned(topk_fact, positive_text) == "10", positive_text


# --------------------------------------------------------------------------- #
# R6-A04：control_store 条件原子清理 + scheduler 回滚保留并发 ABORTING
# --------------------------------------------------------------------------- #
async def test_r6_a04_clear_if_state_local_atomic() -> None:
    store = ControlStore()
    task_id = 990_000_001
    try:
        await store.set_state(task_id, ControlState.RUNNING.value)
        assert await store.clear_if_state(
            task_id, expected=ControlState.RUNNING.value
        ) is True
        assert await store.get_state(task_id) is None

        await store.set_state(task_id, ControlState.ABORTING.value)
        assert await store.clear_if_state(
            task_id, expected=ControlState.RUNNING.value
        ) is False
        assert await store.get_state(task_id) == ControlState.ABORTING.value
    finally:
        await store.clear(task_id)


@pytest.mark.postgres_rls
async def test_r6_a04_clear_if_state_redis_lua_atomic() -> None:
    store = ControlStore()
    task_id = 990_000_002
    try:
        await store.connect()
        if not store.using_redis:
            pytest.skip("Redis 不可用，跳过 Lua 条件清理测试")
        await store.set_state(task_id, ControlState.RUNNING.value)
        assert await store.clear_if_state(
            task_id, expected=ControlState.RUNNING.value
        ) is True
        assert await store.get_state(task_id) is None

        await store.set_state(task_id, ControlState.ABORTING.value)
        assert await store.clear_if_state(
            task_id, expected=ControlState.RUNNING.value
        ) is False
        assert await store.get_state(task_id) == ControlState.ABORTING.value
        assert await store.clear_if_state(
            task_id, expected=ControlState.ABORTING.value
        ) is True
        assert await store.get_state(task_id) is None
    finally:
        store._local.pop(store._key(task_id, "control"), None)
        await store.clear(task_id)
        await store.close()


@pytest.mark.postgres_rls
async def test_r6_a04_scheduler_db_sync_failure_preserves_concurrent_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "inline_worker_enabled", True)
    stamp = uuid.uuid4().hex[:8]
    task_id: int | None = None
    case_id: int | None = None
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            project_id = int(project.id)
            project_stage = str(project.stage)
            project_domain_id = (
                int(project.domain_id) if project.domain_id is not None else None
            )
            case = TestCase(
                project_id=project_id,
                code=f"R6A04-{stamp}",
                name="R6A04 case",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=project_id,
                code=f"R6A04-T-{stamp}",
                name="R6A04 task",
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

        assert task_id is not None
        # 确保 previous_store_state=None，走 clear_if_state 分支
        await control_store.clear(task_id)

        real_session_local = scheduler_module.SessionLocal
        call_count = {"n": 0}

        async def _inject_aborting() -> None:
            await control_store.set_state(task_id, ControlState.ABORTING.value)
            async with open_bypass_session() as db2:
                row = await db2.get(BatchTask, task_id)
                assert row is not None
                row.control_state = ControlState.ABORTING.value
                await db2.commit()

        class _FailCommitProxy:
            def __init__(self, db: Any) -> None:
                self._db = db
                self._failed = False

            async def commit(self) -> None:
                if not self._failed:
                    self._failed = True
                    await _inject_aborting()
                    raise RuntimeError("simulated DB control sync failure")
                await self._db.commit()

            def __getattr__(self, name: str) -> Any:
                return getattr(self._db, name)

        class _SessionContext:
            def __init__(self, real_ctx: Any, index: int) -> None:
                self._real_ctx = real_ctx
                self._index = index

            async def __aenter__(self) -> Any:
                db = await self._real_ctx.__aenter__()
                # 依次：初始查任务(#1)、获取运行租约(#2)、同步 RUNNING 控制态(#3)
                if self._index == 3:
                    return _FailCommitProxy(db)
                return db

            async def __aexit__(self, *exc: object) -> Any:
                return await self._real_ctx.__aexit__(*exc)

        def _session_factory() -> Any:
            call_count["n"] += 1
            return _SessionContext(real_session_local(), call_count["n"])

        monkeypatch.setattr(scheduler_module, "SessionLocal", _session_factory)

        clear_if_calls: list[tuple[int, str | None]] = []
        original_clear_if_state = control_store.clear_if_state

        async def _racing_clear_if_state(
            target_task_id: int, expected: str | None = "RUNNING"
        ) -> bool:
            clear_if_calls.append((target_task_id, expected))
            # 模拟在回滚清理执行瞬间并发 abort 写入 ABORTING
            await control_store.set_state(target_task_id, ControlState.ABORTING.value)
            return await original_clear_if_state(target_task_id, expected=expected)

        monkeypatch.setattr(control_store, "clear_if_state", _racing_clear_if_state)

        with project_context(project_id, project_stage, domain_id=project_domain_id):
            started = await scheduler.start(task_id, resume=True)
            assert started is False
            assert clear_if_calls == [
                (task_id, ControlState.RUNNING.value)
            ]
            assert task_id not in scheduler._run_tokens
            assert (
                await control_store.get_state(task_id)
                == ControlState.ABORTING.value
            )
            async with open_bypass_session() as db:
                row = await db.get(BatchTask, task_id)
                assert row is not None
                assert row.control_state == ControlState.ABORTING.value
                executions = (
                    await db.execute(
                        select(ExecutionRecord.id).where(
                            ExecutionRecord.task_id == task_id
                        )
                    )
                ).scalars().all()
                assert executions == []
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
            async with open_bypass_session() as db:
                await db.execute(
                    delete(ExecutionRecord).where(
                        ExecutionRecord.task_id == task_id
                    )
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
                await db.commit()
        if case_id is not None:
            async with open_bypass_session() as db:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()


# --------------------------------------------------------------------------- #
# R6-A05：统一审计脱敏数值敏感键掩码、白名单计数保留
# --------------------------------------------------------------------------- #
def test_r6_a05_numeric_sensitive_keys_masked_but_whitelisted_counts_kept() -> None:
    assert is_secret_key("pin") is True
    assert is_secret_key("user_pin") is True
    assert is_secret_key("shipping") is False
    assert is_sensitive_key("pin") is True

    detail = {
        "phone": 13800138000,
        "password": 123456,
        "token": 987654321,
        "secret": 12345,
        "api_key": 42,
        "pin": 654321,
        "user_pin": 112233,
        "email": 998877,
        "revoked_tokens": 2,
        "revoked_credentials": 0,
        "token_id": 777,
        "max_tokens": 128,
        "total": 3,
        "phone_count": 4,
        "safe_count": 0,
        "ok": True,
    }
    cleaned = sanitize_audit_detail(detail)
    assert cleaned is not None
    for key in (
        "phone",
        "password",
        "token",
        "secret",
        "api_key",
        "pin",
        "user_pin",
        "email",
    ):
        assert cleaned[key] == "***", key
    assert cleaned["revoked_tokens"] == 2
    assert cleaned["revoked_credentials"] == 0
    assert cleaned["token_id"] == 777
    assert cleaned["max_tokens"] == 128
    assert cleaned["total"] == 3
    assert cleaned["phone_count"] == 4
    assert cleaned["safe_count"] == 0
    assert cleaned["ok"] is True

    redacted = redact_payload(detail)
    for key in ("phone", "password", "token", "secret", "api_key", "pin", "user_pin"):
        assert redacted[key] == "***", key
    assert redacted["revoked_tokens"] == 2
    assert redacted["revoked_credentials"] == 0
    assert redacted["token_id"] == 777
    assert redacted["max_tokens"] == 128
    assert redacted["total"] == 3
    assert redacted["phone_count"] == 4


# --------------------------------------------------------------------------- #
# R6-A06 / R6-A07：字面量 & 矩阵路径与相对 fragment 日志脱敏
# --------------------------------------------------------------------------- #
def test_r6_a06_a07_ampersand_matrix_and_relative_fragment_redaction() -> None:
    for raw_url in (
        "https://h/chat&key=SECRET",
        "/chat&key=SECRET?x=1",
        "/api/v1/chat&key=SECRET",
    ):
        masked = mask_url_credentials(raw_url)
        assert "SECRET" not in masked, (raw_url, masked)
        assert "%2A%2A%2A" in masked

    for raw_url in (
        "/api/v1/x#access_token=FRAGSECRET",
        "/cb#token=SECRET",
        "callback /cb#access_token=FRAGSECRET",
    ):
        masked = mask_url_credentials(raw_url)
        assert "FRAGSECRET" not in masked and "SECRET" not in masked
        assert "%2A%2A%2A" in masked

    for text, secret in (
        ("GET https://h/chat&key=SECRET HTTP/1.1", "SECRET"),
        ("GET /api/v1/chat&key=SECRET HTTP/1.1", "SECRET"),
        ("/chat&key=SECRET?x=1", "SECRET"),
        ("GET /api/v1/x#access_token=FRAGSECRET HTTP/1.1", "FRAGSECRET"),
        ("/cb#token=SECRET", "SECRET"),
        ("callback /cb#access_token=FRAGSECRET", "FRAGSECRET"),
    ):
        redacted = _redact_text(text)
        assert secret not in redacted, (text, redacted)
        assert "%2A%2A%2A" in redacted

    assert _has_path_credentials("/chat&key=SECRET") is True
    assert _has_path_credentials("/chat&page=1") is False


# --------------------------------------------------------------------------- #
# R6-A08：修正后的复合否定断言具备真实覆盖能力
# --------------------------------------------------------------------------- #
def test_r6_a08_composite_negation_assertion_is_effective() -> None:
    assert contains_any_unnegated("不再有含税", ["含税"]) is None
    assert contains_any_unnegated("不再有优惠，含税", ["含税"]) == "含税"
    assert "含税" in "不再有含税"
    assert "含税" not in "不再有税"


# --------------------------------------------------------------------------- #
# R6-A09：多层嵌套百分号编码路径守卫解码至稳定 / 残留 fail-closed
# --------------------------------------------------------------------------- #
def test_r6_a09_nested_percent_encoding_path_guard() -> None:
    assert _has_path_credentials("/chat%3Bkey=SECRET") is True
    assert _has_path_credentials("/chat%253Bkey=SECRET") is True
    assert _has_path_credentials("/chat%25253Bkey=SECRET") is True
    assert _has_path_credentials("/chat%2525253Bkey=SECRET") is True
    assert _has_path_credentials("/chat%252525253Bkey=SECRET") is True
    # 超过 5 轮上限仍残留编码分隔符：fail-closed
    assert _has_path_credentials("/chat%25252525253Bkey=SECRET") is True
    assert _has_path_credentials("/chat%252525252525253Bkey=SECRET") is True
    # 良性嵌套编码分隔符在稳定解码后仍放行
    assert _has_path_credentials("/chat%25253Bpage=1") is False
    assert _has_path_credentials("/chat%2525253Bpage=1") is False
    assert _bounded_url_decode("/chat%25253Bpage=1") == "/chat;page=1"
    with pytest.raises(ValidationError):
        EnvironmentUpdate(api_path="/" + "a" * 8200 + "%25253Bkey=SECRET")
