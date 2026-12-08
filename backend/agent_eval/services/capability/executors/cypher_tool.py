"""客户 Cypher 执行器工具客户端。

契约 v0.1（已冻结）：
- ``POST /execute`` 执行参数化 Cypher
- ``GET  /logs``    按 session_id 增量拉取工具调用日志
- ``GET  /health``  探活
- ``GET  /meta``    版本与限额元信息

平台侧只做只读白名单校验，工具侧再做一次只读校验，双层防护。
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from agent_eval.core.logging import get_logger
from agent_eval.core.net_guard import assert_url_allowed, safe_client_kwargs
from agent_eval.services.capability.executors.base import (
    BaseCapabilityExecutor,
    CapabilityExecutorError,
    ExecutionResult,
    ToolLogEntry,
)

logger = get_logger(__name__)

#: 工具契约错误码（九种）
ERROR_CODES: dict[str, dict[str, Any]] = {
    "INVALID_REQUEST": {"status": 422, "retryable": False, "message": "请求格式不合法"},
    "PARAM_MISSING": {"status": 422, "retryable": False, "message": "缺少必填参数"},
    "QUERY_SYNTAX": {"status": 422, "retryable": False, "message": "Cypher 语法错误"},
    "QUERY_FORBIDDEN": {"status": 403, "retryable": False, "message": "查询被只读策略拒绝"},
    "TIMEOUT": {"status": 504, "retryable": True, "message": "查询超时"},
    "TOOL_UNAVAILABLE": {"status": 502, "retryable": True, "message": "执行器不可用"},
    "ROW_LIMIT_EXCEEDED": {"status": 422, "retryable": False, "message": "返回行数超过上限"},
    "SESSION_NOT_FOUND": {"status": 404, "retryable": False, "message": "会话不存在"},
    "INTERNAL_ERROR": {"status": 502, "retryable": True, "message": "执行器内部错误"},
}

#: 只读白名单：出现写操作/DDL/管理语句直接拒绝（平台侧第一道防线）
_WRITE_KEYWORDS = re.compile(
    r"\b("
    r"CREATE|MERGE|DELETE|DETACH\s+DELETE|SET|REMOVE|DROP|"
    r"ALTER|GRANT|REVOKE|DENY|TERMINATE|STOP|START|"
    r"LOAD\s+CSV|FOREACH|IN\s+TRANSACTIONS"
    r")\b",
    re.IGNORECASE,
)
_ALLOWED_STARTS = ("MATCH", "OPTIONAL MATCH", "RETURN", "WITH", "UNWIND", "CALL")
#: m-04：点号后的属性标识符（如 ``n.set`` / ``n.delete``）不是写子句关键字，
#: 扫描写关键字前先替换为无害占位符，避免 ``\bSET\b`` 误杀合法只读属性。
_DOT_PROPERTY = re.compile(r"(?<=\.)[A-Za-z_][A-Za-z0-9_]*")

#: 查询文本长度上限（防止超大输入拖垮分词器与工具侧解析）
MAX_QUERY_CHARS = 32 * 1024
#: `CALL { ... }` 子查询最大嵌套深度
MAX_CALL_SUBQUERY_DEPTH = 3

#: 允许通过 CALL 调用的只读过程命名空间（默认拒绝：不在白名单内的一律 QUERY_FORBIDDEN）。
#: 每项为「点分命名空间前缀」，匹配时忽略大小写与点两侧空白。
_READONLY_PROCEDURE_NAMESPACES: tuple[str, ...] = (
    # 内建只读过程
    "db.index.query",
    "db.index.fulltext.querynodes",
    "db.index.fulltext.queryrelationships",
    "db.index.vector.querynodes",
    "db.index.vector.queryrelationships",
    "db.index.list",
    "db.labels",
    "db.relationshipTypes",
    "db.propertyKeys",
    "dbms.components",
    # 图遍历 / 路径（纯读）
    "apoc.path.subgraphall",
    "apoc.path.subgraphnodes",
    "apoc.path.expandconfig",
    "apoc.path.spanningtree",
    "apoc.path.spanningtreeminmax",
    "apoc.path.combine",
    "apoc.path.resolve",
    # 算法（纯计算，不写图）
    "apoc.algo",
    # 元数据读取（apoc.meta.nodes.* 为写操作，单独在下方阻断）
    "apoc.meta",
    # 纯函数工具（无副作用）
    "apoc.text",
    "apoc.number",
    "apoc.date",
    "apoc.time",
    "apoc.temporal",
    "apoc.map",
    "apoc.coll",
    "apoc.math",
    "apoc.convert",
    "apoc.hash",
    "apoc.json",
    "apoc.any",
    "apoc.scoring",
    "apoc.spatial",
    "apoc.label",
    "apoc.rel",
    "apoc.node",
    "apoc.version",
    "apoc.help",
)
#: 即使命中上述命名空间也必须阻断的高危子命名空间 / 过程
_BLOCKED_PROCEDURE_NAMESPACES: tuple[str, ...] = (
    "apoc.util",
    "apoc.log",
    "apoc.monitor",
    "apoc.stats",
    "apoc.cypher",
    "apoc.do",
    "apoc.when",
    "apoc.case",
    "apoc.periodic",
    "apoc.export",
    "apoc.load",
    "apoc.import",
    "apoc.create",
    "apoc.merge",
    "apoc.atomic",
    "apoc.trigger",
    "apoc.ttl",
    "apoc.schema",
    "apoc.systemdb",
    "apoc.custom",
    "apoc.graph",
    "apoc.nodes",
    "apoc.relationships",
    "apoc.refactor",
    "apoc.meta.nodes",
    "apoc.path.create",
    "apoc.path.createall",
    "dbms.security",
    "dbms.procedures",
    "dbms.functions",
    "db.index.fulltext.create",
    "db.index.fulltext.drop",
    "db.index.vector.create",
    "db.index.vector.drop",
    "db.index.create",
    "db.index.drop",
)
_PROCEDURE_NAME_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CALL_KEYWORD = re.compile(r"\bCALL\b", re.IGNORECASE)


class _UnbalancedQueryError(ValueError):
    """查询中存在未闭合的引号 / 反引号 / 块注释。"""


def _scan_query(query: str) -> tuple[str, list[tuple[int, int]]]:
    """单遍左到右状态机分词器（P0-02）。

    一次遍历内按当前位置统一识别五类 token：

    * ``/* ... *`` 块注释、``// ...`` 行注释 → 替换为空格；
    * ``'...'`` / ``"..."`` 字符串（处理 ``\\'`` 转义与 ``''`` 双写）→ 替换为空格；
    * `` `...` `` 反引号标识符（处理 ```` `` ```` 双写）→ 替换为安全占位符 ``_bt_``，
      其内部字符绝不被视为注释 / 引号起点；同时记录原文区间供过程名校验解包。

    未闭合的引号 / 反引号 / 块注释直接抛出 :class:`_UnbalancedQueryError`（fail-closed）。
    """
    out: list[str] = []
    identifiers: list[tuple[int, int]] = []
    i, n = 0, len(query)
    while i < n:
        ch = query[i]
        nxt = query[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "*":
            end = query.find("*/", i + 2)
            if end == -1:
                raise _UnbalancedQueryError("块注释 /* 未闭合")
            out.append(" ")
            i = end + 2
            continue
        if ch == "/" and nxt == "/":
            newline = query.find("\n", i + 2)
            out.append(" ")
            i = n if newline == -1 else newline
            continue
        if ch in ("'", '"'):
            j = i + 1
            while True:
                if j >= n:
                    raise _UnbalancedQueryError("字符串字面量未闭合")
                c = query[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == ch:
                    if j + 1 < n and query[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            out.append(" ")
            i = j + 1
            continue
        if ch == "`":
            j = i + 1
            while True:
                if j >= n:
                    raise _UnbalancedQueryError("反引号标识符未闭合")
                if query[j] == "`":
                    if j + 1 < n and query[j + 1] == "`":
                        j += 2
                        continue
                    break
                j += 1
            identifiers.append((i + 1, j))
            out.append(" _bt_ ")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), identifiers


def _strip_literals_and_comments(query: str) -> str:
    """剔除注释与字符串字面量，反引号标识符替换为占位符（内容另行记录），防止绕过检测。"""
    cleaned, _identifiers = _scan_query(query)
    return cleaned


def _resolve_call_procedure_names(query: str) -> list[str]:
    """返回查询中所有 ``CALL <proc>`` 的过程名（反引号解包、小写、去空白），子查询 ``CALL {`` 记为空串。"""
    cleaned, identifiers = _scan_query(query)
    names: list[str] = []
    # 清洗文本中的占位符按出现顺序对应 identifiers；建立占位符序号 → 内容
    def _original_identifier(placeholder_ordinal: int) -> str:
        start, end = identifiers[placeholder_ordinal]
        return query[start:end].replace("``", "`")

    for match in _CALL_KEYWORD.finditer(cleaned):
        pos = match.end()
        # 跳过空白
        while pos < len(cleaned) and cleaned[pos].isspace():
            pos += 1
        if pos < len(cleaned) and cleaned[pos] == "{":
            names.append("")  # CALL { ... } 子查询
            continue
        parts: list[str] = []
        placeholder_ordinal = cleaned.count("_bt_", 0, pos)
        try:
            while True:
                if cleaned.startswith("_bt_", pos):
                    part = _original_identifier(placeholder_ordinal)
                    placeholder_ordinal += 1
                    pos += 4
                else:
                    token_match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", cleaned[pos:])
                    if token_match is None:
                        break
                    part = token_match.group(0)
                    pos += len(part)
                parts.append(part)
                # 允许点两侧空白
                probe = pos
                while probe < len(cleaned) and cleaned[probe].isspace():
                    probe += 1
                if probe < len(cleaned) and cleaned[probe] == ".":
                    pos = probe + 1
                    while pos < len(cleaned) and cleaned[pos].isspace():
                        pos += 1
                    continue
                break
        except IndexError as exc:
            raise _forbidden("CALL 过程名包含无法解析的标识符") from exc
        if not parts:
            raise _forbidden("CALL 语句缺少过程名")
        names.append(".".join(parts))
    return names


def _call_subquery_depth(cleaned: str) -> int:
    """统计 `CALL {` 子查询的最大嵌套深度（近似：按花括号配对回退）。"""
    depth = 0
    max_depth = 0
    for index, ch in enumerate(cleaned):
        if ch == "{":
            prefix = cleaned[max(0, index - 16) : index]
            if re.search(r"\bCALL\s*$", prefix, re.IGNORECASE):
                depth += 1
                max_depth = max(max_depth, depth)
        elif ch == "}" and depth > 0:
            depth -= 1
    return max_depth


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _forbidden(
    message: str,
) -> CapabilityExecutorError:
    return CapabilityExecutorError(message, code="QUERY_FORBIDDEN", status_code=403)


def ensure_read_only(query: str) -> None:
    """拒绝任何写操作、管理语句与高危过程调用，防止取证通道被滥用。"""
    text = (query or "").strip()
    if not text:
        raise CapabilityExecutorError("查询语句为空", code="INVALID_REQUEST")
    if len(text) > MAX_QUERY_CHARS:
        raise CapabilityExecutorError(
            f"查询语句超过长度上限 {MAX_QUERY_CHARS} 字符", code="INVALID_REQUEST"
        )
    try:
        cleaned, _identifiers = _scan_query(text)
    except _UnbalancedQueryError as exc:
        raise _forbidden(f"查询包含未闭合的引号 / 反引号 / 块注释: {exc}") from exc
    cleaned = cleaned.strip()
    if not cleaned:
        raise CapabilityExecutorError("查询语句为空", code="INVALID_REQUEST")
    if _WRITE_KEYWORDS.search(_DOT_PROPERTY.sub("_prop_", cleaned)):
        raise _forbidden("查询包含写操作关键字，已按只读策略拒绝")
    if _CALL_KEYWORD.search(cleaned):
        depth = _call_subquery_depth(cleaned)
        if depth > MAX_CALL_SUBQUERY_DEPTH:
            raise _forbidden(
                f"CALL {{ ... }} 子查询嵌套深度超过 {MAX_CALL_SUBQUERY_DEPTH} 层"
            )
        for name in _resolve_call_procedure_names(text):
            if not name:
                continue
            lowered = name.lower()
            if any(
                lowered == blocked or lowered.startswith(blocked + ".")
                for blocked in _BLOCKED_PROCEDURE_NAMESPACES
            ):
                raise _forbidden(f"禁止调用高危过程: {name}")
            if not any(
                lowered == allowed or lowered.startswith(allowed + ".")
                for allowed in _READONLY_PROCEDURE_NAMESPACES
            ):
                raise _forbidden(f"过程 {name} 不在只读白名单内，已按只读策略拒绝")
    normalized_start = re.sub(r"\s+", " ", cleaned).upper()
    if not normalized_start.startswith(_ALLOWED_STARTS):
        raise _forbidden("查询必须以 MATCH / RETURN / WITH / UNWIND / CALL 开头")


class CypherToolExecutor(BaseCapabilityExecutor):
    """通过 HTTP 调用客户已有的 Cypher 执行器工具。"""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 10.0,
        max_rows: int = 200,
        headers: dict[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        verify_ssl: bool = True,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_rows = max_rows
        self.headers = headers or {}
        self.transport = transport
        self.verify_ssl = verify_ssl

    async def execute(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        max_rows: int | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecutionResult:
        ensure_read_only(query)
        effective_timeout = timeout_seconds or self.timeout_seconds
        payload = {
            "session_id": session_id,
            "query": query,
            "params": params or {},
            "max_rows": max_rows or self.max_rows,
            "timeout_ms": int(effective_timeout * 1000),
        }
        data = await self._request(
            "POST", "/execute", json=payload, timeout_seconds=effective_timeout
        )
        return _to_result(data)

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/health")

    async def meta(self) -> dict[str, Any]:
        return await self._request("GET", "/meta")

    async def logs(
        self, *, session_id: str | None = None, since_seq: int = 0, limit: int = 200
    ) -> list[ToolLogEntry]:
        data = await self._request(
            "GET",
            "/logs",
            params={"session_id": session_id, "since_seq": since_seq, "limit": limit},
        )
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return []
        entries: list[ToolLogEntry] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            entries.append(
                ToolLogEntry(
                    seq=_safe_int(item.get("seq"), 0),
                    session_id=item.get("session_id"),
                    kind=str(item.get("kind") or "CYPHER"),
                    query=item.get("query"),
                    params=item.get("params"),
                    status=str(item.get("status") or "SUCCESS"),
                    rows=_safe_int(item.get("rows"), 0),
                    elapsed_ms=item.get("elapsed_ms"),
                    error=item.get("error"),
                    created_at=item.get("created_at"),
                )
            )
        return entries

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        # P0-04：真正发起网络请求前完整校验数据源目标（scheme / DNS / 放行网段）。
        # 注入了自定义 transport（进程内 ASGITransport / MockTransport）时不产生真实网络
        # 出口，跳过 DNS 校验；保存配置时的同步校验仍由 build_executor 负责。
        if self.transport is None:
            await assert_url_allowed(self.base_url, field="endpoint_url")
        timeout = httpx.Timeout(timeout_seconds or self.timeout_seconds)
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers=self.headers,
                timeout=timeout,
                # AUDIT-010：注入 transport（ASGI / MockTransport）时保持不变；未注入时
                # 由 safe_client_kwargs 接入 GuardedAsyncTransport 固定已校验 IP，并强制
                # trust_env=False 防止代理绕过 SSRF 校验。
                **safe_client_kwargs(
                    transport=self.transport,
                    verify=self.verify_ssl,
                    follow_redirects=False,
                    trust_env=False,
                ),
            ) as client:
                response = await client.request(method, path, json=json, params=params)
        except httpx.TimeoutException as exc:
            raise CapabilityExecutorError(
                "调用 Cypher 执行器超时", code="TIMEOUT", status_code=504, retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise CapabilityExecutorError(
                f"调用 Cypher 执行器失败: {exc}",
                code="TOOL_UNAVAILABLE",
                status_code=502,
                retryable=True,
            ) from exc

        try:
            body = response.json()
        except ValueError as exc:
            raise CapabilityExecutorError(
                f"执行器返回非 JSON（HTTP {response.status_code}）",
                code="TOOL_UNAVAILABLE",
                status_code=502,
                retryable=True,
            ) from exc

        code = str(body.get("code") or "OK").upper() if isinstance(body, dict) else "OK"
        if isinstance(body, dict) and body.get("success") is True and code in {"0", ""}:
            code = "OK"
        if code not in {"OK", "0", "SUCCESS"}:
            meta = ERROR_CODES.get(code)
            raise CapabilityExecutorError(
                str(body.get("message") or (meta or {}).get("message") or "执行器返回错误"),
                code=code,
                status_code=int((meta or {}).get("status") or 502),
                retryable=bool((meta or {}).get("retryable")),
                detail=body.get("detail") if isinstance(body, dict) else None,
            )
        if response.status_code >= 400:
            raise CapabilityExecutorError(
                f"执行器 HTTP {response.status_code}",
                code="TOOL_UNAVAILABLE",
                status_code=502,
                retryable=response.status_code == 429 or response.status_code >= 500,
            )
        if isinstance(body, dict) and "data" in body:
            return body.get("data") or {}
        return body


def _to_result(data: Any) -> ExecutionResult:
    if not isinstance(data, dict):
        return ExecutionResult(raw={})
    columns_raw = data.get("columns") or []
    columns: list[str] = []
    for item in columns_raw:
        if isinstance(item, dict):
            columns.append(str(item.get("name") or item.get("column") or ""))
        else:
            columns.append(str(item))
    rows = data.get("rows") or []
    if not isinstance(rows, list):
        rows = []
    return ExecutionResult(
        columns=[item for item in columns if item],
        rows=[row for row in rows if isinstance(row, dict)],
        row_count=_safe_int(data.get("row_count"), len(rows)),
        truncated=bool(data.get("truncated")),
        elapsed_ms=data.get("elapsed_ms"),
        query_id=data.get("query_id"),
        executor_version=data.get("executor_version"),
        raw=data,
    )
