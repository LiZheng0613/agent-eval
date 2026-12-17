"""Round 1 WP-03 单元回归：判分/契约（A20/A22/D07）、模拟器校验（A26）、适配器模板（A23/A24）。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from agent_eval.schemas.case import CaseCreate
from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter
from agent_eval.services.engine.executor import _validate_simulator_payload
from agent_eval.services.grading.answer_grader import grade_answer

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------- #
# R1-A20：带单位字符串场景事实 .amount/.reason 对齐父事实名称
# --------------------------------------------------------------------------- #
def _scenario_snapshot() -> dict[str, Any]:
    return {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "bill_total",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 268.5,
                    "unit": "CNY",
                }
            ],
            "may": [],
            "must_not": [],
            "extras_policy": "lenient",
        },
        "response_contract": {
            "allowed": ["clarify", "answer_with_assumption"],
            "clarify": {
                "must_ask_slot": ["time_range"],
                "must_not_assert": ["amount"],
            },
            "answer_with_assumption": {
                "must_state_assumption": True,
                "scenarios": [
                    {"assumption": "按当前账期", "must": {"bill_total": "268.5元"}}
                ],
            },
        },
    }


async def test_a20_scenario_correct_name_and_value_passes() -> None:
    grading = await grade_answer(
        snapshot=_scenario_snapshot(),
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "按当前账期口径，账单总额是 268.5 元。",
            }
        ],
    )
    assert grading.passed is True, grading.to_dict()
    assert grading.gates["facts"] is True
    assert grading.behavior.detected == "assumption"


async def test_a20_scenario_wrong_name_same_value_fails() -> None:
    grading = await grade_answer(
        snapshot=_scenario_snapshot(),
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "按当前账期口径，税额是 268.5 元。",
            }
        ],
    )
    assert grading.passed is False
    assert grading.gates["facts"] is False


async def test_a20_scenario_correct_name_wrong_value_fails() -> None:
    grading = await grade_answer(
        snapshot=_scenario_snapshot(),
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "按当前账期口径，账单总额是 999 元。",
            }
        ],
    )
    assert grading.passed is False
    assert (
        grading.gates["facts"] is False or grading.gates["behavior"] is False
    )


async def test_a20_legacy_numeric_scenario_unchanged() -> None:
    snapshot = {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {"id": "amount", "kind": "scalar", "value": 123.45, "unit": "CNY"}
            ],
            "extras_policy": "lenient",
        },
        "response_contract": {
            "allowed": ["clarify", "answer_with_assumption"],
            "clarify": {"must_ask_slot": ["time_range"]},
            "answer_with_assumption": {
                "must_state_assumption": True,
                "scenarios": [
                    {"assumption": "按当前账期", "must": {"amount": "123.45元"}}
                ],
            },
        },
    }
    grading = await grade_answer(
        snapshot=snapshot,
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "按当前账期口径，本期金额为 123.45 元。",
            }
        ],
    )
    assert grading.passed is True, grading.to_dict()
    assert grading.behavior.detected == "assumption"


# --------------------------------------------------------------------------- #
# R1-A22：extras_policy strict 无期望日期锚点时拦截编造日期
# --------------------------------------------------------------------------- #
def _extras_snapshot(policy: str, *, with_due: bool = False) -> dict[str, Any]:
    must: list[dict[str, Any]] = [
        {"id": "amount", "kind": "scalar", "label": "账单金额", "value": 100, "unit": "CNY"}
    ]
    if with_due:
        must.append({"id": "due", "kind": "date", "label": "到期日", "value": "2026-10-31"})
    return {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "CLEAR",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": must,
            "extras_policy": policy,
        },
    }


async def test_a22_strict_no_date_anchor_fabricated_full_date_fails() -> None:
    grading = await grade_answer(
        snapshot=_extras_snapshot("strict"),
        turn_records=[
            {
                "query": "本期账单金额？",
                "final_answer": "本期账单金额 100 元，到期日 2099-01-01。",
            }
        ],
    )
    assert grading.passed is False
    assert grading.gates["extras"] is False
    assert any(item.kind == "unsupported" for item in grading.extras)


async def test_a22_lenient_no_date_anchor_keeps_legacy_behavior() -> None:
    grading = await grade_answer(
        snapshot=_extras_snapshot("lenient"),
        turn_records=[
            {
                "query": "本期账单金额？",
                "final_answer": "本期账单金额 100 元，到期日 2099-01-01。",
            }
        ],
    )
    assert grading.passed is True
    assert grading.gates["extras"] is True


async def test_a22_strict_with_expected_date_anchor_passes() -> None:
    grading = await grade_answer(
        snapshot=_extras_snapshot("strict", with_due=True),
        turn_records=[
            {
                "query": "本期账单金额和到期日？",
                "final_answer": "本期账单金额 100 元，到期日 2026-10-31。",
            }
        ],
    )
    assert grading.passed is True, grading.to_dict()
    assert grading.gates["extras"] is True


# --------------------------------------------------------------------------- #
# R1-D07：partial.required_facts 校验与运行期 fail-closed
# --------------------------------------------------------------------------- #
def _partial_payload(required_facts: list[str]) -> dict[str, Any]:
    return {
        "code": "R1D07-VALID",
        "name": "部分披露契约校验",
        "case_type": "SINGLE",
        "query": "本期账单多少？",
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "bill_total",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 268.5,
                    "unit": "CNY",
                }
            ]
        },
        "response_contract": {
            "allowed": ["clarify", "partial"],
            "clarify": {"must_ask_slot": ["time_range"]},
            "partial": {
                "must_disclose": True,
                "required_facts": required_facts,
            },
        },
    }


async def test_d07_contract_validation_accepts_id_and_label_and_lists_unmatched() -> None:
    assert CaseCreate.model_validate(_partial_payload(["bill_total"])).answer_envelope is not None
    assert CaseCreate.model_validate(_partial_payload(["账单总额"])).answer_envelope is not None
    with pytest.raises(ValueError) as exc_info:
        CaseCreate.model_validate(_partial_payload(["账单总额", "错误事实", "missing_id"]))
    message = str(exc_info.value)
    assert "错误事实" in message and "missing_id" in message


async def test_d07_runtime_partial_matches_label_and_fails_closed_on_unmatched() -> None:
    snapshot = {
        "grading_mode": "ANSWER_CONTRACT",
        "input_type": "UNDERSPECIFIED",
        "as_of": "2026-10",
        "answer_envelope": {
            "must": [
                {
                    "id": "bill_total",
                    "kind": "scalar",
                    "label": "账单总额",
                    "value": 268.5,
                    "unit": "CNY",
                }
            ]
        },
        "response_contract": {
            "allowed": ["clarify", "partial"],
            "clarify": {"must_ask_slot": ["time_range"]},
            "partial": {
                "must_disclose": True,
                "required_facts": ["账单总额"],
            },
        },
    }
    ok = await grade_answer(
        snapshot=snapshot,
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "仅查到本期账单总额 268.5 元，明细暂时无法获取。",
            }
        ],
    )
    assert ok.passed is True, ok.to_dict()
    assert ok.gates["facts"] is True

    dirty_snapshot = json.loads(json.dumps(snapshot))
    dirty_snapshot["response_contract"]["partial"]["required_facts"] = ["不存在的名称"]
    bad = await grade_answer(
        snapshot=dirty_snapshot,
        turn_records=[
            {
                "query": "账单多少？",
                "final_answer": "仅查到本期账单总额 268.5 元，明细暂时无法获取。",
            }
        ],
    )
    assert bad.passed is False
    assert bad.gates["facts"] is False
    assert any("partial_required_facts_unmatched" in note for note in bad.notes)
    assert any(
        fact.fact_id == "partial_required_facts_unmatched"
        and fact.reason == "partial_required_facts_unmatched"
        for fact in bad.facts
    )


# --------------------------------------------------------------------------- #
# R1-A26：模拟器 CONTINUE 必须非空 query
# --------------------------------------------------------------------------- #
async def test_a26_simulator_validator_requires_query_for_continue() -> None:
    assert _validate_simulator_payload({"status": "CONTINUE", "query": "继续"}) is None
    assert _validate_simulator_payload({"status": "GIVE_UP"}) is None
    assert _validate_simulator_payload({"status": "GOAL_ACHIEVED"}) is None

    missing = _validate_simulator_payload({"status": "CONTINUE"})
    assert missing is not None and "query" in missing
    blank = _validate_simulator_payload({"status": "CONTINUE", "query": "   "})
    assert blank is not None and "query" in blank
    wrong_type = _validate_simulator_payload({"status": "CONTINUE", "query": 123})
    assert wrong_type is not None and "query" in wrong_type


# --------------------------------------------------------------------------- #
# R1-A23 / R1-A24：pre_hooks 变量重建优先级与核心运行时变量
# --------------------------------------------------------------------------- #
def _make_adapter(pre_hooks: list[dict[str, Any]], **kwargs: Any) -> TargetApiAdapter:
    headers_template = kwargs.pop(
        "headers_template",
        {"X-Case": "{{case_only}}", "X-Token": "{{token}}", "X-Stage": "{{stage}}"},
    )
    body_template = kwargs.pop(
        "body_template",
        {
            "query": "{{query}}",
            "session_id": "{{session_id}}",
            "token": "{{token}}",
            "stage": "{{stage}}",
        },
    )
    env = EnvContext(
        id=1,
        base_url="http://localhost:8002",
        health_path="/health",
        api_method="POST",
        api_path="/chat",
        headers_template=headers_template,
        body_template=body_template,
        is_stream=False,
        extractors={"final_answer": "$.answer"},
        pre_hook=None,
        pre_hooks=pre_hooks,
        timeout_seconds=5.0,
        verify_ssl=False,
        **kwargs,
    )
    return TargetApiAdapter(env)


@pytest.fixture(autouse=True)
def _allow_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(url: str, *, field: str = "URL") -> None:
        return None

    monkeypatch.setattr(
        "agent_eval.services.adapter.target_api.assert_url_allowed", _noop
    )


async def test_a23_multistep_pre_hooks_keep_priority_each_step() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen.append(
            {
                "path": request.url.path,
                "headers": dict(request.headers),
                "body": body,
            }
        )
        if request.url.path == "/step1":
            return httpx.Response(
                200, json={"stage": "FROM_HOOK1", "early": "FROM_HOOK1"}
            )
        if request.url.path == "/step2":
            return httpx.Response(200, json={"stage": "FROM_HOOK2"})
        return httpx.Response(200, json={"answer": "ok"})

    adapter = _make_adapter(
        [
            {
                "step_id": "one",
                "path": "/step1",
                "method": "POST",
                "headers": {"X-Stage": "{{stage}}"},
                "body": {"token": "{{token}}", "stage": "{{stage}}"},
                "extract": {
                    "stage": {"source": "body", "expr": "$.stage"},
                    "early": {"source": "body", "expr": "$.early"},
                },
            },
            {
                "step_id": "two",
                "path": "/step2",
                "method": "POST",
                "headers": {"X-Stage": "{{stage}}", "X-Token": "{{token}}"},
                "body": {
                    "token": "{{token}}",
                    "stage": "{{stage}}",
                    "early": "{{early}}",
                },
                "extract": {"stage": {"source": "body", "expr": "$.stage"}},
            },
        ],
        variables={"stage": "FROM_ENV"},
    )
    adapter._shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        response = await adapter.chat(
            "query-1",
            session_id="sess-1",
            extra_variables={"token": "FROM_CASE", "case_only": "CASE_VALUE"},
        )
        assert response.final_answer == "ok"
    finally:
        await adapter.aclose()

    step1, step2, main = seen
    # Step1：用例变量已高于初始（空）hook；extract 写入 _hook_variables。
    assert step1["body"]["token"] == "FROM_CASE"
    # Step2：前序 hook 提取 stage 仍可见；用例 token 仍覆盖 hook 提取 token；
    # 且后序 hook 提取变量可覆盖前序 hook（此处先校验 Step2 读取到的值）。
    assert step2["headers"]["x-token"] == "FROM_CASE"
    assert step2["body"]["token"] == "FROM_CASE"
    assert step2["body"]["stage"] == "FROM_HOOK1"
    assert step2["body"]["early"] == "FROM_HOOK1"
    # 主请求：后序 hook 的 stage 覆盖前序 hook；用例 token 仍最高。
    assert main["headers"]["x-token"] == "FROM_CASE"
    assert main["headers"]["x-stage"] == "FROM_HOOK2"
    assert main["headers"]["x-case"] == "CASE_VALUE"
    assert main["body"]["stage"] == "FROM_HOOK2"
    assert main["body"]["token"] == "FROM_CASE"


async def test_a24_pre_hooks_can_render_runtime_core_variables() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen.append(
            {
                "path": request.url.path,
                "headers": dict(request.headers),
                "cookies": request.headers.get("cookie", ""),
                "body": body,
            }
        )
        if request.url.path.startswith("/hook"):
            return httpx.Response(200, json={"token": "tok"})
        return httpx.Response(200, json={"answer": "ok"})

    adapter = _make_adapter(
        [
            {
                "step_id": "core",
                "path": "/hook/{{turn}}",
                "method": "POST",
                "headers": {
                    "X-Query": "{{query}}",
                    "X-Session": "{{session_id}}",
                    "X-Turn": "{{turn}}",
                    "X-Ts": "{{timestamp_iso}}",
                },
                "cookies": {"turn_cookie": "{{turn}}", "session_cookie": "{{session_id}}"},
                "body": {
                    "query": "{{query}}",
                    "session_id": "{{session_id}}",
                    "history": "{{history}}",
                    "history_text": "{{history_text}}",
                    "turn": "{{turn}}",
                    "timestamp": "{{timestamp_iso}}",
                },
                "extract": {"token": {"source": "body", "expr": "$.token"}},
            }
        ],
        headers_template={"X-Token": "{{token}}"},
        body_template={"query": "{{query}}", "token": "{{token}}"},
    )
    adapter._shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await adapter.chat("hello", session_id=None, history=[])
    finally:
        await adapter.aclose()

    first_hook, first_main = seen
    assert first_hook["path"] == "/hook/1"
    assert first_hook["headers"]["x-query"] == "hello"
    # 首轮未显式 session_id：核心变量保持空串语义（而不是变量缺失）
    assert first_hook["headers"]["x-session"] == ""
    assert first_hook["headers"]["x-turn"] == "1"
    assert first_hook["headers"].get("x-ts")
    assert "turn_cookie=1" in first_hook["cookies"]
    # 空串 Cookie 不发送，但模板渲染不得报变量缺失（核心变量存在且为空串）
    assert first_hook["body"]["query"] == "hello"
    assert first_hook["body"]["session_id"] == ""
    assert first_hook["body"]["turn"] == 1
    assert first_hook["body"]["timestamp"]
    assert first_main["path"] == "/chat"

    # 第二轮场景：换新适配器重新执行 pre_hook，验证 turn/history/session_id 注入。
    adapter2 = _make_adapter(
        [
            {
                "step_id": "core2",
                "path": "/hook/{{turn}}",
                "method": "POST",
                "body": {
                    "query": "{{query}}",
                    "session_id": "{{session_id}}",
                    "history": "{{history}}",
                    "history_text": "{{history_text}}",
                    "turn": "{{turn}}",
                },
                "extract": {"token": {"source": "body", "expr": "$.token"}},
            }
        ],
        headers_template={"X-Token": "{{token}}"},
        body_template={"query": "{{query}}", "token": "{{token}}"},
    )
    adapter2._shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    seen.clear()
    try:
        await adapter2.chat(
            "second",
            session_id="sess-2",
            history=[
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": "a1"},
            ],
        )
    finally:
        await adapter2.aclose()

    hook2, main2 = seen
    assert hook2["path"] == "/hook/2"
    assert hook2["body"]["query"] == "second"
    assert hook2["body"]["session_id"] == "sess-2"
    assert hook2["body"]["turn"] == 2
    assert "q1" in str(hook2["body"]["history"]) and "a1" in str(hook2["body"]["history"])
    assert "q1" in hook2["body"]["history_text"]
    assert main2["path"] == "/chat"
