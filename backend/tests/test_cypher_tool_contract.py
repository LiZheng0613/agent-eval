"""Cypher 执行器工具 mock 契约测试。"""

from __future__ import annotations

import pytest
from httpx import ASGITransport

from billing_qa.services.capability.executors.base import CapabilityExecutorError
from billing_qa.services.capability.executors.cypher_tool import (
    ERROR_CODES,
    CypherToolExecutor,
)
from tests.mocks import cypher_tool_mock as mock


@pytest.fixture(autouse=True)
def _reset_mock_state() -> None:
    mock.reset_state()


def _executor() -> CypherToolExecutor:
    return CypherToolExecutor(
        "http://tool.local",
        timeout_seconds=2,
        max_rows=50,
        transport=ASGITransport(app=mock.app),
    )


async def test_execute_returns_rows_and_logs() -> None:
    executor = _executor()
    result = await executor.execute(
        "MATCH (b:Bill) RETURN b.amount AS amount",
        {"__rows": [{"amount": 123.45}], "__columns": [{"name": "amount", "type": "float"}]},
        session_id="s1",
    )
    assert result.columns == ["amount"]
    assert result.rows == [{"amount": 123.45}]
    assert result.row_count == 1
    assert result.executor_version == "mock-0.1"

    entries = await executor.logs(session_id="s1", since_seq=0)
    assert len(entries) == 1
    assert entries[0].kind == "CYPHER"
    assert entries[0].rows == 1

    entries = await executor.logs(session_id="s1", since_seq=1)
    assert entries == []


async def test_health_and_meta() -> None:
    executor = _executor()
    assert (await executor.health())["status"] == "UP"
    meta = await executor.meta()
    assert meta["version"] == "mock-0.1"
    assert meta["limits"]["max_rows"] == 200


async def test_row_limit_truncation() -> None:
    executor = _executor()
    result = await executor.execute(
        "MATCH (n) RETURN n",
        {"__rows": [{"n": index} for index in range(100)], "__truncate": True},
    )
    assert result.truncated
    assert result.row_count == 50


@pytest.mark.parametrize("code", sorted(ERROR_CODES))
async def test_all_contract_error_codes_are_mapped(code: str) -> None:
    executor = _executor()
    with pytest.raises(CapabilityExecutorError) as captured:
        await executor.execute("MATCH (n) RETURN n", {"__error": code})
    assert captured.value.code == code
    assert captured.value.retryable == ERROR_CODES[code]["retryable"]


async def test_platform_side_read_only_guard() -> None:
    executor = _executor()
    for forbidden_query in (
        "CREATE (n:Bill) RETURN n",
        "CALL `apoc`.`cypher`.`run`('CREATE (n)', {})",
        "CALL apoc . do . when(true, 'CREATE (n)', '', {})",
        "CALL `dbms`.`security`.`createUser`('x', 'y')",
    ):
        with pytest.raises(CapabilityExecutorError) as captured:
            # 平台侧第一道防线，不会发出 HTTP 请求
            await executor.execute(forbidden_query)
        assert captured.value.code == "QUERY_FORBIDDEN", forbidden_query


async def test_read_only_guard_allows_match_with_write_word_in_string() -> None:
    executor = _executor()
    result = await executor.execute(
        "MATCH (n:Bill) WHERE n.name = 'CREATE' RETURN n.name AS name",
        {"__rows": [{"name": "CREATE"}]},
    )
    assert result.rows == [{"name": "CREATE"}]


@pytest.mark.parametrize(
    "query",
    [
        "MATCH (n) RETURN n.set, n.delete, n.start, n.stop",
        "MATCH (n) WHERE n.set = 1 RETURN n.start AS s",
        "RETURN n.merge AS merged, n.create AS created",
    ],
)
def test_dot_properties_named_like_write_keywords_are_allowed(query: str) -> None:
    """m-04：``n.set`` / ``n.delete`` 等合法只读属性不得被 ``\\bSET\\b`` 误杀。"""
    from billing_qa.services.capability.executors.cypher_tool import ensure_read_only

    ensure_read_only(query)


@pytest.mark.parametrize(
    "query",
    [
        "MATCH (n) SET n.x = 1 RETURN n",
        "MATCH (n) DELETE n",
        "MERGE (n:Bill {id: 1}) RETURN n",
        "MATCH (n) REMOVE n.x RETURN n",
        "MATCH (n) DETACH DELETE n",
    ],
)
def test_real_write_clauses_are_still_forbidden(query: str) -> None:
    """m-04：点属性占位化后，真正的写子句仍必须严格拦截。"""
    from billing_qa.services.capability.executors.cypher_tool import ensure_read_only

    with pytest.raises(CapabilityExecutorError) as captured:
        ensure_read_only(query)
    assert captured.value.code == "QUERY_FORBIDDEN", query


@pytest.mark.parametrize(
    "query",
    [
        # 反引号内嵌 // 被旧实现误当行注释起点，其后的 SET 被整段擦除
        "MATCH (n:`x//`) SET n.p = 1",
        "MATCH (n:`a'b`) DETACH DELETE n RETURN `c'`",
        'MATCH (n:`a"b`) SET n.q = "x" RETURN n',
        "MATCH (n:`/*`) REMOVE n.p RETURN `]`",
        "MATCH (n) RETURN n // SET x = 1",
    ],
)
async def test_backtick_identifier_bypasses_are_forbidden(query: str) -> None:
    """P0-02：反引号标识符内含注释 / 引号字符不得导致后续写关键字被擦除。"""
    executor = _executor()
    if query.endswith("RETURN n // SET x = 1"):
        # 纯注释内的 SET 不应被拒绝（合法只读查询）
        result = await executor.execute(query, {"__rows": [{"n": 1}]})
        assert result.row_count == 1
        return
    with pytest.raises(CapabilityExecutorError) as captured:
        await executor.execute(query)
    assert captured.value.code == "QUERY_FORBIDDEN", query


