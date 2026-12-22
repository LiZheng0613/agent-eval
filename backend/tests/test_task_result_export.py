"""批量任务结果 Excel / JSONL 导出单元测试（不依赖数据库）。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

from openpyxl import load_workbook

from agent_eval.api.v1 import tasks as tasks_api
from agent_eval.models.task import BatchTask
from agent_eval.schemas.task import StatusDistribution, TaskMetrics
from agent_eval.services.io.execution_excel import (
    MAX_CELL_LENGTH,
    TASK_RESULT_COLUMNS,
    build_task_results_xlsx,
)
from agent_eval.services.io.execution_jsonl import (
    DEFAULT_EXPORT_MODULES,
    JSONL_SCHEMA_NAME,
    JSONL_SCHEMA_VERSION,
    build_task_results_jsonl,
    gzip_jsonl_stream,
    parse_include_modules,
    prune_result_row,
)
from agent_eval.services.io.streaming_excel import write_task_results_workbook


def _task() -> BatchTask:
    started = datetime(2026, 1, 2, 10, 0, 0)
    return BatchTask(
        id=42,
        code="TASK-TEST-001",
        name="批量回归验收",
        description="验证导出能力",
        status="COMPLETED",
        control_state="RUNNING",
        environment_id=1,
        case_ids=[1, 2],
        total_cases=2,
        finished_cases=2,
        pass_count=1,
        fail_count=1,
        error_count=0,
        max_turns_count=0,
        concurrency=2,
        qps_limit=5.0,
        retry_on_env_error=True,
        max_env_retries=2,
        retry_on_error=True,
        max_error_retries=2,
        retry_backoff_seconds=3.0,
        enable_self_check=True,
        repeat_rounds=3,
        round_index=2,
        schedule_type="IMMEDIATE",
        schedule_active=False,
        schedule_source_id=None,
        created_by="admin",
        created_at=started,
        started_at=started,
        finished_at=started + timedelta(minutes=3),
        summary={"pass_rate": 50.0},
        error_message=None,
    )


def _metrics() -> TaskMetrics:
    distribution = StatusDistribution(PASS=1, FAIL=1)
    return TaskMetrics(
        task_id=42,
        status="COMPLETED",
        control_state="RUNNING",
        total_cases=2,
        finished_cases=2,
        progress=100.0,
        status_distribution=distribution,
        pass_rate=50.0,
        avg_ttft_ms=120.5,
        avg_latency_ms=900.0,
        p95_latency_ms=1500.0,
        avg_turns=2.0,
        simulator_tokens=300,
        judge_tokens=120,
        total_tokens=420,
        env_retry_count=0,
        retry_count=0,
        eta_seconds=None,
        elapsed_seconds=180.0,
        throughput_per_minute=0.67,
    )


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "execution_id": 1001,
        "trace_uid": "trace-1001",
        "case_id": 1,
        "case_code": "DEMO-001",
        "case_name": "账单查询",
        "case_type": "单轮",
        "priority": "P0",
        "case_status": "启用",
        "tags": "计费,账单",
        "owner": "tester",
        "dataset_version": "v1",
        "snapshot_id": "SNAP-1",
        "as_of": "2026-01",
        "grading_mode": "答案契约",
        "input_type": "清晰",
        "risk_level": "低",
        "review_status": "无需审核",
        "expected_answer": "合计 100 元",
        "description": "账单问数",
        "query": "我这个月账单多少",
        "user_goal": "获取账单",
        "source": "批量执行",
        "status": "通过",
        "status_code": "PASS",
        "pass_flag": "是",
        "total_score": 95.0,
        "termination_status": "目标达成",
        "attempt_no": 1,
        "attempt_count": 1,
        "error_kind": None,
        "root_cause": None,
        "lucky_pass": "否",
        "turns_used": 2,
        "max_turns": 5,
        "latency_ms": 850.0,
        "ttft_ms": 110.0,
        "simulator_tokens": 200,
        "judge_tokens": 80,
        "total_tokens": 280,
        "simulator_template_version": 3,
        "judge_template_version": 4,
        "grader_version": "v2",
        "environment_id": 1,
        "environment_name": "QA 环境",
        "started_at": "2026-01-02 10:00:00",
        "finished_at": "2026-01-02 10:00:01",
        "error_message": None,
        "judge_notes": "答案与事实一致",
        "final_answer": "您本月合计 100 元。",
        "rule_result": {"passed": True},
        "judge_result": {"pass": True, "notes": ["答案与事实一致"]},
        "answer_grading": {"passed": True},
        "fact_results": [{"fact": "amount", "passed": True}],
        "diagnostics": {"tool_calls": 2},
        "judges": [{"model_name": "judge-a", "pass_flag": True}],
        "turns": [
            {
                "turn": 1,
                "query": "我这个月账单多少",
                "telemetry_tracks": {
                    "session_sync": {"track_key": "session_sync", "status": "OK"}
                },
            }
        ],
        "case_snapshot": {"code": "DEMO-001", "expected_answer": "合计 100 元"},
        # 冷盘根键 telemetry（错误摘要 / 轨道元数据）
        "telemetry": {"last_error": None, "telemetry_meta": {"tracks": 1}},
    }
    row.update(overrides)
    return row


def test_build_task_results_workbook() -> None:
    content = build_task_results_xlsx(
        _task(),
        _metrics(),
        [_row(), _row(execution_id=1002, case_id=2, case_code="DEMO-002", status="失败", status_code="FAIL")],
        environment_name="QA 环境",
        scope_label="用例最新（每用例只保留最新一次尝试）",
        exported_by="admin",
        exported_at=datetime(2026, 1, 2, 11, 0, 0),
    )

    workbook = load_workbook(BytesIO(content))
    assert workbook.sheetnames == ["执行概览", "问题清单", "用例结果", "口径说明"]

    overview = workbook["执行概览"]
    overview_map = {
        overview.cell(row=row, column=1).value: overview.cell(row=row, column=2).value
        for row in range(1, overview.max_row + 1)
    }
    assert overview_map["任务编号"] == "TASK-TEST-001"
    assert overview_map["任务名称"] == "批量回归验收"
    assert overview_map["通过率(%)"] == 50.0
    assert overview_map["导出范围"] == "用例最新（每用例只保留最新一次尝试）"
    assert overview_map["明细行数"] == 2
    assert overview_map["失败追问自检"] == "是"
    assert overview_map["连续轮次总数"] == 3
    assert overview_map["当前轮次"] == 2

    # 问题清单：只含非通过 / 风险用例，一页给出定位 + 建议排查方向。
    issues = workbook["问题清单"]
    issue_headers = [cell.value for cell in issues[1]]
    assert "风险类型" in issue_headers
    assert "建议排查方向" in issue_headers
    assert "处理人（跟进）" in issue_headers
    assert issues.max_row == 2  # 仅 DEMO-002 失败
    assert (
        issues.cell(row=2, column=issue_headers.index("用例编号") + 1).value == "DEMO-002"
    )
    assert issues.cell(row=2, column=issue_headers.index("风险类型") + 1).value == "失败"

    results = workbook["用例结果"]
    headers = [cell.value for cell in results[1]]
    assert "用例编号" in headers
    assert "最终答案" in headers
    # 长JSON列只在可选的「原始明细」页，用例结果页保留关键字段。
    assert "完整轮次轨迹(JSON)" not in headers
    assert "完整用例快照(JSON)" not in headers
    assert results.max_row == 3
    assert results.cell(row=2, column=headers.index("用例编号") + 1).value == "DEMO-001"
    assert results.cell(row=3, column=headers.index("状态码") + 1).value == "FAIL"


def test_build_task_results_workbook_with_raw_sheet() -> None:
    content = build_task_results_xlsx(
        _task(),
        _metrics(),
        [_row()],
        include_raw=True,
        exported_by="admin",
    )
    workbook = load_workbook(BytesIO(content))
    assert "原始明细" in workbook.sheetnames
    raw = workbook["原始明细"]
    headers = [cell.value for cell in raw[1]]
    assert "完整轮次轨迹(JSON)" in headers
    assert "完整用例快照(JSON)" in headers
    assert "追问自检请求(JSON)" in headers
    assert raw.max_row == 2


def test_self_check_fields_exported() -> None:
    row = _row(
        self_check_status="已追问",
        self_check_status_code="DONE",
        self_check_trigger="LLM 裁决不通过",
        self_check_skip_reason=None,
        self_check_conclusion="出错位置：金额与底层数据不一致；修正方式：回查取数结果",
        self_check_session_id="sess-9dbf4c787df8",
        self_check_template="SELF_CHECK_DEFAULT@v1",
        self_check_latency_ms=62.5,
        self_check_performed_at="2026-01-02 10:00:02",
        self_check_error=None,
        self_check_notes="原对话未回填会话值；已按新会话处理",
        self_check_prompt="## Role\n你是智能客服系统…",
        self_check_request={"method": "POST", "sessionid": "sess-9dbf4c787df8"},
        self_check_response={"answer": "【自检结论】…", "intent": "SELF_CHECK"},
    )
    content = build_task_results_xlsx(_task(), _metrics(), [row], include_raw=True)
    workbook = load_workbook(BytesIO(content))
    results = workbook["用例结果"]
    headers = [cell.value for cell in results[1]]

    def value(name: str) -> object:
        return results.cell(row=2, column=headers.index(name) + 1).value

    assert value("追问自检结论") == row["self_check_conclusion"]

    # 自检完整字段在「原始明细」页。
    raw = workbook["原始明细"]
    raw_headers = [cell.value for cell in raw[1]]

    def raw_value(name: str) -> object:
        return raw.cell(row=2, column=raw_headers.index(name) + 1).value

    assert raw_value("追问自检状态") == "已追问"
    assert raw_value("追问自检触发原因") == "LLM 裁决不通过"
    assert raw_value("追问自检会话") == "sess-9dbf4c787df8"
    assert raw_value("追问自检模板") == "SELF_CHECK_DEFAULT@v1"
    assert raw_value("追问自检时延(ms)") == 62.5
    assert raw_value("追问自检时间") == "2026-01-02 10:00:02"
    assert raw_value("追问自检备注") == "原对话未回填会话值；已按新会话处理"
    assert raw_value("追问自检 Prompt(渲染后)") == "## Role\n你是智能客服系统…"
    assert '"SELF_CHECK"' in str(raw_value("追问自检响应(JSON)"))
    assert "sessionid" in str(raw_value("追问自检请求(JSON)"))

    overview = workbook["执行概览"]
    overview_map = {
        overview.cell(row=r, column=1).value: overview.cell(row=r, column=2).value
        for r in range(1, overview.max_row + 1)
    }
    assert overview_map["追问自检已追问数"] == 1
    assert overview_map["追问自检未触发数"] == 0
    assert overview_map["追问自检失败数"] == 0


def test_annotation_fields_exported() -> None:
    row = _row(
        status="失败",
        status_code="FAIL",
        pass_flag="否",
        manual_issue_type="系统问题",
        manual_root_cause="取数工具缺表",
        manual_note="已确认底层视图未同步，提单 DEF-001",
        marked_by="tester",
        marked_at="2026-01-02 12:00:00",
    )
    content = build_task_results_xlsx(
        _task(), _metrics(), [row], include_raw=True
    )
    workbook = load_workbook(BytesIO(content))

    results = workbook["用例结果"]
    headers = [cell.value for cell in results[1]]
    assert "人工问题归属" in headers
    assert "人工根因" in headers
    assert "人工标记说明" in headers
    assert results.cell(row=2, column=headers.index("人工问题归属") + 1).value == "系统问题"
    assert results.cell(row=2, column=headers.index("人工根因") + 1).value == "取数工具缺表"
    assert results.cell(row=2, column=headers.index("标记人") + 1).value == "tester"

    issues = workbook["问题清单"]
    issue_headers = [cell.value for cell in issues[1]]
    assert issue_headers.index("人工根因") == issue_headers.index("失败根因") + 2
    assert issues.cell(row=2, column=issue_headers.index("人工根因") + 1).value == "取数工具缺表"

    raw = workbook["原始明细"]
    raw_headers = [cell.value for cell in raw[1]]
    assert raw.cell(row=2, column=raw_headers.index("人工标记说明") + 1).value == row["manual_note"]

    content_jsonl = build_task_results_jsonl(_task(), _metrics(), [row])
    record = _parse_jsonl(content_jsonl)[1]
    assert record["manual_issue_type"] == "系统问题"
    assert record["manual_root_cause"] == "取数工具缺表"
    assert record["manual_note"] == row["manual_note"]
    assert record["marked_by"] == "tester"
    assert record["marked_at"] == "2026-01-02 12:00:00"


async def test_task_result_rows_uses_cursor_pagination(monkeypatch) -> None:
    """流式行生成器按 after_id + limit 分批取数，不会一次取全量。"""
    calls: list[tuple[int, int | None]] = []

    def _record(execution_id: int) -> SimpleNamespace:
        return SimpleNamespace(id=execution_id, turns=[])

    async def fake_load(db, task, *, latest_per_case, after_id=0, limit=None, verdict_condition=None):
        calls.append((after_id, limit))
        if after_id == 0:
            return [_record(1), _record(2)]
        if after_id == 2:
            return [_record(3)]
        return []

    async def fake_context(db, task, records):
        return tasks_api._ResultContext({}, {}, {}, {})

    async def fake_hydrate(db, records) -> None:
        return None

    def fake_rows(task, records, context, *, compact=False):
        return [{"execution_id": record.id} for record in records]

    monkeypatch.setattr(tasks_api, "_load_task_records", fake_load)
    monkeypatch.setattr(tasks_api, "_build_result_context", fake_context)
    monkeypatch.setattr(tasks_api, "hydrate_execution_records", fake_hydrate)
    monkeypatch.setattr(tasks_api, "_build_result_rows", fake_rows)
    rows = [
        row
        async for row in tasks_api.iter_task_result_rows(
            None, _task(), latest_per_case=True, batch_size=2
        )
    ]
    assert [row["execution_id"] for row in rows] == [1, 2, 3]
    # 第二批已不足 batch_size，生成器停止，不再发出空查询。
    assert calls == [(0, 2), (2, 2)]


async def test_task_result_rows_hydrates_in_byte_budget_chunks(monkeypatch) -> None:
    """单批内按冷盘解压体积切 hydrate 子批：重型 Trace 不再整批同时解压驻留。

    模拟 5 条执行、每条 Trace 解压 30MB、预算 100MB：应切成 3 + 2 两个子批，
    hydrate 每子批调用一次，行顺序与游标分页结果一致。
    """
    from agent_eval.core.config import settings
    from agent_eval.services.storage import hydrate as hydrate_module

    records = [
        SimpleNamespace(
            id=index,
            trace_blob_ref=f"p7/exec_{index}.json.zst",
            project_id=7,
            turns=[
                SimpleNamespace(turn_index=0, request_payload=None, response_raw=None)
            ],
        )
        for index in range(1, 6)
    ]
    hydrated_batches: list[list[int]] = []

    async def fake_load(db, task, *, latest_per_case, after_id=0, limit=None, verdict_condition=None):
        return records if after_id == 0 else []

    async def fake_context(db, task, recs):
        return tasks_api._ResultContext({}, {}, {}, {})

    async def fake_estimate(*, project_id, ref, domain_code=None, stage=None):
        assert project_id == 7
        return 30 * 1024 * 1024

    async def tracking_hydrate(db, recs) -> None:
        hydrated_batches.append([record.id for record in recs])
        for record in recs:
            for turn in record.turns:
                turn.request_payload = {"execution_id": record.id}

    def fake_rows(task, recs, context, *, compact=False):
        return [
            {"execution_id": record.id, "payload": record.turns[0].request_payload}
            for record in recs
        ]

    monkeypatch.setattr(settings, "export_hydrate_budget_bytes", 100 * 1024 * 1024)
    monkeypatch.setattr(hydrate_module.trace_store, "estimate_decompressed_size", fake_estimate)
    monkeypatch.setattr(tasks_api, "_load_task_records", fake_load)
    monkeypatch.setattr(tasks_api, "_build_result_context", fake_context)
    monkeypatch.setattr(tasks_api, "hydrate_execution_records", tracking_hydrate)
    monkeypatch.setattr(tasks_api, "_build_result_rows", fake_rows)

    rows = [
        row
        async for row in tasks_api.iter_task_result_rows(
            None, _task(), latest_per_case=True, batch_size=500
        )
    ]
    assert [row["execution_id"] for row in rows] == [1, 2, 3, 4, 5]
    # 30×3=90MB ≤ 100MB，第 4 条会超预算 → 切批；子批按顺序各 hydrate 一次。
    assert hydrated_batches == [[1, 2, 3], [4, 5]]
    # 回归：回填值挂在 ORM 对象上，子批建行后必须被清掉，否则整批列表/会话仍引用着已产出子批的内存。
    assert all(
        turn.request_payload is None for record in records for turn in record.turns
    )


async def test_streaming_task_results_workbook_flushes_each_row_before_next(
    tmp_path, monkeypatch
) -> None:
    """Excel 导出逐行落盘，不缓存整批重型行，避免大 Trace 任务内存超限。"""
    from agent_eval.services.io import streaming_excel

    appended: list[int] = []
    original_append_row = streaming_excel._append_row

    def tracking_append_row(sheet, columns, values, **kwargs):
        appended.append(1)
        return original_append_row(sheet, columns, values, **kwargs)

    monkeypatch.setattr(streaming_excel, "_append_row", tracking_append_row)
    observed: list[int] = []

    async def rows():
        baseline = len(appended)
        for index in range(4):
            yield _row(
                execution_id=2000 + index,
                case_id=index + 1,
                case_code=f"DEMO-{index + 1:03d}",
            )
            observed.append(len(appended) - baseline)

    path = tmp_path / "stream_flush.xlsx"
    await write_task_results_workbook(
        str(path),
        _task(),
        _metrics(),
        rows(),
        environment_name="QA 环境",
        scope_label="用例最新",
        exported_by="admin",
        exported_at=datetime(2026, 1, 2, 11, 0, 0),
        include_raw=True,
        total_rows=4,
    )
    # 每行写入「用例结果 + 原始明细」两张表后才拉取下一行（旧实现缓存 200 行时这里全为 0）。
    assert observed == [2, 4, 6, 8]


async def test_streaming_task_results_workbook(tmp_path) -> None:
    """大数据量 write-only 导出仍保留核心工作表、列与序号。"""

    async def rows():
        yield _row()
        yield _row(
            execution_id=1002,
            case_id=2,
            case_code="DEMO-002",
            status="失败",
            status_code="FAIL",
            pass_flag="否",
        )

    path = tmp_path / "stream.xlsx"
    await write_task_results_workbook(
        str(path),
        _task(),
        _metrics(),
        rows(),
        environment_name="QA 环境",
        scope_label="用例最新",
        exported_by="admin",
        exported_at=datetime(2026, 1, 2, 11, 0, 0),
        include_raw=True,
        total_rows=2,
    )
    workbook = load_workbook(path)
    assert workbook.sheetnames == [
        "执行概览",
        "问题清单",
        "用例结果",
        "原始明细",
        "口径说明",
    ]
    results = workbook["用例结果"]
    headers = [cell.value for cell in results[1]]
    assert results.max_row == 3
    assert results.cell(row=3, column=headers.index("用例编号") + 1).value == "DEMO-002"
    assert results["A2"].value == 1
    assert results["A3"].value == 2

    issues = workbook["问题清单"]
    assert issues.max_row == 2
    assert issues["A2"].value == 1


def test_build_task_results_workbook_without_rows() -> None:
    content = build_task_results_xlsx(
        _task(),
        _metrics(),
        [],
        exported_by="admin",
        exported_at=datetime(2026, 1, 2, 11, 0, 0),
    )
    workbook = load_workbook(BytesIO(content))
    results = workbook["用例结果"]
    assert results.max_row == 1
    assert results.cell(row=1, column=1).value == "序号"


def test_long_json_is_truncated_to_excel_limit() -> None:
    content = build_task_results_xlsx(
        _task(),
        _metrics(),
        [_row(final_answer="长" * 40000, case_snapshot={"payload": "大" * 40000})],
        include_raw=True,
        exported_by="admin",
    )
    workbook = load_workbook(BytesIO(content))
    results = workbook["用例结果"]
    headers = [cell.value for cell in results[1]]
    answer = results.cell(row=2, column=headers.index("最终答案") + 1).value
    assert len(answer) <= MAX_CELL_LENGTH
    assert answer.endswith("…(已截断)")
    raw = workbook["原始明细"]
    raw_headers = [cell.value for cell in raw[1]]
    snapshot = raw.cell(row=2, column=raw_headers.index("完整用例快照(JSON)") + 1).value
    assert len(snapshot) <= MAX_CELL_LENGTH
    assert snapshot.endswith("…(已截断)")


def test_formula_like_text_is_stored_as_string() -> None:
    content = build_task_results_xlsx(
        _task(),
        _metrics(),
        [_row(final_answer="=1+1", case_name="@SUM(A1)")],
        exported_by="admin",
    )
    workbook = load_workbook(BytesIO(content))
    results = workbook["用例结果"]
    headers = [cell.value for cell in results[1]]
    answer = results.cell(row=2, column=headers.index("最终答案") + 1).value
    case_name = results.cell(row=2, column=headers.index("用例名称") + 1).value
    assert answer == "'=1+1"
    assert case_name == "'@SUM(A1)"


def _parse_jsonl(content: bytes) -> list[dict[str, object]]:
    text = content.decode("utf-8")
    assert text.endswith("\n")
    return [json.loads(line) for line in text.splitlines()]


def test_build_task_results_jsonl_meta_and_rows() -> None:
    content = build_task_results_jsonl(
        _task(),
        _metrics(),
        [_row(), _row(execution_id=1002, case_id=2, case_code="DEMO-002")],
        environment_name="QA 环境",
        scope_label="用例最新（每用例只保留最新一次尝试）",
        exported_by="admin",
        exported_at=datetime(2026, 1, 2, 11, 0, 0),
    )
    records = _parse_jsonl(content)

    meta = records[0]
    assert meta["kind"] == "meta"
    assert meta["schema"] == JSONL_SCHEMA_NAME
    assert meta["schema_version"] == JSONL_SCHEMA_VERSION
    assert meta["task_code"] == "TASK-TEST-001"
    assert meta["environment_name"] == "QA 环境"
    assert meta["row_count"] == 2
    assert meta["exported_by"] == "admin"

    rows = records[1:]
    assert [row["seq"] for row in rows] == [1, 2]
    assert rows[0]["execution_id"] == 1001
    assert rows[1]["execution_id"] == 1002
    # 行字段与 Excel 列完全对齐，方便逐列对照。
    column_keys = {key for key, _label, _width in TASK_RESULT_COLUMNS}
    assert column_keys <= set(rows[0].keys())
    # dict/list 保持原生嵌套结构，不序列化成字符串。
    assert rows[0]["turns"] == _row()["turns"]
    assert rows[0]["turns"][0]["telemetry_tracks"]["session_sync"]["status"] == "OK"
    assert rows[0]["telemetry"]["telemetry_meta"]["tracks"] == 1
    assert rows[0]["judge_result"]["pass"] is True
    assert rows[0]["case_snapshot"]["code"] == "DEMO-001"


def test_build_task_results_jsonl_keeps_extra_row_fields() -> None:
    row = _row(self_check_status_code="DONE")
    content = build_task_results_jsonl(_task(), _metrics(), [row])
    records = _parse_jsonl(content)
    # 不在 Excel 列清单内的字段也完整保留。
    assert records[1]["self_check_status_code"] == "DONE"


def test_prune_result_row_keeps_cold_telemetry_by_default() -> None:
    """默认裁剪（summary,turns,tools,judge）必须保留冷盘遥测字段。"""
    record = {"kind": "row", "seq": 1, **_row()}
    pruned = prune_result_row(record, DEFAULT_EXPORT_MODULES)
    assert pruned["telemetry"]["telemetry_meta"]["tracks"] == 1
    assert pruned["turns"][0]["telemetry_tracks"]["session_sync"]["status"] == "OK"


def test_turn_payload_keeps_cold_telemetry_tracks() -> None:
    """ARCH-006：单笔执行详情有的轮次遥测轨道，批量任务导出行不得丢失。"""
    turn = SimpleNamespace(
        turn_index=1,
        input_source="USER",
        query="我这个月账单多少",
        simulator_thought=None,
        simulator_status=None,
        hidden_context_released=None,
        rendered_prompt=None,
        request_payload=None,
        response_raw=None,
        final_answer=None,
        session_id=None,
        intent=None,
        generated_sql=None,
        api_params=None,
        raw_db_data=None,
        tool_calls=None,
        evidence=None,
        ttft_ms=None,
        latency_ms=None,
        rule_check=None,
        simulator_prompt_tokens=0,
        simulator_completion_tokens=0,
        created_at=None,
        telemetry_tracks={
            "session_sync": {"track_key": "session_sync", "status": "OK"}
        },
    )
    payload = tasks_api._turn_payload(turn)
    assert payload["telemetry_tracks"]["session_sync"]["status"] == "OK"


def test_build_task_results_jsonl_not_truncated() -> None:
    # 同样的超长输入：Excel 会截断到 32000，JSONL 必须一字不差地保留。
    long_answer = "长" * 40000
    long_payload = {"payload": "大" * 40000}
    excel_content = build_task_results_xlsx(
        _task(),
        _metrics(),
        [_row(final_answer=long_answer, case_snapshot=long_payload)],
        exported_by="admin",
    )
    jsonl_content = build_task_results_jsonl(
        _task(),
        _metrics(),
        [_row(final_answer=long_answer, case_snapshot=long_payload)],
        exported_by="admin",
    )

    workbook = load_workbook(BytesIO(excel_content))
    results = workbook["用例结果"]
    headers = [cell.value for cell in results[1]]
    excel_answer = results.cell(row=2, column=headers.index("最终答案") + 1).value
    assert len(str(excel_answer)) <= MAX_CELL_LENGTH

    row = _parse_jsonl(jsonl_content)[1]
    assert row["final_answer"] == long_answer
    assert row["case_snapshot"] == long_payload


def test_build_task_results_jsonl_without_rows() -> None:
    content = build_task_results_jsonl(
        _task(),
        _metrics(),
        [],
        exported_by="admin",
        exported_at=datetime(2026, 1, 2, 11, 0, 0),
    )
    records = _parse_jsonl(content)
    assert len(records) == 1
    assert records[0]["kind"] == "meta"
    assert records[0]["row_count"] == 0


def test_build_task_results_jsonl_no_mojibake() -> None:
    """导出的 JSONL 必须是明文 UTF-8 中文，无转义、无 BOM、可无损往返。"""
    content = build_task_results_jsonl(
        _task(),
        _metrics(),
        [_row(final_answer="您本月合计 100 元。", case_name="账单查询-中文用例")],
        exported_by="管理员",
    )

    # 1) 原始字节里就是真 UTF-8 中文，而不是 \uXXXX 转义（防止编辑器里看到一堆转义）。
    assert "您本月合计 100 元。".encode() in content
    assert "账单查询-中文用例".encode() in content
    assert "\\u" not in content.decode("utf-8")

    # 2) 无 BOM：jq / pandas 等按行解析的工具不会被首行字节顺序标记破坏。
    assert not content.startswith(b"\xef\xbb\xbf")

    # 3) 整体可无损 UTF-8 解码，且逐行往返后内容一致（防止半截字符/坏字节）。
    text = content.decode("utf-8")
    records = [json.loads(line) for line in text.splitlines()]
    row = records[1]
    assert row["final_answer"] == "您本月合计 100 元。"
    assert row["case_name"] == "账单查询-中文用例"
    assert records[0]["exported_by"] == "管理员"



def test_parse_include_modules_and_prune_raw_sse_frames() -> None:
    modules = parse_include_modules(None)
    assert modules == frozenset({"summary", "turns", "tools", "judge"})
    assert parse_include_modules("all") == frozenset(
        {"summary", "turns", "tools", "judge", "raw"}
    )
    row = {
        "kind": "row",
        "seq": 1,
        "execution_id": 1001,
        "final_answer": "ok",
        "judge_result": {"pass": True},
        "case_snapshot": {"big": "x"},
        "turns": [
            {
                "turn": 1,
                "query": "q",
                "tool_calls": [{"kind": "SQL"}],
                "request_payload": {"raw": 1},
                "response_raw": {"raw": 2},
            }
        ],
    }
    pruned = prune_result_row(row, modules)
    assert pruned["execution_id"] == 1001
    assert pruned["judge_result"] == {"pass": True}
    assert "case_snapshot" not in pruned
    assert pruned["turns"][0]["tool_calls"] == [{"kind": "SQL"}]
    assert "request_payload" not in pruned["turns"][0]
    assert "response_raw" not in pruned["turns"][0]

    raw = prune_result_row(row, parse_include_modules("raw"))
    assert raw["case_snapshot"] == {"big": "x"}
    assert raw["turns"][0]["request_payload"] == {"raw": 1}


def test_gzip_jsonl_stream_roundtrip() -> None:
    import asyncio
    import gzip

    async def source():
        yield '{"kind": "meta"}\n'
        yield '{"kind": "row", "seq": 1}\n'

    async def collect():
        chunks = []
        async for chunk in gzip_jsonl_stream(source()):
            chunks.append(chunk)
        return b"".join(chunks)

    compressed = asyncio.run(collect())
    assert compressed.startswith(b"\x1f\x8b")
    text = gzip.decompress(compressed).decode("utf-8")
    assert text.splitlines()[0] == '{"kind": "meta"}'
    assert len(text.splitlines()) == 2
