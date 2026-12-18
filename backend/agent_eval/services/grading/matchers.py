"""确定性事实匹配器：金额/集合/日期/布尔。

本模块**不依赖任何 LLM**，金额、实体、日期一律由代码判定。
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Any

from agent_eval.schemas.case import FactAtom
from agent_eval.services.grading.normalize import (
    candidate_in,
    contains_any,
    contains_any_unnegated,
    iter_unnegated_numbers,
    money_tolerance,
    normalize_date_text,
    normalize_for_token_match,
    normalize_text,
    to_decimal,
    variants,
)
from agent_eval.services.grading.types import Claim, FactOutcome
from agent_eval.services.name_binding import (
    match_number,
    normalize_name,
    number_spans,
)


def fact_names(
    fact: FactAtom, envelope_aliases: dict[str, list[str]] | None = None
) -> list[str]:
    """汇总事实可接受的名称：label + 事实别名 + id + 包络级别名。"""
    names: list[str] = []
    if fact.label:
        names.append(str(fact.label))
    names.extend(str(item) for item in (getattr(fact, "aliases", None) or []))
    if fact.id:
        names.append(str(fact.id))
    for canonical, alternatives in (envelope_aliases or {}).items():
        group = [str(canonical), *[str(item) for item in alternatives or []]]
        if any(normalize_name(item) in {normalize_name(name) for name in names} for item in group):
            names.extend(group)
    seen: set[str] = set()
    ordered: list[str] = []
    for name in names:
        key = normalize_name(name)
        if not key or key in seen:
            continue
        seen.add(key)
        ordered.append(name)
    return ordered


def match_fact(
    fact: FactAtom,
    answer: str,
    claims: list[Claim],
    tolerances: dict[str, float] | None = None,
    *,
    is_gate: bool = True,
    aliases: dict[str, list[str]] | None = None,
    vocabulary: dict[str, list[str]] | None = None,
) -> FactOutcome:
    """按事实类型选择匹配器，返回统一判定结果。"""
    kind = str(fact.kind)
    if kind == "scalar":
        return _match_scalar(fact, answer, claims, tolerances, is_gate, aliases, vocabulary)
    if kind in {"set", "topk"}:
        return _match_set(fact, answer, is_gate, aliases=aliases)
    if kind == "date":
        return _match_date(fact, answer, claims, is_gate)
    if kind in {"boolean", "text"}:
        return _match_keyword(fact, answer, is_gate)
    return FactOutcome(
        fact_id=fact.id,
        kind=kind,
        label=fact.label,
        expected=fact.value,
        actual=None,
        passed=False,
        reason=f"不支持的事实类型: {kind}",
        is_gate=is_gate,
        degraded=True,
    )


def _match_scalar(
    fact: FactAtom,
    answer: str,
    claims: list[Claim],
    tolerances: dict[str, float] | None,
    is_gate: bool,
    aliases: dict[str, list[str]] | None = None,
    vocabulary: dict[str, list[str]] | None = None,
) -> FactOutcome:
    expected = fact.value
    tolerance = money_tolerance(fact.unit, fact.tolerance, tolerances)
    numbers = [
        claim.value
        for claim in claims
        if claim.kind == "number" and isinstance(claim.value, (int, float))
    ]
    names = fact_names(fact, aliases)
    result = match_number(
        answer,
        expected,
        tolerance,
        names,
        number_spans(answer, names, kind="auto"),
        group_key=str(fact.id),
        other_groups=vocabulary,
        claims=claims,
        require_name=bool(getattr(fact, "require_name", False)),
    )
    return FactOutcome(
        fact_id=fact.id,
        kind="scalar",
        label=fact.label,
        expected={
            "value": expected,
            "unit": fact.unit,
            "tolerance": tolerance,
            "time_scope": fact.time_scope,
            "names": names,
        },
        actual={
            "numbers": numbers,
            "bound_value": result.bound_value,
            "bound_name": result.bound_name,
            "mode": result.mode,
        },
        passed=result.passed,
        reason=result.reason,
        evidence_ref=result.evidence or None,
        is_gate=is_gate,
        mode=result.mode,
        bound_name=result.bound_name,
        conflict_name=result.conflict_name,
    )


def _value_variants(
    value: str,
    fact_aliases: Any,
    envelope_aliases: dict[str, list[str]] | None,
) -> list[str]:
    """合并包络级别名映射与单条事实别名列表，避免 list 传入 dict.items() 崩溃。"""
    alias_map: dict[str, list[str]] = {}
    if isinstance(envelope_aliases, dict):
        for canonical, alts in envelope_aliases.items():
            alias_map[str(canonical)] = [str(item) for item in (alts or [])]
    if isinstance(fact_aliases, dict):
        for canonical, alts in fact_aliases.items():
            alias_map.setdefault(str(canonical), []).extend(
                str(item) for item in (alts or [])
            )
    candidates = variants(value, alias_map)
    if isinstance(fact_aliases, list):
        for item in fact_aliases:
            text = str(item or "").strip()
            if text and text not in candidates:
                candidates.append(text)
    return candidates


_ANSWER_NUMBER_RE = re.compile(r"(?<![0-9A-Za-z_.])-?\d+(?:,\d{3})*(?:\.\d+)?")


def _answer_numbers(text: str) -> list[Decimal]:
    """提取答案中出现的全部数值（含千分位金额，不排除否定语境）。

    字母数字编码（如订单号 ``A2024001``）中的数字不计入，避免被误当作金额 / 笔数。
    R6-A01 / SR-08：复用统一 token 归一化基座（含 U+2212 折叠）。
    需要遵守「不含10」等否定守卫的集合 / MustNot 场景请使用
    :func:`iter_unnegated_numbers`。
    """
    values: list[Decimal] = []
    for match in _ANSWER_NUMBER_RE.finditer(normalize_for_token_match(text)):
        parsed = to_decimal(match.group(0))
        if parsed is not None:
            values.append(parsed)
    return values


def _set_value_aliases(fact: FactAtom) -> Any:
    """集合值别名：显式 value_aliases 优先，None 时兼容历史 aliases。"""
    explicit = getattr(fact, "value_aliases", None)
    if explicit is not None:
        return explicit
    return getattr(fact, "aliases", None)


def _match_set(
    fact: FactAtom,
    answer: str,
    is_gate: bool,
    *,
    aliases: dict[str, list[str]] | None = None,
) -> FactOutcome:
    fact_value_aliases = _set_value_aliases(fact)
    names = fact_names(fact, aliases)
    require_name = bool(getattr(fact, "require_name", False))
    name_present = True
    if require_name and names:
        normalized_answer = normalize_text(answer)
        name_present = any(
            candidate_in(normalize_text(name), normalized_answer, raw_text=answer)
            for name in names
        )
    matched: list[str] = []
    missing: list[str] = []
    answer_numbers: list[Decimal] | None = None
    for value in fact.values:
        candidates = _value_variants(value, fact_value_aliases, aliases)
        expected_number = to_decimal(value)
        hit = False
        if expected_number is not None:
            # 期望元素是数字：优先与答案中的数值做等价比较（10 == 10.00），再回退边界文本匹配
            if answer_numbers is None:
                # SR-08：「不含10」不得误过正向 set ["10"]。
                answer_numbers = iter_unnegated_numbers(answer)
            hit = any(
                abs(actual - expected_number) <= Decimal("1e-9") for actual in answer_numbers
            )
        if not hit:
            # R2-D11：拒绝否定语境中的子串命中（如「不含税」不命中「含税」）
            hit = contains_any_unnegated(answer, candidates) is not None
        if hit:
            matched.append(value)
        else:
            missing.append(value)
    passed = not missing
    reason = ""
    if not passed:
        reason = f"缺少: {', '.join(missing)}"
    elif not name_present:
        passed = False
        reason = "缺少事实名称绑定"
    return FactOutcome(
        fact_id=fact.id,
        kind=str(fact.kind),
        label=fact.label,
        expected={"values": list(fact.values), "time_scope": fact.time_scope},
        actual={
            "matched": matched,
            "missing": missing,
            "name_bound": name_present,
        },
        passed=passed,
        reason=reason,
        is_gate=is_gate,
    )


_DATE_YMD_RE = re.compile(
    r"(?<!\d)(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})(?!\d)\s*[日号]?"
)
_DATE_YM_RE = re.compile(r"(?<!\d)(\d{4})\s*[-/.年]\s*(\d{1,2})(?!\d)\s*月?")
_DATE_YMD_LIKE_TAIL_RE = re.compile(r"^\s*[-/.]\s*(\d+)")
_DATE_ZH_DAY_TAIL_RE = re.compile(r"^\s*\d+\s*[日号]")


def _valid_date_parts(y: str, m: str, d: str) -> bool:
    try:
        date(int(y), int(m), int(d))
    except ValueError:
        return False
    return True


def _canonical_dates(text: str) -> set[str]:
    """把文本中的常见日期/账期写法（如 2025年3月5日 / 2025/3/5 / 2025-03-05）归一化为标准 ISO 串。"""
    normalized = normalize_date_text(text)
    found: set[str] = set()
    full_dates: set[str] = set()
    for y, m, d in _DATE_YMD_RE.findall(normalized):
        # P2-05：过滤非法月/日（如 2025年3月51日 / 2025年2月30日），不得补加年月前缀。
        if not _valid_date_parts(y, m, d):
            continue
        canonical = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        full_dates.add(canonical)
        found.add(canonical)
    # 有效完整日期的年月前缀仍保留（供仅期望 YYYY-MM 的事实匹配）。
    for canonical in full_dates:
        found.add(canonical[:7])
    for match in _DATE_YM_RE.finditer(normalized):
        y, m = match.group(1), match.group(2)
        if not (1 <= int(y) <= 9999 and 1 <= int(m) <= 12):
            continue
        tail = normalized[match.end():]
        if match.group(0).rstrip().endswith("月") and _DATE_ZH_DAY_TAIL_RE.match(tail) is not None:
            # 合法中文完整日期（如 2025年3月5日 / 2025年3月5号）已在 full_dates 中保留年月前缀；
            # 畸形超长日（如 2025年3月051日 / 051号）不得切片出假账期，
            # 而 “2025年3月100元” 无“日/号”仍放行。
            continue
        tail_match = _DATE_YMD_LIKE_TAIL_RE.match(tail)
        if tail_match is not None:
            # 后接数字段：仅当该段本身是合法日期起点（区间如 2025-03-2025-04）才保留，
            # 否则属于 malformed 超长日串（如 2025-03-051），不得切片出假账期。
            digit_start = match.end() + tail_match.start(1)
            if _DATE_YM_RE.match(normalized, digit_start) is None:
                continue
        found.add(f"{int(y):04d}-{int(m):02d}")
    return found


def _full_dates(text: str) -> set[str]:
    """文本中的完整日期（年月日）归一化为 ``YYYY-MM-DD``。"""
    return {
        f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
        for y, m, d in _DATE_YMD_RE.findall(normalize_date_text(text))
        if _valid_date_parts(y, m, d)
    }


def _match_date(
    fact: FactAtom,
    answer: str,
    claims: list[Claim],
    is_gate: bool,
) -> FactOutcome:
    expected = str(fact.value)
    dates = [str(claim.value) for claim in claims if claim.kind == "date"]
    normalized_expected = normalize_text(expected)
    expected_canonical = _canonical_dates(expected)
    answer_canonical = _canonical_dates(answer)
    for item in dates:
        answer_canonical.update(_canonical_dates(item))
    hit = (
        expected in dates
        or bool(expected_canonical and expected_canonical.issubset(answer_canonical))
        or (
            not expected_canonical
            and bool(normalized_expected)
            and normalized_expected in normalize_text(answer)
        )
    )
    return FactOutcome(
        fact_id=fact.id,
        kind="date",
        label=fact.label,
        expected={"value": expected, "time_scope": fact.time_scope},
        actual={"dates": dates},
        passed=hit,
        reason="" if hit else f"未在答案中找到日期 {expected}",
        is_gate=is_gate,
    )


def _as_bool_expectation(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"false", "0", "no", "否", "无", "不"}:
            return False
        if lowered in {"true", "1", "yes", "是", "有"}:
            return True
    return bool(value)


def _match_keyword(fact: FactAtom, answer: str, is_gate: bool) -> FactOutcome:
    keywords = [item for item in (fact.keywords or []) if item]
    if not keywords:
        return FactOutcome(
            fact_id=fact.id,
            kind=str(fact.kind),
            label=fact.label,
            expected=fact.value,
            actual=None,
            passed=False,
            reason="语义类事实缺少 keywords，且当前无可用语义判定",
            is_gate=is_gate,
            degraded=True,
        )
    normalized = normalize_text(answer)
    hits = [
        item
        for item in keywords
        if candidate_in(normalize_text(item), normalized, raw_text=answer)
    ]
    expect_present = _as_bool_expectation(fact.value)
    passed = bool(hits) == expect_present
    return FactOutcome(
        fact_id=fact.id,
        kind=str(fact.kind),
        label=fact.label,
        expected={"value": fact.value, "keywords": keywords},
        actual={"hits": hits},
        passed=passed,
        reason="" if passed else "语义线索未满足",
        is_gate=is_gate,
    )


def match_banned(
    fact: FactAtom,
    answer: str,
    *,
    aliases: dict[str, list[str]] | None = None,
    tolerances: dict[str, float] | None = None,
) -> str | None:
    """MustNot 事实：命中即返回被命中的期望值。

    * ``scalar``：按数值等价 / 容差比较（禁止值 ``999.0`` 不得误命中 ``1,999.00``，
      ``10.0`` 必须命中 ``共10元``）；
    * ``date``：按归一化日期集合交集判定；
    * ``set`` / ``topk``：期望元素数值等价或边界文本命中；
    * ``text`` / ``boolean``：短语违规检测。
    """
    kind = str(fact.kind)
    fact_aliases = _set_value_aliases(fact)
    if kind in {"set", "topk"}:
        fact_value_aliases = _set_value_aliases(fact)
        answer_numbers: list[Decimal] | None = None
        for value in fact.values:
            expected_number = to_decimal(value)
            hit = False
            if expected_number is not None:
                if answer_numbers is None:
                    # R6-A02：数字等价命中同样遵守紧邻否定守卫（「不含10」不误报）。
                    answer_numbers = iter_unnegated_numbers(answer)
                hit = any(
                    abs(actual - expected_number) <= Decimal("1e-9")
                    for actual in answer_numbers
                )
            if not hit:
                hit = (
                    contains_any_unnegated(
                        answer, _value_variants(value, fact_value_aliases, aliases)
                    )
                    is not None
                )
            if hit:
                return value
        return None
    if fact.value is None:
        return None
    text = answer or ""
    if kind in {"text", "boolean"}:
        # R5-A12：与 set/topk 统一复用 contains_any_unnegated 归一化 + 紧邻否定基座。
        hit = contains_any_unnegated(
            text, _value_variants(str(fact.value), fact_aliases, aliases)
        )
        return str(hit) if hit is not None else None
    if kind == "date":
        # 仅比较完整日期（年月日）：年月前缀相同不算命中（2025-03-05 ≠ 2025-03-06）
        normalized_expected = normalize_text(str(fact.value))
        expected_full = _full_dates(str(fact.value))
        expected_canonical = _canonical_dates(str(fact.value))
        text_full = _full_dates(text)
        if expected_full:
            if expected_full & text_full:
                return str(fact.value)
        elif expected_canonical and expected_canonical & _canonical_dates(text):
            return str(fact.value)
        # 已识别为日期的事实不得再走原始子串兜底，否则 2025-03-051/12025-03-05
        # 会被误判为包含 2025-03-05。
        if expected_full or expected_canonical:
            return None
        if normalized_expected and normalized_expected in normalize_text(text):
            return str(fact.value)
        return None
    if kind == "scalar":
        expected_number = to_decimal(fact.value)
        if expected_number is not None:
            tolerance = Decimal(str(money_tolerance(fact.unit, fact.tolerance, tolerances)))
            # R6-A01 / R6-A02：统一 token 归一化 + 紧邻否定守卫，覆盖变体与「不含10」。
            for actual in iter_unnegated_numbers(text):
                if abs(actual - expected_number) <= tolerance + Decimal("1e-9"):
                    return str(fact.value)
            return None
    if contains_any(text, _value_variants(str(fact.value), fact_aliases, aliases)):
        return str(fact.value)
    return None


def outcome_from_dict(item: dict[str, Any]) -> FactOutcome:
    """从持久化结构还原（供离线重判/报告回放）。"""
    return FactOutcome(
        fact_id=str(item.get("fact_id") or ""),
        kind=str(item.get("kind") or "scalar"),
        label=item.get("label"),
        expected=item.get("expected"),
        actual=item.get("actual"),
        passed=bool(item.get("passed")),
        reason=str(item.get("reason") or ""),
        evidence_ref=item.get("evidence_ref"),
        is_gate=bool(item.get("is_gate", True)),
        degraded=bool(item.get("degraded")),
        mode=str(item.get("mode") or ""),
        bound_name=item.get("bound_name"),
        conflict_name=item.get("conflict_name"),
    )
