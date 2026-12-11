"""被测模型无有效返回结果（环境模型不稳定）时的失败判定与环境重试单元测试。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Self

import pytest

from agent_eval.core.exceptions import TargetApiError
from agent_eval.models.enums import ExecutionStatus, TerminationStatus
from agent_eval.services.adapter.extractor import LARGE_EXTRACT_ERROR
from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter, TargetResponse
from agent_eval.services.engine import executor as executor_module
from agent_eval.services.engine.error_policy import (
    ERROR_KIND_BUSINESS,
    ERROR_KIND_ENV,
    RETRYABLE_ERROR_KINDS,
    classify_exception,
)
from agent_eval.services.engine.executor import CaseExecutor, ConversationResult, RunOutcome
from agent_eval.services.engine.queue import _retry_limit_for


def _env(port: int, *, is_stream: bool = False) -> EnvContext:
    return EnvContext(
        id=1,
        base_url=f"http://127.0.0.1:{port}",
        health_path="/health",
        api_method="POST",
        api_path="/chat",
        headers_template=None,
        body_template={"query": "{{query}}"},
        is_stream=is_stream,
        extractors={"final_answer": "$.data.answer", "session_id": "$.data.session_id"},
        pre_hook=None,
        timeout_seconds=10.0,
        verify_ssl=False,
    )


async def _start_raw_http_server(
    raw_response: bytes,
) -> tuple[asyncio.AbstractServer, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head, _, rest = raw_head.partition(b"\r\n\r\n")
            content_length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                key, _, value = line.partition(":")
                if key.strip().lower() == "content-length":
                    content_length = int(value.strip())
            body = rest
            while len(body) < content_length:
                body += await reader.read(content_length - len(body))
            writer.write(raw_response)
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


@pytest.mark.parametrize("raw_body", [b"", b"   \n\t  "])
async def test_target_api_empty_http_body_raises_retryable_env_error(
    monkeypatch: pytest.MonkeyPatch, raw_body: bytes
) -> None:
    """非流式 HTTP 200 返回空或纯空白响应体时，直接抛出可重试的 TargetApiError(ENV)。"""
    monkeypatch.setattr(
        "agent_eval.services.adapter.target_api.assert_url_allowed",
        lambda *args, **kwargs: asyncio.sleep(0),
    )
    server, port = await _start_raw_http_server(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(raw_body)}\r\nConnection: close\r\n\r\n".encode()
        + raw_body
    )
    adapter = TargetApiAdapter(_env(port, is_stream=False))
    try:
        with pytest.raises(TargetApiError) as exc_info:
            await adapter.chat("查询账单")
        assert exc_info.value.retryable is True
        assert classify_exception(exc_info.value) == ERROR_KIND_ENV
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()


async def test_target_api_json_empty_answer_preserves_response_for_debug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 200 返回结构化 JSON 但 answer 为空时，adapter 保留响应体供环境调试查看。"""
    monkeypatch.setattr(
        "agent_eval.services.adapter.target_api.assert_url_allowed",
        lambda *args, **kwargs: asyncio.sleep(0),
    )
    body = json.dumps({"data": {"answer": "", "session_id": "s-1"}}).encode("utf-8")
    server, port = await _start_raw_http_server(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    adapter = TargetApiAdapter(_env(port, is_stream=False))
    try:
        response = await adapter.chat("查询账单")
        assert response.final_answer == ""
        assert response.session_id == "s-1"
        assert response.response_payload["mode"] == "json"
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()


async def test_run_single_empty_answer_saves_turn_and_raises_env_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单轮执行未拿到模型回答（含纯空白）时：保留轮次轨迹并按 ENV 失败。"""
    saved_turns: list[dict[str, Any]] = []

    async def fake_save_turn(
        self: CaseExecutor, execution_id: int, data: dict[str, Any], *, progress: Any = None
    ) -> None:
        saved_turns.append(data)

    monkeypatch.setattr(CaseExecutor, "_save_turn", fake_save_turn)

    class _Adapter:
        env = SimpleNamespace(session_mode="SERVER_RETURNED")
        sensitive_values: frozenset[str] = frozenset()

        async def chat(self, *args: Any, **kwargs: Any) -> TargetResponse:
            return TargetResponse(
                final_answer="   \n  ",
                latency_ms=12.0,
                status_code=200,
                response_payload={"mode": "json", "body": {"data": {"answer": ""}}},
            )

    executor = CaseExecutor()
    progress = executor_module._RunProgress()
    with pytest.raises(TargetApiError) as exc_info:
        await executor._run_single(
            _Adapter(),  # type: ignore[arg-type]
            {"query": "本月账单多少？"},
            execution_id=101,
            progress=progress,
        )
    assert exc_info.value.retryable is True
    assert classify_exception(exc_info.value) == ERROR_KIND_ENV
    assert len(saved_turns) == 1
    assert progress.turns_used == 1


async def test_run_single_large_extract_rejected_is_not_retried_as_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超大报文递归 JSONPath 被策略拒绝导致的空答案不归为环境重试。"""
    monkeypatch.setattr(
        CaseExecutor,
        "_save_turn",
        lambda self, execution_id, data, progress=None: asyncio.sleep(0),
    )

    class _Adapter:
        env = SimpleNamespace(session_mode="SERVER_RETURNED")
        sensitive_values: frozenset[str] = frozenset()

        async def chat(self, *args: Any, **kwargs: Any) -> TargetResponse:
            return TargetResponse(
                final_answer="",
                latency_ms=10.0,
                status_code=200,
                response_payload={
                    "extraction": {"final_answer": {"error": LARGE_EXTRACT_ERROR}}
                },
            )

    with pytest.raises(TargetApiError) as exc_info:
        await CaseExecutor()._run_single(
            _Adapter(),  # type: ignore[arg-type]
            {"query": "本月账单多少？"},
            execution_id=102,
        )
    assert exc_info.value.retryable is False
    assert classify_exception(exc_info.value) == ERROR_KIND_BUSINESS


async def test_run_static_aborts_on_empty_turn_before_subsequent_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """静态多轮第 2 轮返回空结果时：立即中止，不再发第 3 轮并按 ENV 失败。"""
    calls: list[str] = []
    saved_turns: list[int] = []

    async def fake_save_turn(
        self: CaseExecutor, execution_id: int, data: dict[str, Any], *, progress: Any = None
    ) -> None:
        saved_turns.append(int(data["turn_index"]))

    monkeypatch.setattr(CaseExecutor, "_save_turn", fake_save_turn)

    class _Adapter:
        env = SimpleNamespace(session_mode="SERVER_RETURNED")
        sensitive_values: frozenset[str] = frozenset()

        async def chat(self, query: str, *args: Any, **kwargs: Any) -> TargetResponse:
            calls.append(query)
            if len(calls) == 1:
                return TargetResponse(final_answer="第一轮回答", latency_ms=5.0, status_code=200)
            return TargetResponse(final_answer="", latency_ms=5.0, status_code=200)

    progress = executor_module._RunProgress()
    with pytest.raises(TargetApiError) as exc_info:
        await CaseExecutor()._run_static(
            _Adapter(),  # type: ignore[arg-type]
            {
                "turns": [
                    {"query": "第一问"},
                    {"query": "第二问"},
                    {"query": "第三问"},
                ]
            },
            execution_id=103,
            progress=progress,
        )
    assert calls == ["第一问", "第二问"]
    assert saved_turns == [1, 2]
    assert progress.turns_used == 2
    assert classify_exception(exc_info.value) == ERROR_KIND_ENV


async def test_run_dynamic_aborts_on_empty_target_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """动态多轮首轮被测接口返回空结果时，立即按 ENV 失败，不继续追问。"""
    saved_turns: list[int] = []

    async def fake_save_turn(
        self: CaseExecutor, execution_id: int, data: dict[str, Any], *, progress: Any = None
    ) -> None:
        saved_turns.append(int(data["turn_index"]))

    class _FakeLLMClient:
        def __init__(self, model: Any) -> None:
            self.model = model

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr(CaseExecutor, "_save_turn", fake_save_turn)
    monkeypatch.setattr(executor_module, "LLMClient", _FakeLLMClient)

    class _Adapter:
        env = SimpleNamespace(session_mode="SERVER_RETURNED")
        sensitive_values: frozenset[str] = frozenset()

        async def chat(self, query: str, *args: Any, **kwargs: Any) -> TargetResponse:
            return TargetResponse(final_answer="", latency_ms=8.0, status_code=200)

    ctx = SimpleNamespace(simulator_model=SimpleNamespace(id=1, name="sim", model_name="m"))
    with pytest.raises(TargetApiError) as exc_info:
        await CaseExecutor()._run_dynamic(
            _Adapter(),  # type: ignore[arg-type]
            {"initial_query": "帮我查账单", "max_turns": 3},
            execution_id=104,
            ctx=ctx,  # type: ignore[arg-type]
        )
    assert saved_turns == [1]
    assert classify_exception(exc_info.value) == ERROR_KIND_ENV


async def test_execute_skips_judge_and_marks_env_error_when_target_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整 execute() 链路：目标返回空回答时跳过裁判与自检，落 ERROR(ENV) 且不记 0 分。"""
    judge_called = False
    self_check_called = False
    marked: dict[str, Any] = {}

    async def fake_create_execution(self: CaseExecutor, **kwargs: Any) -> tuple[int, str | None]:
        return 777, None

    async def fake_load_ctx(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            env=SimpleNamespace(
                id=1,
                secret_values=set(),
                session_mode="SERVER_RETURNED",
                telemetry_provider_id=None,
            ),
            judge_models=[SimpleNamespace(id=1, name="j", model_name="m")],
            judge_prompt="评分",
            judge_strategy="VETO",
            pass_threshold=60.0,
            simulator_model=None,
            simulator_prompt="",
            simulator_prompt_version=1,
            judge_prompt_version=1,
            self_check_prompt="",
            self_check_template_code=None,
            self_check_template_name=None,
            self_check_prompt_version=None,
        )

    class _Session:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    class _FakeAdapter:
        def __init__(self, env: Any) -> None:
            self.env = env
            self.sensitive_values: set[str] = set()

        async def chat(self, *args: Any, **kwargs: Any) -> TargetResponse:
            return TargetResponse(final_answer="", latency_ms=10.0, status_code=200)

        async def aclose(self) -> None:
            return None

        def close(self) -> None:
            return None

    async def fake_complete(self: CaseExecutor, *args: Any, **kwargs: Any) -> RunOutcome:
        nonlocal judge_called
        judge_called = True
        raise AssertionError("空响应不得进入裁判阶段")

    async def fake_self_check(*args: Any, **kwargs: Any) -> Any:
        nonlocal self_check_called
        self_check_called = True
        raise AssertionError("空响应不得进入追问自检阶段")

    async def fake_mark_error(
        self: CaseExecutor,
        execution_id: int,
        exc: Exception,
        *,
        turns_used: int = 0,
        latency_ms: float | None = None,
        simulator_tokens: int = 0,
        judge_tokens: int = 0,
        progress: Any = None,
    ) -> None:
        marked["execution_id"] = execution_id
        marked["error_kind"] = classify_exception(exc)
        marked["error_message"] = str(exc)
        marked["turns_used"] = turns_used

    monkeypatch.setattr(CaseExecutor, "_create_execution", fake_create_execution)
    monkeypatch.setattr(executor_module, "SessionLocal", lambda: _Session())
    monkeypatch.setattr(executor_module, "load_execution_context", fake_load_ctx)
    monkeypatch.setattr(
        CaseExecutor, "_bind_environment", lambda self, *args, **kwargs: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        CaseExecutor, "_save_turn", lambda self, *args, **kwargs: asyncio.sleep(0)
    )
    monkeypatch.setattr(executor_module, "TargetApiAdapter", _FakeAdapter)
    monkeypatch.setattr(CaseExecutor, "_complete", fake_complete)
    monkeypatch.setattr(executor_module, "run_self_check", fake_self_check)
    monkeypatch.setattr(CaseExecutor, "_mark_error", fake_mark_error)

    exec_id = await CaseExecutor().execute(
        case_id=10,
        case_version=1,
        snapshot={"case_type": "SINGLE", "query": "本月账单多少？"},
        enable_self_check=True,
    )
    assert exec_id == 777
    assert judge_called is False
    assert self_check_called is False
    assert marked["execution_id"] == 777
    assert marked["error_kind"] == ERROR_KIND_ENV
    assert marked["turns_used"] == 1
    assert "未返回模型结果" in marked["error_message"]


@pytest.mark.parametrize("grading_mode", ["LEGACY", "ANSWER_CONTRACT"])
async def test_complete_skips_judges_when_all_turns_have_empty_answer(
    monkeypatch: pytest.MonkeyPatch, grading_mode: str
) -> None:
    """兜底防线：LEGACY 与 ANSWER_CONTRACT 在全部回答为空时均跳过裁判，落 ERROR(ENV)。"""

    async def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("不得调用裁判或契约判分")

    monkeypatch.setattr(executor_module, "run_judges", fail_if_called)
    monkeypatch.setattr("agent_eval.services.grading.grade_answer", fail_if_called)

    ctx = SimpleNamespace(
        judge_models=[SimpleNamespace(id=1, name="j", model_name="m")],
        judge_prompt="评分",
        judge_strategy="VETO",
        pass_threshold=60.0,
    )
    conv = ConversationResult(
        records=[{"query": "q", "final_answer": "   "}],
        termination=TerminationStatus.COMPLETED,
    )
    outcome = await CaseExecutor()._complete(
        ctx,  # type: ignore[arg-type]
        {"grading_mode": grading_mode},
        conv,
        wall_ms=15.0,
    )
    assert outcome.status == ExecutionStatus.ERROR
    assert outcome.pass_flag is False
    assert outcome.total_score is None
    assert outcome.error_kind == ERROR_KIND_ENV


def test_env_error_kind_respects_task_retry_config() -> None:
    """ERROR_KIND_ENV 可由任务的 retry_on_env_error 或 retry_on_error 触发自动重试。"""
    assert ERROR_KIND_ENV in RETRYABLE_ERROR_KINDS
    env_only = SimpleNamespace(
        retry_on_error=False,
        max_error_retries=0,
        retry_on_env_error=True,
        max_env_retries=2,
    )
    assert _retry_limit_for(env_only, ERROR_KIND_ENV) == 2  # type: ignore[arg-type]
    err_only = SimpleNamespace(
        retry_on_error=True,
        max_error_retries=3,
        retry_on_env_error=False,
        max_env_retries=0,
    )
    assert _retry_limit_for(err_only, ERROR_KIND_ENV) == 3  # type: ignore[arg-type]


async def test_sse_frames_without_actual_answer_value_trigger_env_error_in_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSE 返回了数据帧（如 metadata / 空 delta / 空容器）但无实际取值时，保留帧且走 ENV 重试。"""
    monkeypatch.setattr(
        "agent_eval.services.adapter.target_api.assert_url_allowed",
        lambda *args, **kwargs: asyncio.sleep(0),
    )
    sse_payload = (
        b'event: metadata\ndata: {"data": {"session_id": "s-sse"}}\n\n'
        b'data: {"choices": [{"delta": {}}]}\n\n'
        b'data: {"data": {"answer": {}}}\n\n'
        b"data: null\n\n"
        b"data: []\n\n"
        b"data: [DONE]\n\n"
    )
    raw_http = (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        + f"Content-Length: {len(sse_payload)}\r\nConnection: close\r\n\r\n".encode()
        + sse_payload
    )
    server, port = await _start_raw_http_server(raw_http)
    saved_turns: list[dict[str, Any]] = []

    async def fake_save_turn(
        self: CaseExecutor, execution_id: int, data: dict[str, Any], *, progress: Any = None
    ) -> None:
        saved_turns.append(data)

    monkeypatch.setattr(CaseExecutor, "_save_turn", fake_save_turn)

    adapter = TargetApiAdapter(_env(port, is_stream=True))
    try:
        response = await adapter.chat("查询账单")
        assert response.final_answer == ""
        assert response.session_id == "s-sse"
        assert response.response_payload["mode"] == "sse"
        assert response.response_payload["frame_count"] == 3

        with pytest.raises(TargetApiError) as exc_info:
            await CaseExecutor()._persist_turn_or_raise(
                adapter=adapter,
                execution_id=105,
                progress=executor_module._RunProgress(),
                turn_index=1,
                query="查询账单",
                input_source="STATIC",
                response=response,
                session_id=response.session_id,
                rules_enabled=True,
                expected_rules=None,
            )
        assert exc_info.value.retryable is True
        assert classify_exception(exc_info.value) == ERROR_KIND_ENV
        assert len(saved_turns) == 1
        assert saved_turns[0]["response_raw"]["frame_count"] == 3
    finally:
        server.close()
        await server.wait_closed()
        await adapter.aclose()
        adapter.close()


def test_extract_final_answer_treats_empty_containers_and_blank_lists_as_none() -> None:
    """空字典、空列表、纯空白与全空匹配列表均视为无实际取值返回（None）。"""
    from agent_eval.services.adapter.extractor import extract_final_answer

    assert extract_final_answer({"data": {"answer": {}}}) is None
    assert extract_final_answer({"data": {"answer": []}}) is None
    assert extract_final_answer({"data": {"answer": "   \n"}}) is None
    assert (
        extract_final_answer(
            {"_frames": [{"answer": ""}, {"answer": None}, {"answer": {}}]},
            {"final_answer": "$._frames[*].answer"},
        )
        is None
    )
    assert extract_final_answer({"data": {"answer": 0}}) == "0"


async def test_extract_response_large_and_rules_treat_empty_values_as_none() -> None:
    """条件规则与超大报文简单路径遇到空容器/纯空白时，均视为无实际取值返回。"""
    from agent_eval.services.adapter.extraction import ExtractionContext
    from agent_eval.services.adapter.extractor import (
        EXTRACT_MAX_DOCUMENT_BYTES,
        extract_final_answer,
        extract_response,
    )

    spec = {
        "rules": [{"path": "$._frames[*].data.answer"}],
        "fallback_content": False,
    }
    ctx = ExtractionContext(
        payload={},
        frames=[{"data": {"answer": {}}}, {"data": {"answer": "   "}}],
        content="",
    )
    assert extract_final_answer(ctx, {"final_answer": spec}) is None

    huge_payload = {
        "data": {"answer": "   "},
        "padding": "x" * (EXTRACT_MAX_DOCUMENT_BYTES + 1024),
    }
    final_answer, _fields, _trace = await extract_response(
        huge_payload, {"final_answer": "$.data.answer"}
    )
    assert final_answer is None


async def test_empty_response_attempt_one_retries_and_passes_on_attempt_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端重试演练：第 1 次空返回落 ERROR(ENV) 且不跑裁判，第 2 次恢复正常则跑裁判通过。"""
    from agent_eval.services.engine.error_policy import RETRYABLE_ERROR_KINDS

    attempts_seen: list[dict[str, Any]] = []
    judge_calls = 0

    async def fake_create_execution(self: CaseExecutor, **kwargs: Any) -> tuple[int, str | None]:
        return int(kwargs["attempt_no"]), None

    async def fake_load_ctx(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            env=SimpleNamespace(
                id=1,
                secret_values=set(),
                session_mode="SERVER_RETURNED",
                telemetry_provider_id=None,
            ),
            judge_models=[SimpleNamespace(id=1, name="j", model_name="m")],
            judge_prompt="评分",
            judge_strategy="VETO",
            pass_threshold=60.0,
            simulator_model=None,
            simulator_prompt="",
            simulator_prompt_version=1,
            judge_prompt_version=1,
            self_check_prompt="",
            self_check_template_code=None,
            self_check_template_name=None,
            self_check_prompt_version=None,
        )

    class _Session:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

    call_index = 0

    class _FlakyAdapter:
        def __init__(self, env: Any) -> None:
            self.env = env
            self.sensitive_values: set[str] = set()

        async def chat(self, *args: Any, **kwargs: Any) -> TargetResponse:
            nonlocal call_index
            call_index += 1
            if call_index == 1:
                return TargetResponse(final_answer="", latency_ms=5.0, status_code=200)
            return TargetResponse(final_answer="本月账单合计 100 元。", latency_ms=8.0, status_code=200)

        async def aclose(self) -> None:
            return None

        def close(self) -> None:
            return None

    async def fake_complete(
        self: CaseExecutor, ctx: Any, snapshot: Any, conv: Any, wall_ms: float
    ) -> RunOutcome:
        nonlocal judge_calls
        judge_calls += 1
        return RunOutcome(
            status=ExecutionStatus.PASS,
            pass_flag=True,
            total_score=95.0,
            termination_status=TerminationStatus.COMPLETED,
            turns_used=len(conv.records),
            latency_ms=wall_ms,
            ttft_ms=5.0,
            simulator_tokens=0,
            judge_tokens=10,
            rule_result=None,
            judge_result={"pass": True, "total_score": 95.0},
            judges=[],
        )

    async def fake_mark_error(
        self: CaseExecutor, execution_id: int, exc: Exception, **kwargs: Any
    ) -> None:
        attempts_seen.append(
            {
                "execution_id": execution_id,
                "status": ExecutionStatus.ERROR,
                "error_kind": classify_exception(exc),
                "total_score": None,
            }
        )

    async def fake_finalize(
        self: CaseExecutor, execution_id: int, outcome: RunOutcome, ctx: Any, **kwargs: Any
    ) -> bool:
        attempts_seen.append(
            {
                "execution_id": execution_id,
                "status": outcome.status,
                "error_kind": outcome.error_kind,
                "total_score": outcome.total_score,
            }
        )
        return True

    monkeypatch.setattr(CaseExecutor, "_create_execution", fake_create_execution)
    monkeypatch.setattr(executor_module, "SessionLocal", lambda: _Session())
    monkeypatch.setattr(executor_module, "load_execution_context", fake_load_ctx)
    monkeypatch.setattr(
        CaseExecutor, "_bind_environment", lambda self, *args, **kwargs: asyncio.sleep(0)
    )
    monkeypatch.setattr(
        CaseExecutor, "_save_turn", lambda self, *args, **kwargs: asyncio.sleep(0)
    )
    monkeypatch.setattr(executor_module, "TargetApiAdapter", _FlakyAdapter)
    monkeypatch.setattr(CaseExecutor, "_complete", fake_complete)
    monkeypatch.setattr(CaseExecutor, "_finalize", fake_finalize)
    monkeypatch.setattr(CaseExecutor, "_mark_error", fake_mark_error)

    task_cfg = SimpleNamespace(
        retry_on_error=False,
        max_error_retries=0,
        retry_on_env_error=True,
        max_env_retries=2,
    )
    attempt = 0
    while True:
        attempt += 1
        exec_id = await CaseExecutor().execute(
            case_id=10,
            case_version=1,
            snapshot={"case_type": "SINGLE", "query": "本月账单多少？"},
            attempt_no=attempt,
        )
        last = attempts_seen[-1]
        assert last["execution_id"] == exec_id
        kind = last["error_kind"]
        if not kind or kind not in RETRYABLE_ERROR_KINDS:
            break
        limit = _retry_limit_for(task_cfg, kind)  # type: ignore[arg-type]
        if attempt > limit:
            break

    assert judge_calls == 1
    assert attempts_seen == [
        {"execution_id": 1, "status": ExecutionStatus.ERROR, "error_kind": ERROR_KIND_ENV, "total_score": None},
        {"execution_id": 2, "status": ExecutionStatus.PASS, "error_kind": None, "total_score": 95.0},
    ]