@pytest.mark.parametrize(
    "query",
    [
        "MATCH (n:`unterminated) RETURN n",
        "MATCH (n) WHERE n.name = 'unterminated RETURN n",
        'MATCH (n) WHERE n.name = "unterminated RETURN n',
        "MATCH (n) RETURN n /* unterminated block comment",
        "MATCH (n) /* unterminated /* nested RETURN n",
    ],
)
async def test_unterminated_tokens_are_rejected(query: str) -> None:
    """未闭合的反引号 / 引号 / 块注释一律 fail-closed。"""
    executor = _executor()
    with pytest.raises(CapabilityExecutorError) as captured:
        await executor.execute(query)
    assert captured.value.code == "QUERY_FORBIDDEN", query


@pytest.mark.parametrize(
    "query",
    [
        "CALL apoc.util.sleep(5000)",
        "CALL apoc.log.stream()",
        "CALL `apoc`.`util`.`sleep`(1000)",
        "CALL apoc . util . sleep(1000)",
        "CALL apoc.monitor.kernel()",
        "CALL apoc.stats.degrees()",
        "CALL apoc.cypher.run('MATCH (n) RETURN n', {})",
        "CALL apoc.do.when(true, 'x', 'y', {})",
        "CALL apoc.export.json.all('/tmp/x.json', {})",
        "CALL apoc.load.json('http://169.254.169.254/')",
        "CALL apoc.meta.nodes.create(['X'])",
        "CALL apoc.path.create(n, m)",
        "CALL dbms.security.createUser('x', 'y')",
        "CALL db.index.fulltext.createNodeIndex('x', ['y'])",
        "CALL `db`.`index`.`fulltext`.`createNodeIndex`('x', ['y'])",
        "CALL db.index.createNodeIndex('x', ['y'])",
        "CALL unknown.vendor.procedure()",
        "CALL gds.graph.project('g', 'N', 'R')",
        "CALL",
    ],
)
async def test_call_is_default_deny_for_non_readonly_procedures(query: str) -> None:
    """CALL 过程默认拒绝：仅只读白名单命名空间放行，util/log/monitor/stats/cypher/do/export/load 等全部阻断。"""
    executor = _executor()
    with pytest.raises(CapabilityExecutorError) as captured:
        await executor.execute(query)
    assert captured.value.code == "QUERY_FORBIDDEN", query


@pytest.mark.parametrize(
    "query",
    [
        "CALL db.index.query('idx', 'q') YIELD node RETURN node",
        "CALL `apoc`.`path`.`subgraphAll`(0, {}) YIELD nodes RETURN nodes",
        "CALL apoc.algo.pageRank(null) YIELD node, score RETURN node, score",
        "CALL apoc . meta . graph() YIELD nodes RETURN nodes",
        "CALL db.labels() YIELD label RETURN label",
    ],
)
async def test_readonly_procedure_whitelist_is_allowed(query: str) -> None:
    from billing_qa.services.capability.executors.cypher_tool import ensure_read_only

    ensure_read_only(query)


async def test_call_subquery_depth_is_bounded_and_writes_inside_are_rejected() -> None:
    from billing_qa.services.capability.executors.cypher_tool import ensure_read_only

    ensure_read_only("MATCH (n) CALL { WITH n MATCH (m) RETURN m } RETURN n")
    nested = "MATCH (n) " + "CALL { WITH n " * 5 + "MATCH (m) RETURN m" + " }" * 5 + " RETURN n"
    with pytest.raises(CapabilityExecutorError) as captured:
        ensure_read_only(nested)
    assert captured.value.code == "QUERY_FORBIDDEN"
    # 子查询内部的写关键字同样被拒绝
    with pytest.raises(CapabilityExecutorError) as captured:
        ensure_read_only("MATCH (n) CALL { WITH n SET n.p = 1 RETURN n } RETURN n")
    assert captured.value.code == "QUERY_FORBIDDEN"


async def test_query_length_limit_is_enforced() -> None:
    from billing_qa.services.capability.executors.cypher_tool import (
        MAX_QUERY_CHARS,
        ensure_read_only,
    )

    with pytest.raises(CapabilityExecutorError) as captured:
        ensure_read_only("MATCH (n) WHERE n.x = '" + "a" * MAX_QUERY_CHARS + "' RETURN n")
    assert captured.value.code == "INVALID_REQUEST"


async def test_backtick_labels_in_readonly_queries_still_pass() -> None:
    """合法只读查询含反引号标签 / 带点与斜杠的标识符时不受影响。"""
    from billing_qa.services.capability.executors.cypher_tool import ensure_read_only

    ensure_read_only("MATCH (n:`Bill//Item`) WHERE n.`amount(含税)` > 10 RETURN n.`a.b` AS x")
    ensure_read_only("MATCH (n:`it's`) RETURN n.`say \"hi\"` AS x")
    executor = _executor()
    result = await executor.execute(
        "MATCH (n:`x//`) RETURN n.name AS name", {"__rows": [{"name": 1}]}
    )
    assert result.row_count == 1
