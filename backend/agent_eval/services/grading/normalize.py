"""答案契约判分的归一化工具：别名、单位、金额容差、文本比较。"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

# 全角标点与常见分隔符，比较前统一剔除
_PUNCTUATION = re.compile(r"[\s,，。、；;：:！!？?（）()【】\[\]“”\"'‘’《》<>·|/\\]+")
_NEGATIONS = ("未", "没有", "不会", "并非", "不是", "不存在", "未曾", "无任何")
# R2-D11 / R3-A09：紧邻目标词的中文否定前缀守卫。
# 仅当否定词紧贴目标词出现时才算否定（允许单字不/非/没/无/未紧邻），
# 绝不做 6 字窗口任意子串匹配，避免「非会员价，含税」「无优惠，含税」误伤。
_IMMEDIATE_NEGATION_PREFIXES = (
    "不存在",
    "无任何",
    "不包含",
    "未包含",
    "没有包含",
    "不带有",
    "没有带有",
    "不含",
    "未曾",
    "没有",
    "不会",
    "并非",
    "不是",
    # R4-A04：复合否定短语「不包含税/未包含税/没有包含税」在目标词「含税」前
    # 紧邻前缀只剩下「不包/未包/没有包」；补入动词词干避免真否定被误判正向命中。
    "不包",
    "未包",
    "没有包",
    "不带",
    "未带",
    "没有带",
    "不具",
    "未具",
    "没有具",
    "未",
    "不",
    "非",
    "没",
    "无",
)
# 保留旧常量名供既有导入兼容（实际匹配逻辑见 _ends_with_negation）。
_VALUE_NEGATIONS = _IMMEDIATE_NEGATION_PREFIXES


def normalize_text(text: str | None) -> str:
    """压缩空白与标点，便于中文短实体匹配。"""
    if not text:
        return ""
    return _PUNCTUATION.sub("", str(text)).lower()


def variants(term: str, aliases: dict[str, list[str]] | None) -> list[str]:
    """返回某个期望值的全部等价写法（含别名与原文）。"""
    result: list[str] = [str(term)]
    for canonical, alternatives in (aliases or {}).items():
        group = [canonical, *alternatives]
        if any(str(term) == item for item in group):
            for item in group:
                if item not in result:
                    result.append(str(item))
    return result


_NUMERIC_TOKEN = re.compile(r"^[0-9A-Za-z_.\-]+$")


def contains_any(text: str, terms: list[str]) -> str | None:
    """返回首个在文本中命中的写法。

    纯数字 / ASCII 字母数字 token 必须整词命中（边界校验），避免 ``10`` 命中 ``共100笔``、
    ``10.5`` 或 ``210``；中文及混合词保持子串匹配。
    """
    normalized = normalize_text(text)
    for term in terms:
        if candidate_in(normalize_text(term), normalized, raw_text=text):
            return term
    return None


def candidate_in(candidate: str, normalized_text: str, *, raw_text: str | None = None) -> bool:
    """单个写法是否命中文本。

    数字 / ASCII token 在**保留标点的原文**上做边界匹配（``(?<![0-9A-Za-z_.])token(?![0-9A-Za-z_.])``），
    这样 ``A2024001（2026-10）`` 仍能命中 ``A2024001``，而 ``10`` 不会命中 ``100`` / ``10.5`` / ``210``。
    """
    if not candidate:
        return False
    if _NUMERIC_TOKEN.match(candidate):
        lowered = str(raw_text if raw_text is not None else normalized_text).lower()
        if _token_boundary_match(lowered, candidate.lower()):
            return True
        # 千分位金额：1,234.50 需能命中 1234.50
        if "," in lowered:
            return _token_boundary_match(lowered.replace(",", ""), candidate.lower())
        return False
    return candidate in normalized_text


def _token_boundary_match(text: str, token: str) -> bool:
    pattern = re.compile(r"(?<![0-9A-Za-z_.])" + re.escape(token) + r"(?![0-9A-Za-z_.])")
    return pattern.search(text) is not None


def to_decimal(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, AttributeError, TypeError):
        return None


def close_enough(actual: Any, expected: Any, tolerance: float) -> bool:
    left = to_decimal(actual)
    right = to_decimal(expected)
    if left is None or right is None:
        return str(actual).strip() == str(expected).strip()
    return abs(left - right) <= Decimal(str(tolerance or 0)) + Decimal("1e-9")


def money_tolerance(
    unit: str | None, tolerance: float | None, tolerances: dict[str, float] | None
) -> float:
    """按单位取默认容差：金额 0.01，百分比 0.1；显式 ``tolerance=0`` 表示精确匹配（P2-02）。"""
    if tolerance is not None:
        return float(tolerance)
    table = tolerances or {}
    if (unit or "CNY").upper() in {"CNY", "RMB", "元", "YUAN"}:
        return float(table.get("money", 0.01))
    if (unit or "").upper() in {"%", "PERCENT"}:
        return float(table.get("percent", 0.1))
    return 0.0


def is_negated(
    text: str,
    phrase: str,
    window: int = 6,
    *,
    negations: tuple[str, ...] | None = None,
) -> bool:
    """判断短语是否处在否定语境中（例如「未出现系统错误」不算违规）。

    ``negations`` 可传入扩展否定词集合（R2-D11 集合值匹配使用 ``_VALUE_NEGATIONS``）。
    仅当短语的所有出现都处于否定语境中才返回 True。
    """
    markers = negations if negations is not None else _NEGATIONS
    index = text.find(phrase)
    while index >= 0:
        prefix = text[max(0, index - window) : index]
        if any(negation in prefix for negation in markers):
            index = text.find(phrase, index + 1)
            continue
        return False
    return True


def _bounded_text(text: str) -> str:
    """把标点/空白替换为边界哨兵，保留分句边界，防止否定词跨标点误匹配。"""
    return _PUNCTUATION.sub("\x00", str(text or "")).lower()


def _normalize_with_index(text: str) -> tuple[str, list[int]]:
    """与 ``normalize_text`` 同口径删除分隔符，并保留每个归一化字符的原文索引。

    R4-A03：待匹配文本与目标词必须使用同一归一化基座，同时否定守卫需要回看原文
    中紧邻目标词之前的字符（不能被删除的分隔符把否定词和词干拉近或拆散）。
    """
    chars: list[str] = []
    index_map: list[int] = []
    for index, char in enumerate(str(text or "")):
        if _PUNCTUATION.fullmatch(char):
            continue
        lowered = char.lower()
        if len(lowered) == 1:
            chars.append(lowered)
            index_map.append(index)
        else:  # pragma: no cover - 罕见 Unicode 大小写展开
            for piece in lowered:
                chars.append(piece)
                index_map.append(index)
    return "".join(chars), index_map


def _format_token_match(
    term_text: str,
    stripped: str,
    lowered: str,
) -> str | None:
    """数字 / ASCII 整词匹配（保留原边界语义，并复用紧邻否定判断）。"""
    token = stripped.lower()
    regex = re.compile(
        r"(?<![0-9A-Za-z_.])" + re.escape(token) + r"(?![0-9A-Za-z_.])"
    )
    for match in regex.finditer(lowered):
        prefix = lowered[max(0, match.start() - 8) : match.start()]
        if not _is_immediately_negated(prefix):
            return term_text
    if "," in lowered:
        compact = lowered.replace(",", "")
        for match in regex.finditer(compact):
            prefix = compact[max(0, match.start() - 8) : match.start()]
            if not _is_immediately_negated(prefix):
                return term_text
    return None


def _ends_with_negation(prefix: str) -> bool:
    return any(prefix.endswith(marker) for marker in _IMMEDIATE_NEGATION_PREFIXES)


def _is_immediately_negated(prefix: str) -> bool:
    # 只看紧邻目标词结尾的否定前缀（允许「并非/不是/不含/无任何」等多字形式）。
    return _ends_with_negation(prefix)


def contains_any_unnegated(
    text: str,
    terms: list[str],
    window: int = 6,
) -> str | None:
    """返回首个在文本中以非否定语境命中的写法（R2-D11 / R3-A09 / R4-A03 / R4-A04）。

    与 :func:`contains_any` 保持相同边界语义（数字/ASCII 整词匹配），但额外拒绝
    紧邻目标词的明确否定前缀命中，确保「不含税」「不包含税」不会命中期望值
    「含税」，同时不再因「非会员价，含税」「无优惠，含税」等无关否定字误判否定。

    R4-A03：非数字文本与目标词都按「删除分隔符（空白/标点）」后的字符索引匹配，
    再映射回原文判断紧邻否定前缀。这样禁用词「含税」对「含 税 / 含，税 /
    含\u3000税」同样命中（MustNot 安全闸门不可用插入分隔符绕过），而带内部
    分隔符的期望值「北京、上海 / USD/CNY / A B」也能与答案同一基座匹配。
    """
    del window  # 保留签名兼容；否定判断只认紧邻前缀，不使用宽窗口
    raw = text or ""
    lowered_raw = raw.lower()
    for term in terms or []:
        term_text = str(term or "")
        if not term_text:
            continue
        stripped = term_text.strip()
        if _NUMERIC_TOKEN.match(stripped):
            hit = _format_token_match(term_text, stripped, lowered_raw)
            if hit is not None:
                return hit
            continue
        norm_term, _term_index = _normalize_with_index(term_text)
        if not norm_term:
            continue
        normalized_text, index_map = _normalize_with_index(raw)
        start = 0
        while True:
            index = normalized_text.find(norm_term, start)
            if index < 0:
                break
            raw_index = index_map[index]
            # 否定前缀直接回看原文（保留分隔符），确保否定词必须紧贴目标词且不跨分句。
            prefix = raw[max(0, raw_index - 8) : raw_index]
            if not _is_immediately_negated(prefix):
                return term_text
            start = index + 1
    return None


def find_phrase_violation(text: str, phrases: list[str], window: int = 6) -> str | None:
    """返回第一个未被否定的违规短语（忽略大小写与标点/空白差异）。"""
    raw = text or ""
    normalized_text = normalize_text(raw)
    for phrase in phrases or []:
        if not phrase:
            continue
        if phrase in raw and not is_negated(raw, phrase, window):
            return phrase
        norm_phrase = normalize_text(phrase)
        if norm_phrase and norm_phrase in normalized_text and not is_negated(
            normalized_text, norm_phrase, window
        ):
            return phrase
    return None


def dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered
