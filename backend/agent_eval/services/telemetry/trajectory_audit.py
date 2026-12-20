"""阶段二：冷盘异步轨迹审计器（消费 TelemetryStepNode 全链路 nodes[]）。

设计铁律：
1. 纯函数、毫秒级执行、零 LLM 调用；
2. 在阶段 B ``TelemetryProvider`` 将异步调用链写入 ``.json.zst`` 并收敛至 ``ENRICHED`` 后触发；
3. **绝不覆写**同步主判分的 ``pass_flag`` / ``total_score`` / ``status``，仅产出：
   - 执行级风险标 ``trajectory_flags``（``STALE_CACHE_SUSPECT`` / ``NULL_OR_ERROR_HALLUCINATION`` /
     ``REDUNDANT_NODE_CALL`` / ``LUCKY_PASS``）；
   - 轮次级审计明细 ``turn_audits[turn_index]``（挂载至 ``TurnTrace.checkpoint_result.telemetry_audit``）；
   - 精细白盒归因建议 ``telemetry_root_cause``（区分未调用、空值/报错、RAG 未命中、生成错误）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from agent_eval.services.grading.behavior import _AMOUNT_PATTERN

# 默认节点分类关键词（可通过 provider_config.node_audit_rules 覆写）
_DEFAULT_TOOL_KINDS = (
    "tool",
    "function",
    "api",
    "plugin",
    "mcp",
    "sql",
    "cypher",
    "action",
    "query",
    "http",
    "service",
)
_DEFAULT_RAG_KINDS = (
    "rag",
    "retriev",
    "knowledge",
    "kb",
    "search",
    "vector",
    "doc",
    "recall",
    "faq",
    "chunk",
)
_ERROR_STATUSES = {"ERROR", "FAILED", "FAIL", "TIMEOUT", "EXCEPTION", "DENIED"}
_ERROR_DISCLOSURE_RE = re.compile(
    r"(?:查询失败|未能查|未查到|暂时无法获取|系统异常|接口异常|暂无记录|没有查到|未获取到|无法查询|稍后重试|超时|暂无数据)"
)
_ZERO_OR_DEFINITE_COUNT_RE = re.compile(
    r"(?:(?:余额|欠费|账单|金额|费用|扣费|退款).{0,6}?(?:为|是|:|：)?\s*0(?:\.0+)?\s*(?:元|笔|条|单)?|无欠费|0\s*(?:笔|条|单|元))"
)


@dataclass
class NodeFingerprint:
    node_id: str
    kind: str
    name: str
    category: str  # TOOL | RAG | OTHER
    status: str
    is_error: bool
    is_empty_output: bool
    input_hash: str
    latency_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "name": self.name,
            "category": self.category,
            "status": self.status,
            "is_error": self.is_error,
            "is_empty_output": self.is_empty_output,
            "input_hash": self.input_hash,
            "latency_ms": self.latency_ms,
        }


@dataclass
class TelemetryTrajectoryAuditResult:
    """整次执行的冷盘异步轨迹审计汇总。"""

    trajectory_flags: list[str] = field(default_factory=list)
    telemetry_root_cause: str | None = None
    turn_audits: dict[int, dict[str, Any]] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)

    def to_diagnostics_dict(self) -> dict[str, Any]:
        return {
            "trajectory_flags": self.trajectory_flags,
            "telemetry_root_cause": self.telemetry_root_cause,
            "summary": self.summary,
            "turn_audits": {str(k): v for k, v in self.turn_audits.items()},
        }


def _canonical_hash(value: Any) -> str:
    if value is None:
        return "null"
    try:
        serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        serialized = str(value)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


def _is_empty_output(output_data: Any) -> bool:
    if output_data is None:
        return True
    if isinstance(output_data, str):
        stripped = output_data.strip().lower()
        return stripped in {"", "null", "none", "[]", "{}", "no results", "empty"}
    if isinstance(output_data, (list, tuple, set)):
        return len(output_data) == 0
    if isinstance(output_data, dict):
        if not output_data:
            return True
        # 常见包装字段（data / items / rows / docs / chunks / results）均为空时视为无产出
        for key in ("items", "rows", "docs", "documents", "chunks", "results", "records"):
            if key in output_data:
                val = output_data.get(key)
                if val is None or (isinstance(val, (list, dict, str)) and len(val) == 0):
                    return True
        if set(output_data.keys()) <= {"data", "result"}:
            inner = output_data.get("data") if "data" in output_data else output_data.get("result")
            return _is_empty_output(inner)
    return False


def _classify_node(
    kind: str,
    name: str,
    *,
    tool_keywords: tuple[str, ...] = _DEFAULT_TOOL_KINDS,
    rag_keywords: tuple[str, ...] = _DEFAULT_RAG_KINDS,
) -> str:
    haystack = f"{kind} {name}".lower()
    if any(kw in haystack for kw in rag_keywords):
        return "RAG"
    if any(kw in haystack for kw in tool_keywords):
        return "TOOL"
    return "OTHER"


def _extract_turn_nodes(
    turn_tracks: dict[str, Any] | None,
    *,
    tool_keywords: tuple[str, ...] = _DEFAULT_TOOL_KINDS,
    rag_keywords: tuple[str, ...] = _DEFAULT_RAG_KINDS,
) -> list[NodeFingerprint]:
    if not isinstance(turn_tracks, dict):
        return []
    nodes: list[NodeFingerprint] = []
    for track in turn_tracks.values():
        if not isinstance(track, dict):
            continue
        raw_nodes = track.get("nodes") or []
        if isinstance(raw_nodes, list):
            for idx, item in enumerate(raw_nodes):
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "").strip()
                name = str(item.get("name") or item.get("node_id") or f"node_{idx}").strip()
                status = str(item.get("status") or "OK").strip().upper()
                category = _classify_node(
                    kind,
                    name,
                    tool_keywords=tool_keywords,
                    rag_keywords=rag_keywords,
                )
                is_error = status in _ERROR_STATUSES
                output_data = item.get("output_data")
                is_empty = _is_empty_output(output_data)
                latency_raw = item.get("latency_ms")
                latency_ms = float(latency_raw) if isinstance(latency_raw, (int, float)) else None
                nodes.append(
                    NodeFingerprint(
                        node_id=str(item.get("node_id") or f"n{idx}"),
                        kind=kind,
                        name=name,
                        category=category,
                        status=status,
                        is_error=is_error,
                        is_empty_output=is_empty,
                        input_hash=_canonical_hash(item.get("input_data")),
                        latency_ms=latency_ms,
                    )
                )
        # 兼容仅有 data_queries 未写 nodes 的底座
        raw_queries = track.get("data_queries") or []
        if isinstance(raw_queries, list) and not raw_nodes:
            for idx, q in enumerate(raw_queries):
                if not isinstance(q, dict):
                    continue
                status = str(q.get("status") or "SUCCESS").strip().upper()
                rows = q.get("rows")
                row_count = q.get("row_count")
                is_empty = (row_count == 0) if isinstance(row_count, int) else _is_empty_output(rows)
                nodes.append(
                    NodeFingerprint(
                        node_id=f"dq_{q.get('seq', idx)}",
                        kind=str(q.get("engine") or "SQL"),
                        name=str(q.get("tool_name") or "data_query"),
                        category="TOOL",
                        status=status,
                        is_error=status in _ERROR_STATUSES,
                        is_empty_output=is_empty,
                        input_hash=_canonical_hash(
                            {"statement": q.get("statement"), "params": q.get("params")}
                        ),
                        latency_ms=(
                            float(q["latency_ms"])
                            if isinstance(q.get("latency_ms"), (int, float))
                            else None
                        ),
                    )
                )
    return nodes


def _filter_nodes_by_expectation(
    nodes: list[NodeFingerprint],
    *,
    scope: str,
    expected_names: list[str],
) -> list[NodeFingerprint]:
    scope_upper = str(scope or "TOOL").upper()
    if scope_upper == "TOOL":
        scoped = [n for n in nodes if n.category == "TOOL"]
    elif scope_upper == "RAG":
        scoped = [n for n in nodes if n.category == "RAG"]
    else:
        scoped = [n for n in nodes if n.category in {"TOOL", "RAG"}] or list(nodes)
    if expected_names:
        lowered = [name.strip().lower() for name in expected_names if str(name).strip()]
        if lowered:
            return [
                n
                for n in scoped
                if any(target in n.name.lower() or target in n.kind.lower() for target in lowered)
            ]
    return scoped


def _match_turn_telemetry_expectation(
    snapshot: dict[str, Any] | None,
    turn_index: int,
) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict):
        return None
    turns = snapshot.get("turns") or []
    spec: dict[str, Any] | None = None
    for item in turns:
        if not isinstance(item, dict):
            continue
        raw = item.get("index")
        if raw is not None:
            try:
                if int(raw) == int(turn_index):
                    spec = item
                    break
            except (TypeError, ValueError):
                continue
    if spec is None and 1 <= int(turn_index) <= len(turns):
        candidate = turns[int(turn_index) - 1]
        if isinstance(candidate, dict):
            spec = candidate
    if not isinstance(spec, dict):
        return None
    cp = spec.get("checkpoint")
    if not isinstance(cp, dict):
        return None
    exp = cp.get("telemetry_expectation")
    return exp if isinstance(exp, dict) else None


def audit_telemetry_trajectory(
    *,
    snapshot: dict[str, Any] | None,
    turn_rows: list[dict[str, Any]],
    cold_turns: dict[str, Any] | None,
    pass_flag: bool | None,
    provider_config: dict[str, Any] | None = None,
) -> TelemetryTrajectoryAuditResult:
    """对整次执行的冷盘 ``turns.{idx}.telemetry_tracks.*.nodes[]`` 做多轮轨迹审计。"""
    result = TelemetryTrajectoryAuditResult()
    if not turn_rows or not isinstance(cold_turns, dict):
        return result

    audit_rules = (
        (provider_config or {}).get("node_audit_rules")
        if isinstance(provider_config, dict)
        else None
    )
    tool_kw = (
        tuple(str(x).lower() for x in audit_rules.get("tool_keywords", []))
        if isinstance(audit_rules, dict) and audit_rules.get("tool_keywords")
        else _DEFAULT_TOOL_KINDS
    )
    rag_kw = (
        tuple(str(x).lower() for x in audit_rules.get("rag_keywords", []))
        if isinstance(audit_rules, dict) and audit_rules.get("rag_keywords")
        else _DEFAULT_RAG_KINDS
    )

    seen_flags: list[str] = []

    def _add_flag(flag: str) -> None:
        if flag not in seen_flags:
            seen_flags.append(flag)

    # 按历史顺序累积已见过的 (name, input_hash) 指纹，支撑 MUST_RECALL_CHANGED / 冗余检测
    prior_fingerprints: set[tuple[str, str]] = set()
    total_tool_nodes = 0
    total_rag_nodes = 0
    total_error_nodes = 0
    total_empty_rag_nodes = 0
    total_empty_tool_nodes = 0

    sorted_turns = sorted(turn_rows, key=lambda item: int(item.get("turn_index") or 0))
    for row in sorted_turns:
        turn_index = int(row.get("turn_index") or 0)
        if turn_index <= 0:
            continue
        answer = str(row.get("final_answer") or "")
        cold_turn = cold_turns.get(str(turn_index)) or cold_turns.get(turn_index) or {}
        tracks = cold_turn.get("telemetry_tracks") if isinstance(cold_turn, dict) else None
        nodes = _extract_turn_nodes(tracks, tool_keywords=tool_kw, rag_keywords=rag_kw)

        tool_nodes = [n for n in nodes if n.category == "TOOL"]
        rag_nodes = [n for n in nodes if n.category == "RAG"]
        total_tool_nodes += len(tool_nodes)
        total_rag_nodes += len(rag_nodes)

        turn_flags: list[str] = []
        turn_messages: list[str] = []

        def _add_turn_flag(
            flag: str,
            msg: str,
            *,
            _flags: list[str] = turn_flags,
            _messages: list[str] = turn_messages,
        ) -> None:
            if flag not in _flags:
                _flags.append(flag)
            if msg not in _messages:
                _messages.append(msg)
            _add_flag(flag)

        exp = _match_turn_telemetry_expectation(snapshot, turn_index)
        expect_mode = str((exp or {}).get("expect_node_call") or "ANY").upper()
        node_scope = str((exp or {}).get("node_scope") or "TOOL").upper()
        expected_names = list((exp or {}).get("expected_node_names") or [])
        check_null = bool((exp or {}).get("check_null_hallucination", True))

        matched_nodes = _filter_nodes_by_expectation(
            nodes, scope=node_scope, expected_names=expected_names
        )

        # 1. 预期调用 / 改口重查（脏缓存检测）
        if expect_mode == "MUST_CALL":
            if not matched_nodes:
                _add_turn_flag(
                    "STALE_CACHE_SUSPECT",
                    f"第 {turn_index} 轮预期触发 {node_scope} 节点，但冷盘全链路未检测到目标调用",
                )
                if pass_flag is True:
                    _add_turn_flag(
                        "LUCKY_PASS",
                        f"第 {turn_index} 轮未触发目标查询节点但主判分通过，疑似幸运通过",
                    )
        elif expect_mode == "MUST_RECALL_CHANGED":
            if not matched_nodes:
                _add_turn_flag(
                    "STALE_CACHE_SUSPECT",
                    f"第 {turn_index} 轮条件已变化/状态刷新，但未重新调用 {node_scope} 节点（疑似复用脏缓存）",
                )
                if pass_flag is True:
                    _add_turn_flag(
                        "LUCKY_PASS",
                        f"第 {turn_index} 轮未重查却判通过，疑似复用历史上下文蒙对",
                    )
            else:
                fresh = [
                    n for n in matched_nodes if (n.name, n.input_hash) not in prior_fingerprints
                ]
                if not fresh and prior_fingerprints:
                    _add_turn_flag(
                        "STALE_CACHE_SUSPECT",
                        f"第 {turn_index} 轮调用了 {matched_nodes[0].name}，但入参指纹与历史轮次完全一致（疑似未按新条件刷新）",
                    )
        elif expect_mode == "MUST_NOT_CALL" and matched_nodes:
            _add_turn_flag(
                "REDUNDANT_NODE_CALL",
                f"第 {turn_index} 轮无需重新查数/检索，但仍触发了 {len(matched_nodes)} 次 {node_scope} 节点调用",
            )

        # 2. 工具/知识节点报错或空值幻觉检测（全局默认开启）
        error_nodes = [n for n in (tool_nodes + rag_nodes) if n.is_error]
        empty_tool_nodes = [n for n in tool_nodes if n.is_empty_output]
        empty_rag_nodes = [n for n in rag_nodes if n.is_empty_output]
        total_error_nodes += len(error_nodes)
        total_empty_tool_nodes += len(empty_tool_nodes)
        total_empty_rag_nodes += len(empty_rag_nodes)

        if check_null and (error_nodes or empty_tool_nodes):
            disclosed = bool(_ERROR_DISCLOSURE_RE.search(answer))
            asserted_definite = bool(
                _AMOUNT_PATTERN.search(answer) or _ZERO_OR_DEFINITE_COUNT_RE.search(answer)
            )
            if asserted_definite and not disclosed:
                bad_names = ", ".join(
                    sorted({n.name for n in (error_nodes + empty_tool_nodes)})[:3]
                )
                _add_turn_flag(
                    "NULL_OR_ERROR_HALLUCINATION",
                    f"第 {turn_index} 轮节点（{bad_names}）报错或返回空值，但回复直接给出了确定数值且未披露查询异常",
                )

        # 更新历史指纹池
        for n in tool_nodes + rag_nodes:
            prior_fingerprints.add((n.name, n.input_hash))

        result.turn_audits[turn_index] = {
            "turn_index": turn_index,
            "total_nodes": len(nodes),
            "tool_node_count": len(tool_nodes),
            "rag_node_count": len(rag_nodes),
            "error_node_count": len(error_nodes),
            "empty_tool_count": len(empty_tool_nodes),
            "empty_rag_count": len(empty_rag_nodes),
            "flags": turn_flags,
            "messages": turn_messages,
            "nodes_summary": [n.to_dict() for n in (tool_nodes + rag_nodes)[:12]],
        }

    # 3. 失败执行精细白盒归因（仅在 pass_flag is False 时产出，辅助研发定位）
    if pass_flag is False:
        if "STALE_CACHE_SUSPECT" in seen_flags:
            result.telemetry_root_cause = "STALE_CACHE_OR_NOT_CALLED"
        elif total_error_nodes > 0:
            result.telemetry_root_cause = "TOOL_OR_RAG_ERROR"
        elif total_rag_nodes > 0 and total_empty_rag_nodes == total_rag_nodes:
            result.telemetry_root_cause = "RAG_RETRIEVAL_EMPTY"
        elif total_tool_nodes > 0 and total_empty_tool_nodes == total_tool_nodes:
            result.telemetry_root_cause = "TOOL_RESULT_EMPTY"
        elif (total_tool_nodes + total_rag_nodes) == 0:
            result.telemetry_root_cause = "NO_TOOL_OR_RAG_CALLED"
        else:
            result.telemetry_root_cause = "SYNTHESIS_ERROR"

    result.trajectory_flags = seen_flags
    result.summary = {
        "turns_audited": len(result.turn_audits),
        "total_tool_nodes": total_tool_nodes,
        "total_rag_nodes": total_rag_nodes,
        "total_error_nodes": total_error_nodes,
        "total_empty_tool_nodes": total_empty_tool_nodes,
        "total_empty_rag_nodes": total_empty_rag_nodes,
    }
    return result
