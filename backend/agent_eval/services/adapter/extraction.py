"""条件解析引擎：环境 extractors 的「规则对象」形态在此求值。

与字符串 JSONPath（extractor.py 原有行为）的关系：

- 值为字符串 -> 走 extractor.extract_value，行为与历史版本完全一致；
- 值为对象（含 ``rules``） -> 走本模块：规则按序求值，首个产出非空值的
  规则生效（即 if / elif / else 语义），全部未命中由调用方兜底。

规则结构::

    {
      "rules": [
        {
          "id": "if-last-chart",           # 可选，用于 Trace 与报错定位
          "path": "$..[?(@.type=='chart')]",  # 定位表达式（jsonpath-ng ext 语法）
          "occurrence": "last",            # first(默认) | last | 0-based 下标
          "take": ["$.message", "$..message"],   # 命中节点上的相对路径，按序尝试
          "take_join": {                   # 拼接取值：多字段非空值按分隔符拼接
            "fields": ["$.message", "$..detail", "parent::$.remark"],
            "separator": "\n"
          },
          "take_parent": ["$.message"]     # 最近 dict 祖先上的相对路径（上级场景）
        },
        {"id": "else-context", "path": "$..context", "occurrence": "last"}
      ],
      "fallback_content": true,   # 流式全未命中时回退聚合文本
      "legacy_fallback": false    # 是否再走 FALLBACK_ANSWER_PATHS（仅 final_answer）
    }

求值顺序严格为：先按 ``path`` + ``occurrence`` 定位节点，再依次尝试
``take``（同级/下层，首个非空生效）→ ``take_join``（跨层级拼接）→
``take_parent``（上级兜底），保证「最后一次出现」的语义优先于
「较早出现但字段层级更靠前」的命中。``take_join.fields`` 每条路径
不带前缀在命中节点上求值（同级 ``$.x`` / 子层 ``$..x``），带
``parent::`` 前缀在最近 dict 祖先上求值（上级），支持跨层级混拼。

提取文档由 :class:`ExtractionContext` 构造：``_frames``（SSE 有序帧，
最多 300 帧）与 ``_content``（聚合文本）排在最前，保证 ``first`` / ``last``
与流的到达顺序一致；非流式响应 frames 为空列表。
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from jsonpath_ng import parse as jsonpath_parse
from jsonpath_ng.ext import parse as jsonpath_ext_parse

from agent_eval.core.logging import get_logger
from agent_eval.services.templating.engine import (
    render_extraction_template,
    validate_jinja_template,
)

logger = get_logger(__name__)

# R2 FINAL-23：JSONPath 语法树解析结果按表达式缓存，避免每次请求重复解析
# （解析后的 AST 无状态、可重复 find，线程安全）。
_JSONPATH_CACHE_SIZE = 512


@lru_cache(maxsize=_JSONPATH_CACHE_SIZE)
def compile_jsonpath(expression: str, *, extended: bool = False) -> Any:
    """编译并缓存 JSONPath 表达式（非法表达式抛出的异常不会被缓存）。"""
    return (jsonpath_ext_parse if extended else jsonpath_parse)(expression)


def clear_jsonpath_cache() -> None:
    """清空表达式缓存（测试用）。"""
    compile_jsonpath.cache_clear()


def document_weight(context: ExtractionContext) -> int:
    """粗略估算提取文档的字节量（聚合文本 + 帧 JSON），用于决定是否卸载到线程池。"""
    size = len(context.content or "")
    if context.frames:
        try:
            size += len(json.dumps(context.frames, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            size += 64 * len(context.frames)
    elif isinstance(context.payload, (dict, list)):
        with contextlib.suppress(TypeError, ValueError):
            size += len(json.dumps(context.payload, ensure_ascii=False, default=str))
    return size

# 规格级允许的键
_SPEC_KEYS = {
    "rules",
    "parse_json",
    "template",
    "output",
    "fallback_content",
    "legacy_fallback",
}
# 规则级允许的键
_RULE_KEYS = {
    "id",
    "path",
    "occurrence",
    "take",
    "take_join",
    "take_parent",
    "aggregate",
    "template",
    "output",
}
# take_join 允许的键
_JOIN_KEYS = {"fields", "separator"}
# aggregate 允许的键
_AGGREGATE_KEYS = {"group_by", "exclude", "correlation", "modes", "separator"}
_CORRELATION_KEYS = {"id", "role", "exclude_roles"}
_MODE_KEYS = {"when", "op", "value"}
_VALID_AGGREGATE_OPS = {"snapshot", "append", "first", "last"}
_PREDICATE_OPS = {"equals", "not_equals", "in", "not_in", "exists"}
_PREDICATE_LOGIC = {"all", "any", "not"}
_MAX_PREDICATE_DEPTH = 8
_MAX_PARSE_JSON_ITEM_CHARS = 1_000_000
_MAX_PARSE_JSON_TOTAL_BYTES = 2 * 1024 * 1024
_MAX_AGGREGATE_CHARS = 2_000_000
# 仅对面向 _frames[*] / $.. 的聚合规则启用逐帧流式增量（含具体下标如 _frames[0] 时保留全量求值）
_FRAME_INDEX_RE = re.compile(r"\[\s*-?\d+(?::|\s*\])")


def is_extraction_spec(value: Any) -> bool:
    """extractor 值是否为条件规则/模板提取对象（含 rules 或 template 键的 dict）。"""
    return isinstance(value, dict) and ("rules" in value or "template" in value)


def _joinable(rule: dict) -> bool:
    """规则是否配置了可用的拼接取值（take_join.fields 非空列表）。"""
    join_spec = rule.get("take_join")
    return (
        isinstance(join_spec, dict)
        and isinstance(join_spec.get("fields"), list)
        and bool(join_spec["fields"])
    )


@dataclass
class ExtractionContext:
    """一次响应的提取上下文：payload（合并元数据或 JSON body）+ 有序帧 + 聚合文本。"""

    payload: Any = None
    frames: list[Any] = field(default_factory=list)
    content: str = ""
    pre_aggregated: dict[tuple[str, int], tuple[Any, dict[str, Any] | None]] = field(
        default_factory=dict
    )
    total_frames: int | None = None
    # R3-A11：是否由流式 SSE 收集器构建（允许 pre_aggregated 缺失解释为流式无产出）；
    # 非流式大报文（普通大 JSON / 文档）无 collector，缺失必须拒绝并写大报文错误 Trace。
    streaming: bool = False

    def document(self) -> Any:
        """构造提取文档；``_frames`` / ``_content`` 置前保证文档序 = 流序。"""
        if not isinstance(self.payload, dict):
            return self.payload
        doc: dict[str, Any] = {"_frames": self.frames, "_content": self.content}
        doc.update(self.payload)
        return doc


def _pick_occurrence(matches: list[Any], occurrence: Any) -> Any | None:
    """按 occurrence 选择器从匹配集中取一个；无命中返回 None。"""
    if not matches:
        return None
    if occurrence == "last":
        return matches[-1]
    if occurrence in (None, "first"):
        return matches[0]
    try:
        index = int(occurrence)
    except (TypeError, ValueError):
        return matches[0]
    return matches[index] if 0 <= index < len(matches) else None


def _is_non_empty(value: Any) -> bool:
    return value not in (None, "", [], {})


def _nearest_dict_ancestor(match: Any) -> dict | None:
    """从匹配节点向上找最近的 dict 祖先（跳过 list 包装）。"""
    context = match.context
    while context is not None:
        if isinstance(context.value, dict):
            return context.value
        context = context.context
    return None


def _relative_value(root: Any, expression: str) -> Any:
    """在匹配节点（或其祖先）上执行相对路径，返回首个命中值。"""
    if root is None:
        return None
    try:
        matches = compile_jsonpath(expression).find(root)
    except Exception as exc:  # jsonpath_ng 抛多种异常，统一降级
        logger.warning("条件解析 take 表达式非法 %s: %s", expression, exc)
        return None
    return matches[0].value if matches else None


def _to_text(value: Any) -> str:
    """拼接前统一转文本；dict/list 序列化为 JSON。"""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _split_parent_prefix(expression: str) -> tuple[bool, str]:
    """拆出 ``parent::`` 前缀：返回 (是否上级, 剩余相对路径)。"""
    if expression.startswith("parent::"):
        return True, expression[len("parent::") :]
    return False, expression


def _join_fields(
    chosen: Any,
    ancestor: dict | None,
    fields: list[str],
    separator: str,
) -> Any | None:
    """拼接取值：逐条求相对路径，收集非空值按分隔符拼接。

    每条 field 支持三级导航：不带前缀在命中节点上求值（同级 ``$.x`` /
    子层 ``$..x``）；带 ``parent::`` 前缀在最近 dict 祖先上求值（上级）。
    缺失字段跳过（宽容拼接）；全部为空返回 None（规则未命中）。
    """
    values: list[str] = []
    for raw in fields:
        is_parent, relative = _split_parent_prefix(str(raw))
        root = ancestor if is_parent else chosen.value
        if root is None:
            continue
        value = _relative_value(root, relative)
        if _is_non_empty(value):
            values.append(_to_text(value))
    if not values:
        return None
    return separator.join(values) if len(values) > 1 else values[0]


def _locate_source(match: Any, frames: list[Any]) -> tuple[str, int | None]:
    """判断命中节点来自第几帧（对象同一性判断）；非帧内命中标记为 payload。"""
    node: Any = match
    while node is not None:
        value = getattr(node, "value", None)
        for index, frame in enumerate(frames):
            if frame is value:
                return "frame", index
        node = getattr(node, "context", None)
    return "payload", None


def _match_index(matches: list[Any], chosen: Any) -> int | None:
    """被选中的匹配在匹配集中的下标（对象同一性判断）。"""
    for index, item in enumerate(matches):
        if item is chosen:
            return index
    return None


def apply_parse_json(doc: Any, paths: list[str] | None, *, clone: bool = True) -> Any:
    """按配置路径把文档中内嵌的 JSON 字符串安全解码为 dict/list。

    - 不修改原文档（默认深拷贝，保证并发安全与 Trace 原始帧保真）；
    - 仅替换以 ``{`` / ``[`` 开头且 ``json.loads`` 结果为 ``dict | list`` 的值；
    - 畸形 JSON 或非字符串值静默保留原样；受 ``_MAX_PARSE_JSON_TOTAL_BYTES`` 封顶。
    """
    if doc is None or not paths:
        return doc
    target = copy.deepcopy(doc) if clone else doc
    decoded_bytes = 0
    for raw_expr in paths:
        expr = str(raw_expr or "").strip()
        if not expr:
            continue
        try:
            matches = compile_jsonpath(expr, extended=True).find(target)
        except Exception as exc:
            logger.warning("parse_json 表达式非法 %s: %s", expr, exc)
            continue
        for match in matches:
            value = match.value
            if not isinstance(value, str) or len(value) > _MAX_PARSE_JSON_ITEM_CHARS:
                continue
            stripped = value.lstrip()
            if not stripped.startswith(("{", "[")):
                continue
            if decoded_bytes + len(value) > _MAX_PARSE_JSON_TOTAL_BYTES:
                logger.warning("parse_json 累计解码字节超限，停止继续展开")
                return target
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                continue
            if not isinstance(parsed, (dict, list)):
                continue
            parent = match.context.value if match.context is not None else None
            path_obj = match.path
            if match.context is None and expr == "$":
                target = parsed
                decoded_bytes += len(value)
                break
            if isinstance(parent, dict) and hasattr(path_obj, "fields"):
                for field_key in path_obj.fields:
                    parent[field_key] = parsed
                decoded_bytes += len(value)
            elif isinstance(parent, list):
                indices = getattr(path_obj, "indices", None)
                if indices is None and hasattr(path_obj, "index"):
                    indices = (path_obj.index,)
                if indices:
                    for idx in indices:
                        if isinstance(idx, int) and 0 <= idx < len(parent):
                            parent[idx] = parsed
                    decoded_bytes += len(value)
    return target


def _first_non_empty(root: Any, expressions: list[str]) -> Any:
    """在节点上按序尝试相对路径列表，返回首个非空值。"""
    for expr in expressions:
        try:
            matches = compile_jsonpath(str(expr), extended=True).find(root)
        except Exception as exc:
            logger.warning("聚合取值表达式非法 %s: %s", expr, exc)
            continue
        for match in matches:
            if _is_non_empty(match.value):
                return match.value
    return None


def _match_predicate(item: Any, predicate: Any, depth: int = 0) -> bool:
    """求值聚合过滤谓词；缺失键不会误触发 not_in / not_equals。"""
    if depth > _MAX_PREDICATE_DEPTH:
        return False
    if isinstance(predicate, list):
        return any(_match_predicate(item, sub, depth + 1) for sub in predicate)
    if not isinstance(predicate, dict):
        return False
    if "all" in predicate:
        subs = predicate["all"]
        return isinstance(subs, list) and all(
            _match_predicate(item, sub, depth + 1) for sub in subs
        )
    if "any" in predicate:
        subs = predicate["any"]
        return isinstance(subs, list) and any(
            _match_predicate(item, sub, depth + 1) for sub in subs
        )
    if "not" in predicate:
        return not _match_predicate(item, predicate["not"], depth + 1)

    path = predicate.get("path")
    if not isinstance(path, str) or not path:
        return False
    try:
        matches = compile_jsonpath(path, extended=True).find(item)
    except Exception:
        return False
    values = [match.value for match in matches]
    if "exists" in predicate:
        want = bool(predicate["exists"])
        has_val = any(_is_non_empty(v) for v in values)
        return has_val if want else not has_val
    if not values:
        return False
    if "equals" in predicate:
        target = predicate["equals"]
        return any(v == target for v in values)
    if "not_equals" in predicate:
        target = predicate["not_equals"]
        return all(v != target for v in values)
    if "in" in predicate:
        choices = predicate["in"]
        return isinstance(choices, list) and any(v in choices for v in values)
    if "not_in" in predicate:
        choices = predicate["not_in"]
        return isinstance(choices, list) and all(v not in choices for v in values)
    return False


class StreamAggregateState:
    """有状态分片聚合器：同时服务批处理规则求值与 SSE 逐帧无损增量计算。"""

    def __init__(self, rule: dict[str, Any], *, max_chars: int = _MAX_AGGREGATE_CHARS) -> None:
        self.rule = rule
        agg = rule["aggregate"]
        self.group_paths: list[str] = [str(p) for p in (agg.get("group_by") or [])]
        self.exclude = agg.get("exclude")
        self.correlation = agg.get("correlation")
        self.modes: list[dict[str, Any]] = list(agg.get("modes") or [])
        sep = agg.get("separator", "")
        self.separator: str = sep if isinstance(sep, str) else ""
        self.groups: dict[str, Any] = {}
        self.group_is_append: dict[str, bool] = {}
        self.excluded_ids: set[str] = set()
        self.excluded_groups: set[str] = set()
        self.group_corr_id: dict[str, str] = {}
        self.matched_items: int = 0
        self.total_chars: int = 0
        self.max_chars: int = max_chars
        self.has_emitted: bool = False

    def feed(self, item: Any) -> bool:
        """消费单个匹配节点；若产生有效非空文本更新则返回 True（供 TTFT 计时）。"""
        self.matched_items += 1
        group_key: str | None = "__default__"
        if self.group_paths:
            raw_key = _first_non_empty(item, self.group_paths)
            group_key = str(raw_key) if _is_non_empty(raw_key) else None

        corr_id: str | None = None
        if isinstance(self.correlation, dict):
            raw_id = _first_non_empty(item, [str(p) for p in self.correlation.get("id") or []])
            corr_id = str(raw_id) if _is_non_empty(raw_id) else None
            raw_role = _first_non_empty(item, [str(p) for p in self.correlation.get("role") or []])
            exclude_roles = {str(r) for r in (self.correlation.get("exclude_roles") or [])}
            if corr_id and _is_non_empty(raw_role) and str(raw_role) in exclude_roles:
                self.excluded_ids.add(corr_id)
                to_drop = [g for g, cid in self.group_corr_id.items() if cid == corr_id]
                for g in to_drop:
                    old_val = self.groups.pop(g, None)
                    if old_val is not None:
                        self.total_chars = max(0, self.total_chars - len(_to_text(old_val)))
                    self.group_is_append.pop(g, None)
                    self.excluded_groups.add(g)
            if corr_id and corr_id in self.excluded_ids:
                if group_key:
                    self.excluded_groups.add(group_key)
                return False

        if self.exclude and _match_predicate(item, self.exclude):
            if group_key:
                self.excluded_groups.add(group_key)
                old_val = self.groups.pop(group_key, None)
                if old_val is not None:
                    self.total_chars = max(0, self.total_chars - len(_to_text(old_val)))
                self.group_is_append.pop(group_key, None)
            return False

        if group_key and group_key in self.excluded_groups:
            return False

        chosen_mode: dict[str, Any] | None = None
        for mode in self.modes:
            when = mode.get("when")
            if when is None or _match_predicate(item, when):
                chosen_mode = mode
                break
        if chosen_mode is None:
            return False
        if self.group_paths and group_key is None:
            return False

        assert group_key is not None
        value = _first_non_empty(item, [str(p) for p in chosen_mode.get("value") or []])
        if not _is_non_empty(value):
            return False

        if corr_id:
            self.group_corr_id[group_key] = corr_id

        op = str(chosen_mode.get("op") or "snapshot")
        if op == "append":
            piece = _to_text(value)
            if self.total_chars >= self.max_chars:
                return False
            remaining = self.max_chars - self.total_chars
            if len(piece) > remaining:
                piece = piece[:remaining]
            if not piece:
                return False
            prev = self.groups.get(group_key)
            prev_text = _to_text(prev) if prev is not None else ""
            self.groups[group_key] = prev_text + piece
            self.group_is_append[group_key] = True
            self.total_chars += len(piece)
            if piece.strip():
                self.has_emitted = True
                return True
            return False

        if op in ("snapshot", "last"):
            new_len = len(_to_text(value))
            old_len = (
                len(_to_text(self.groups[group_key]))
                if group_key in self.groups
                else 0
            )
            if self.total_chars - old_len + new_len > self.max_chars:
                return False
            self.total_chars = self.total_chars - old_len + new_len
            self.groups[group_key] = value
            self.group_is_append.setdefault(group_key, False)
            if _to_text(value).strip():
                self.has_emitted = True
                return True
            return False

        if op == "first":
            if group_key in self.groups:
                return False
            new_len = len(_to_text(value))
            if self.total_chars + new_len > self.max_chars:
                return False
            self.total_chars += new_len
            self.groups[group_key] = value
            self.group_is_append[group_key] = False
            if _to_text(value).strip():
                self.has_emitted = True
                return True
            return False

        return False

    def finalize(self) -> tuple[Any, int]:
        """收尾输出各分组按首次出现顺序合并后的结果与有效分组数。"""
        kept = [(k, v) for k, v in self.groups.items() if _is_non_empty(v)]
        if not kept:
            return None, 0
        if len(kept) == 1 and not self.group_is_append.get(kept[0][0], False):
            return kept[0][1], 1
        texts = [_to_text(v) for _, v in kept]
        joined = self.separator.join(texts) if len(texts) > 1 else texts[0]
        return (joined if _is_non_empty(joined) else None), len(kept)


def _is_streamable_aggregate_path(path: str) -> bool:
    """判断 aggregate 规则路径是否适合在 consume_sse 中逐帧增量求值。"""
    if not (path.startswith("$._frames") or path.startswith("$..")):
        return False
    return not bool(_FRAME_INDEX_RE.search(path))


@dataclass
class SseRuleCollector:
    """单个 SSE 流式聚合收集器，供 consume_sse 逐帧喂入并产出无损结果。"""

    field_name: str
    rule_index: int
    rule_id: str
    path: str
    parse_json_paths: list[str]
    state: StreamAggregateState
    frames_seen: int = 0

    def feed_frame(self, raw_frame: dict[str, Any]) -> bool:
        self.frames_seen += 1
        working = copy.deepcopy(raw_frame) if self.parse_json_paths else raw_frame
        frame_doc: dict[str, Any] = {"_frames": [working]}
        if self.parse_json_paths:
            apply_parse_json(frame_doc, self.parse_json_paths, clone=False)
        try:
            matches = compile_jsonpath(self.path, extended=True).find(frame_doc)
        except Exception:
            return False
        emitted = False
        for match in matches:
            if self.state.feed(match.value):
                emitted = True
        return emitted

    def build_result(self) -> tuple[Any, dict[str, Any] | None]:
        value, parts_count = self.state.finalize()
        if not _is_non_empty(value):
            return None, None
        trace = {
            "rule": self.rule_id,
            "path": self.path,
            "rule_index": self.rule_index,
            "occurrence_index": None,
            "source": "stream",
            "frame_index": None,
            "take": "aggregate",
            "matched_items": self.state.matched_items,
            "parts_count": parts_count,
            "streamed_frames": self.frames_seen,
        }
        return value, trace


def build_sse_collectors(extractors: dict[str, Any] | None) -> list[SseRuleCollector]:
    """从环境 extractors 中提取可流式增量聚合的规则，供 consume_sse 逐帧运行。"""
    if not isinstance(extractors, dict):
        return []
    collectors: list[SseRuleCollector] = []
    for field_name, spec in extractors.items():
        if not is_extraction_spec(spec):
            continue
        rules = spec.get("rules")
        if not isinstance(rules, list):
            continue
        parse_paths = (
            [str(p) for p in spec.get("parse_json") or []]
            if isinstance(spec.get("parse_json"), list)
            else []
        )
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict) or not isinstance(rule.get("aggregate"), dict):
                continue
            path = rule.get("path")
            if not isinstance(path, str) or not _is_streamable_aggregate_path(path):
                continue
            try:
                compile_jsonpath(path, extended=True)
            except Exception:
                continue
            collectors.append(
                SseRuleCollector(
                    field_name=str(field_name),
                    rule_index=index,
                    rule_id=str(rule.get("id") or path),
                    path=path,
                    parse_json_paths=parse_paths,
                    state=StreamAggregateState(rule),
                )
            )
    return collectors


def _build_template_context(doc: Any, context: ExtractionContext | None = None) -> dict[str, Any]:
    """为提取模板构造沙箱变量字典（含 _doc / _frames / _content / _payload）。"""
    if isinstance(doc, dict):
        ctx: dict[str, Any] = dict(doc)
        ctx.setdefault("_frames", doc.get("_frames", []))
        ctx.setdefault("_content", doc.get("_content", ""))
        ctx["_payload"] = context.payload if context is not None else doc
        ctx["_doc"] = doc
        return ctx
    return {
        "_doc": doc,
        "_payload": context.payload if context is not None else doc,
        "_frames": context.frames if context is not None else [],
        "_content": context.content if context is not None else "",
    }


def _run_aggregate_rule(
    doc: Any,
    rule: dict[str, Any],
    position: int,
    frames: list[Any],
) -> tuple[Any, dict[str, Any] | None]:
    path = rule.get("path")
    if not path or not isinstance(path, str):
        return None, None
    try:
        matches = compile_jsonpath(path, extended=True).find(doc)
    except Exception as exc:
        logger.warning("条件解析聚合规则 path 非法 %s: %s", path, exc)
        return None, None
    if not matches:
        return None, None
    state = StreamAggregateState(rule)
    for match in matches:
        state.feed(match.value)
    value, parts_count = state.finalize()
    if not _is_non_empty(value):
        return None, None
    source, frame_index = _locate_source(matches[-1], frames)
    rule_id = str(rule.get("id") or path)
    return value, {
        "rule": rule_id,
        "path": path,
        "rule_index": position,
        "occurrence_index": None,
        "source": source,
        "frame_index": frame_index,
        "take": "aggregate",
        "matched_items": state.matched_items,
        "parts_count": parts_count,
    }


def evaluate_rules(
    doc: Any,
    rules: list[Any],
    frames: list[Any] | None = None,
    *,
    field_name: str | None = None,
    pre_aggregated: dict[tuple[str, int], tuple[Any, dict[str, Any] | None]] | None = None,
    template_context: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """按序求值规则列表；返回 (值, 命中轨迹)，全未命中返回 (None, None)。"""
    frames = frames or []
    pre_aggregated = pre_aggregated or {}
    for position, rule in enumerate(rules):
        if not isinstance(rule, dict):
            logger.warning("条件解析规则 #%d 不是对象，已跳过", position)
            continue
        if isinstance(rule.get("template"), str):
            output_mode = str(rule.get("output") or "text")
            errors: list[str] = []
            ctx_vars = template_context if template_context is not None else _build_template_context(doc)
            value = render_extraction_template(
                rule["template"], ctx_vars, output=output_mode, errors=errors
            )
            if errors:
                logger.warning("提取规则 #%d 模板求值失败: %s", position, "; ".join(errors))
            if _is_non_empty(value):
                rule_id = str(rule.get("id") or f"template-{position}")
                return value, {
                    "rule": rule_id,
                    "path": None,
                    "rule_index": position,
                    "occurrence_index": None,
                    "source": "template",
                    "frame_index": None,
                    "take": f"template:{output_mode}",
                }
            continue
        if isinstance(rule.get("aggregate"), dict):
            if field_name is not None and (field_name, position) in pre_aggregated:
                pre_val, pre_trace = pre_aggregated[(field_name, position)]
                if _is_non_empty(pre_val):
                    return pre_val, pre_trace
                continue
            value, trace = _run_aggregate_rule(doc, rule, position, frames)
            if _is_non_empty(value):
                return value, trace
            continue
        path = rule.get("path")
        if not path or not isinstance(path, str):
            logger.warning("条件解析规则 #%d 缺少 path，已跳过", position)
            continue
        try:
            matches = compile_jsonpath(path, extended=True).find(doc)
        except Exception as exc:
            logger.warning("条件解析规则 path 非法 %s: %s", path, exc)
            continue
        chosen = _pick_occurrence(matches, rule.get("occurrence", "first"))
        if chosen is None:
            continue
        take_list = rule.get("take") or []
        parent_list = rule.get("take_parent") or []
        rule_id = str(rule.get("id") or path)
        source, frame_index = _locate_source(chosen, frames)
        trace_base = {
            "rule": rule_id,
            "path": path,
            "rule_index": position,
            "occurrence_index": _match_index(matches, chosen),
            "source": source,
            "frame_index": frame_index,
        }
        # 直取规则：无 take / take_join / take_parent 时返回匹配值本身
        if not take_list and not parent_list and not _joinable(rule):
            if _is_non_empty(chosen.value):
                return chosen.value, {**trace_base, "take": None}
            continue
        # 同级 / 下层：对命中节点重定根求值
        for relative in take_list:
            value = _relative_value(chosen.value, str(relative))
            if _is_non_empty(value):
                return value, {**trace_base, "take": str(relative)}
        ancestor = _nearest_dict_ancestor(chosen)
        # 拼接取值：跨层级（同级 / 子层 / parent:: 上级）多字段拼接
        join_spec = rule.get("take_join")
        if isinstance(join_spec, dict) and isinstance(join_spec.get("fields"), list):
            fields = [str(item) for item in join_spec["fields"]]
            separator = join_spec.get("separator", "\n")
            if not isinstance(separator, str):
                separator = "\n"
            value = _join_fields(chosen, ancestor, fields, separator)
            if _is_non_empty(value):
                joined = "+".join(fields)
                return value, {**trace_base, "take": f"join:{joined}"}
        # 上级：对最近 dict 祖先重定根求值
        for relative in parent_list:
            if ancestor is None:
                break
            value = _relative_value(ancestor, str(relative))
            if _is_non_empty(value):
                return value, {**trace_base, "take": f"parent::{relative}"}
    return None, None


def evaluate_spec(
    context: ExtractionContext, spec: Any, *, field_name: str | None = None
) -> tuple[Any, dict[str, Any] | None]:
    """对条件规则/模板对象求值；spec 非法时记录告警并返回 (None, None)。"""
    if not isinstance(spec, dict) or (
        not isinstance(spec.get("rules"), list) and not isinstance(spec.get("template"), str)
    ):
        logger.warning("条件解析规格缺少 rules 列表或 template，按未命中处理")
        return None, None
    doc = context.document()
    parse_paths = spec.get("parse_json")
    if isinstance(parse_paths, list) and parse_paths:
        doc = apply_parse_json(doc, [str(p) for p in parse_paths], clone=True)
    working_frames = doc.get("_frames", context.frames) if isinstance(doc, dict) else context.frames
    tpl_context = _build_template_context(doc, context)

    rules = spec.get("rules")
    if isinstance(rules, list) and rules:
        value, trace = evaluate_rules(
            doc,
            rules,
            working_frames,
            field_name=field_name,
            pre_aggregated=context.pre_aggregated,
            template_context=tpl_context,
        )
        if _is_non_empty(value):
            return value, trace

    spec_template = spec.get("template")
    if isinstance(spec_template, str) and spec_template.strip():
        output_mode = str(spec.get("output") or "text")
        errors: list[str] = []
        value = render_extraction_template(
            spec_template, tpl_context, output=output_mode, errors=errors
        )
        if errors:
            logger.warning("提取规格 template 求值失败: %s", "; ".join(errors))
        if _is_non_empty(value):
            return value, {
                "rule": "template",
                "path": None,
                "rule_index": None,
                "occurrence_index": None,
                "source": "template",
                "frame_index": None,
                "take": f"template:{output_mode}",
            }
    return None, None


# --------------------------------------------------------------------- #
# 保存期校验（环境 API 携带时返回明确错误，避免运行期才发现配置问题）
# --------------------------------------------------------------------- #
def _validate_expression(expression: str, where: str) -> None:
    try:
        compile_jsonpath(expression, extended=True)
    except Exception as exc:
        raise ValueError(f"{where} 表达式非法: {expression}（{exc}）") from exc


def _validate_relative(expression: str, where: str) -> None:
    if not expression.startswith("$"):
        raise ValueError(f"{where} 相对路径需以 $ 开头: {expression}")
    try:
        compile_jsonpath(expression)
    except Exception as exc:
        raise ValueError(f"{where} 相对路径非法: {expression}（{exc}）") from exc


def _validate_relative_ext(expression: str, where: str) -> None:
    if not expression.startswith("$"):
        raise ValueError(f"{where} 相对路径需以 $ 开头: {expression}")
    try:
        compile_jsonpath(expression, extended=True)
    except Exception as exc:
        raise ValueError(f"{where} 相对路径非法: {expression}（{exc}）") from exc


def _validate_path_list(items: Any, where: str) -> None:
    if (
        not isinstance(items, list)
        or not items
        or not all(isinstance(item, str) and item.strip() for item in items)
    ):
        raise ValueError(f"{where} 需为非空字符串数组")
    for item in items:
        _validate_relative_ext(item, where)


def _validate_predicate(predicate: Any, where: str, depth: int = 0) -> None:
    if depth > _MAX_PREDICATE_DEPTH:
        raise ValueError(f"{where} 过滤条件嵌套超过上限 ({_MAX_PREDICATE_DEPTH})")
    if not isinstance(predicate, dict):
        raise ValueError(f"{where} 需为条件对象")
    logic_keys = set(predicate) & _PREDICATE_LOGIC
    if logic_keys:
        if len(predicate) != 1:
            raise ValueError(f"{where} 逻辑组合键 {sorted(logic_keys)} 不能与其它键混用")
        key = next(iter(logic_keys))
        if key == "not":
            _validate_predicate(predicate["not"], f"{where}.not", depth + 1)
            return
        subs = predicate[key]
        if not isinstance(subs, list) or not subs:
            raise ValueError(f"{where}.{key} 需为非空条件数组")
        for idx, sub in enumerate(subs):
            _validate_predicate(sub, f"{where}.{key}[{idx}]", depth + 1)
        return

    allowed = {"path", *_PREDICATE_OPS}
    unknown = set(predicate) - allowed
    if unknown:
        raise ValueError(f"{where} 含未知条件键: {', '.join(sorted(unknown))}")
    path = predicate.get("path")
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"{where}.path 不能为空")
    _validate_relative_ext(path, f"{where}.path")
    ops = set(predicate) & _PREDICATE_OPS
    if len(ops) != 1:
        raise ValueError(
            f"{where} 需且仅需指定一个操作符（equals / not_equals / in / not_in / exists）"
        )
    op = next(iter(ops))
    if op in ("in", "not_in") and not isinstance(predicate[op], list):
        raise ValueError(f"{where}.{op} 需为数组")
    if op == "exists" and not isinstance(predicate[op], bool):
        raise ValueError(f"{where}.exists 需为布尔值")


def _validate_aggregate(agg: Any, where: str) -> None:
    if not isinstance(agg, dict):
        raise ValueError(f"{where} 需为对象")
    unknown = set(agg) - _AGGREGATE_KEYS
    if unknown:
        raise ValueError(f"{where} 含未知配置项: {', '.join(sorted(unknown))}")
    if agg.get("group_by") is not None:
        _validate_path_list(agg["group_by"], f"{where}.group_by")
    exclude = agg.get("exclude")
    if exclude is not None:
        if isinstance(exclude, list):
            for idx, item in enumerate(exclude):
                _validate_predicate(item, f"{where}.exclude[{idx}]")
        else:
            _validate_predicate(exclude, f"{where}.exclude")
    corr = agg.get("correlation")
    if corr is not None:
        corr_where = f"{where}.correlation"
        if not isinstance(corr, dict):
            raise ValueError(f"{corr_where} 需为对象")
        corr_unknown = set(corr) - _CORRELATION_KEYS
        if corr_unknown:
            raise ValueError(
                f"{corr_where} 含未知配置项: {', '.join(sorted(corr_unknown))}"
            )
        _validate_path_list(corr.get("id"), f"{corr_where}.id")
        _validate_path_list(corr.get("role"), f"{corr_where}.role")
        excl = corr.get("exclude_roles")
        if not isinstance(excl, list) or not excl:
            raise ValueError(f"{corr_where}.exclude_roles 需为非空数组")
    modes = agg.get("modes")
    if not isinstance(modes, list) or not modes:
        raise ValueError(f"{where}.modes 需为非空数组")
    for idx, mode in enumerate(modes):
        mode_where = f"{where}.modes[{idx}]"
        if not isinstance(mode, dict):
            raise ValueError(f"{mode_where} 需为对象")
        mode_unknown = set(mode) - _MODE_KEYS
        if mode_unknown:
            raise ValueError(
                f"{mode_where} 含未知配置项: {', '.join(sorted(mode_unknown))}"
            )
        if mode.get("when") is not None:
            _validate_predicate(mode["when"], f"{mode_where}.when")
        op = mode.get("op")
        if op not in _VALID_AGGREGATE_OPS:
            raise ValueError(
                f"{mode_where}.op 需为 snapshot / append / first / last 之一"
            )
        _validate_path_list(mode.get("value"), f"{mode_where}.value")
    separator = agg.get("separator")
    if separator is not None and not isinstance(separator, str):
        raise ValueError(f"{where}.separator 需为字符串")


def validate_extractors(mapping: Any) -> Any:
    """保存期校验环境 extractors。

    - 条件规则/模板对象：严格校验（结构、表达式、occurrence、aggregate、template、未知键），
      非法直接抛 ValueError（API 层转为 422）；
    - 字符串表达式：与历史行为一致，仅解析失败时告警、不阻断保存。
    """
    if mapping is None:
        return None
    if not isinstance(mapping, dict):
        raise ValueError("extractors 需为「字段 -> 表达式/规则」的对象")
    for field_name, value in mapping.items():
        where = f"extractors.{field_name}"
        if isinstance(value, str):
            try:
                compile_jsonpath(value, extended=True)
            except Exception as exc:
                # 与历史兼容：字符串路径不在保存期阻断，运行期按未命中降级
                logger.warning("%s JSONPath 表达式非法（保存不阻断）: %s", where, exc)
            continue
        if not isinstance(value, dict):
            raise ValueError(f"{where} 需为字符串 JSONPath 或条件规则/模板对象")
        unknown = set(value) - _SPEC_KEYS
        if unknown:
            raise ValueError(f"{where} 含未知配置项: {', '.join(sorted(unknown))}")
        parse_json = value.get("parse_json")
        if parse_json is not None:
            _validate_path_list(parse_json, f"{where}.parse_json")
        spec_output = value.get("output")
        if spec_output is not None and spec_output not in ("text", "json"):
            raise ValueError(f"{where}.output 需为 text 或 json")
        spec_template = value.get("template")
        if spec_template is not None:
            validate_jinja_template(spec_template, where=f"{where}.template")

        rules = value.get("rules")
        if rules is None and spec_template is None:
            raise ValueError(f"{where} 需至少配置 rules 或 template")
        if rules is not None:
            if not isinstance(rules, list) or not rules:
                raise ValueError(f"{where}.rules 需为非空规则列表")
            for index, rule in enumerate(rules):
                rule_where = f"{where}.rules[{index}]"
                if not isinstance(rule, dict):
                    raise ValueError(f"{rule_where} 需为对象")
                rule_unknown = set(rule) - _RULE_KEYS
                if rule_unknown:
                    raise ValueError(
                        f"{rule_where} 含未知配置项: {', '.join(sorted(rule_unknown))}"
                    )
                rule_tpl = rule.get("template")
                rule_output = rule.get("output")
                if rule_output is not None and rule_output not in ("text", "json"):
                    raise ValueError(f"{rule_where}.output 需为 text 或 json")
                if rule_tpl is not None:
                    if any(
                        rule.get(k) is not None
                        for k in ("path", "occurrence", "take", "take_join", "take_parent", "aggregate")
                    ):
                        raise ValueError(
                            f"{rule_where}.template 不能与 path / aggregate / take 等配置混用"
                        )
                    validate_jinja_template(rule_tpl, where=f"{rule_where}.template")
                    continue
                path = rule.get("path")
                if not isinstance(path, str) or not path.strip():
                    raise ValueError(f"{rule_where}.path 不能为空")
                _validate_expression(path, rule_where)
                if rule.get("aggregate") is not None:
                    if any(
                        rule.get(k) is not None
                        for k in ("occurrence", "take", "take_join", "take_parent")
                    ):
                        raise ValueError(
                            f"{rule_where}.aggregate 不能与 occurrence / take / take_join / take_parent 同时配置"
                        )
                    _validate_aggregate(rule["aggregate"], f"{rule_where}.aggregate")
                    continue
                occurrence = rule.get("occurrence", "first")
                if occurrence not in ("first", "last"):
                    try:
                        int(occurrence)
                    except (TypeError, ValueError) as exc:
                        raise ValueError(
                            f"{rule_where}.occurrence 需为 first / last / 非负整数下标"
                        ) from exc
                    if int(occurrence) < 0:
                        raise ValueError(f"{rule_where}.occurrence 下标不能为负数")
                for key in ("take", "take_parent"):
                    items = rule.get(key)
                    if items is None:
                        continue
                    if not isinstance(items, list) or not all(
                        isinstance(item, str) and item.strip() for item in items
                    ):
                        raise ValueError(f"{rule_where}.{key} 需为非空字符串数组")
                    for item in items:
                        _validate_relative(item, f"{rule_where}.{key}")
                join_spec = rule.get("take_join")
                if join_spec is not None:
                    join_where = f"{rule_where}.take_join"
                    if not isinstance(join_spec, dict):
                        raise ValueError(f"{join_where} 需为对象")
                    join_unknown = set(join_spec) - _JOIN_KEYS
                    if join_unknown:
                        raise ValueError(
                            f"{join_where} 含未知配置项: {', '.join(sorted(join_unknown))}"
                        )
                    join_fields = join_spec.get("fields")
                    if (
                        not isinstance(join_fields, list)
                        or not join_fields
                        or not all(isinstance(item, str) and item.strip() for item in join_fields)
                    ):
                        raise ValueError(f"{join_where}.fields 需为非空字符串数组")
                    for item in join_fields:
                        is_parent, relative = _split_parent_prefix(item)
                        field_where = f"{join_where}.fields"
                        if is_parent:
                            field_where += "（parent:: 前缀）"
                        _validate_relative(relative, field_where)
                    separator = join_spec.get("separator")
                    if separator is not None and not isinstance(separator, str):
                        raise ValueError(f"{join_where}.separator 需为字符串")
        for key in ("fallback_content", "legacy_fallback"):
            flag = value.get(key)
            if flag is not None and not isinstance(flag, bool):
                raise ValueError(f"{where}.{key} 需为布尔值")
    return mapping
