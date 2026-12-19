"""答案契约判分的归一化工具：别名、单位、金额容差、文本比较。"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

# 全角标点与常见分隔符（保留旧正则名兼容既有导入）
_PUNCTUATION = re.compile(r"[\s,，。、；;：:！!？?（）()【】\[\]“”\"'‘’《》<>·|/\\]+")
# R5-A10 / R6-A01 / R6-A03：显式不可见 / 零宽 / 格式控制字符与省略号、破折号、
# 波浪号、数学负号/波浪号变体等分隔符。
_SYMBOL_SEPARATOR_CHARS = frozenset(
    "~～\u223c\u02dc"
    "\u2212\uff0d\uff5e"
    "\u2010\u2011\u2012\u2013\u2014\u2015"
    "\u2026\u2796\ufe63\ufe58\u2043\u30fc"
    "\u301c\u3030\u058a\u2053\u02d7\u00af"
)
#: R7-A01：不可见/格式控制字符在所有匹配路径中统一剥离。
_INVISIBLE_TOKEN_CHARS = frozenset(
    "\u200b\u200c\u200d\u200e\u200f"
    "\ufeff\u2060\u00ad\u180e\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
_EXPLICIT_IGNORABLE = frozenset(
    "~～|<>·…—–―‒‐‑"
    "\u2212\u223c\u02dc\uff0d\uff5e"
    "\u2010\u2011\u2012\u2013\u2014\u2015"
    "\u2796\ufe63\ufe58\u2043\u30fc"
    "\u200b\u200c\u200d\u200e\u200f"
    "\ufeff\u2060\u00ad\u180e\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)
#: 日期解析中的破折号/连字符/数学负号变体，统一折叠为 ASCII ``-``。
_DATE_DASH_CHARS = frozenset(
    "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\uff0d\ufe63\ufe58\u2043\u2796"
)
#: 数字 / 日期 / 标识符中有语义的标点，不按分隔符剥离。
_KEEP_PUNCTUATION = frozenset(".-_+%@$#")
#: P1-02：连字符/破折号变体（仅用于“词中插入连字符”的回退匹配，不得剥离小数点等其余保留标点）。
_DASH_STRIP_CHARS = frozenset("-\u2010\u2011\u2012\u2013\u2014\u2015")
_NUMERIC_SIGN_CHARS = frozenset(
    "-\u2212\uff0d\ufe63\ufe58\u2796\u2010\u2011\u2012\u2013\u2014\u2015"
)
_NUMERIC_SIGN_TRANSLATE = str.maketrans(
    {char: "-" for char in _NUMERIC_SIGN_CHARS if char != "-"}
)


def _normalize_numeric_signs(text: str | None) -> str:
    """D-04：把所有 Unicode/全角/破折号负号统一折叠为 ASCII ``-``（长度 1:1）。"""
    return str(text or "").translate(_NUMERIC_SIGN_TRANSLATE)


def _is_unary_sign_at(raw: str, sign_index: int) -> bool:
    """R-01 / D-04：判断指定位置的连字符/破折号是否为真正一元负号。

    仅当符号后（允许零宽不可见字符）紧跟数字，且符号前（跳过同行空白）不是
    ASCII 数字 / 字母或 ``)]}%`` 时才视为一元负号；Markdown 列表 ``- 100``、
    范围 ``10 - 20`` 与连接符均按正数边界处理，而 ``-10`` / ``答案-10`` /
    ``变化 -10`` / ``利润-10元`` 保持负数语义。
    """
    if sign_index < 0 or sign_index >= len(raw):
        return False
    if raw[sign_index] not in _NUMERIC_SIGN_CHARS:
        return False
    next_idx = sign_index + 1
    while next_idx < len(raw) and _is_invisible_char(raw[next_idx]):
        next_idx += 1
    if next_idx >= len(raw) or not raw[next_idx].isdigit():
        return False
    prev_idx = sign_index - 1
    while (
        prev_idx >= 0
        and raw[prev_idx].isspace()
        and raw[prev_idx] not in "\n\r"
    ):
        prev_idx -= 1
    if prev_idx < 0:
        return True
    prev = raw[prev_idx]
    if prev in "\n\r":
        return True
    return not (
        prev.isdigit()
        or (prev.isascii() and prev.isalpha())
        or prev in ")]}%"
    )


def _is_unary_numeric_sign(raw: str, number_start: int) -> bool:
    """兼容入口：``number_start`` 为符号后一位（历史调用口径）。"""
    return _is_unary_sign_at(raw, number_start - 1)


def _has_unary_sign_before(raw: str, number_start: int) -> bool:
    """判断数字前（允许中间有空白 / 零宽字符）是否存在真正的一元负号。"""
    sign_idx = number_start - 1
    while sign_idx >= 0 and (
        raw[sign_idx].isspace() or _is_invisible_char(raw[sign_idx])
    ):
        sign_idx -= 1
    if sign_idx < 0 or raw[sign_idx] not in _NUMERIC_SIGN_CHARS:
        return False
    return _is_unary_sign_at(raw, sign_idx)


_NEGATIONS = ("未", "没有", "不会", "并非", "不是", "不存在", "未曾", "无任何")
# R2-D11 / R3-A09 / R5-A11：紧邻目标词的中文否定前缀守卫（最长匹配优先，支持组合与双重否定）。
_IMMEDIATE_NEGATION_PREFIXES = (
    "不再包含",
    "不再带有",
    "不再具有",
    "没有包含",
    "没有带有",
    "没有具备",
    "不再包",
    "不再带",
    "不再具",
    "不再含",
    "不再有",
    "不再",
    "不存在",
    "无任何",
    "不包含",
    "未包含",
    "不带有",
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
#: 保留旧常量名供既有导入兼容（实际匹配逻辑见 _is_immediately_negated）。
_VALUE_NEGATIONS = _IMMEDIATE_NEGATION_PREFIXES
#: 否定词与目标词之间允许出现的常见动词桥接（如「未出现系统错误」），仅在后续“去桥接后
#: 紧邻否定词”时生效，避免「没有优惠，含税」跨分句误判。
_NEGATION_BRIDGES = (
    "检测到",
    "检测",
    "出现",
    "发现",
    "存在",
    "发生",
    "包含",
    "含有",
    "带有",
    "具备",
    "具有",
    "命中",
    "任何",
    "所有",
    "相关",
    "此类",
    "异常",
    "版本",
    "到",
    "过",
    "的",
    "在",
    "包",
    "带",
    "具",
    "含",
    "有",
)


def _fold_char(char: str) -> str:
    """R6-A01：单码点 NFKC 兼容折叠（覆盖全角数字/字母等未显式列出的变体）。"""
    normalized = unicodedata.normalize("NFKC", char)
    if len(normalized) == 1 and normalized != char:
        return normalized
    return char


def _is_invisible_char(char: str) -> bool:
    """R7-A01 / R8-A08：Unicode 不可见 / 格式控制字符（Cf/Cc/Cs 与显式零宽集合）。

    空白类控制字符（``\\n`` / ``\\t`` / ``\\r`` / ``\\x0b`` / ``\\x0c`` 等，
    ``char.isspace()`` 为真）必须保留为 token 边界，不得作为不可见字符删除，
    否则多行/制表符文本中的独立数字会粘连（``10\\n20`` → ``1020``）。
    """
    if char in _INVISIBLE_TOKEN_CHARS:
        return True
    if char.isspace():
        return False
    return unicodedata.category(char) in {"Cf", "Cc", "Cs"}


def _is_ignorable_char(char: str) -> bool:
    """R5-A10 / R6-A01 / R6-A03 / R7-A02：按 Unicode 类别与兼容折叠统一识别分隔/不可见字符。"""
    if char in _EXPLICIT_IGNORABLE or char in _SYMBOL_SEPARATOR_CHARS:
        return True
    if char.isspace():
        return True
    if _is_invisible_char(char):
        return True
    category = unicodedata.category(char)
    if category.startswith("P"):
        return char not in _KEEP_PUNCTUATION
    # R6-A03 / R7-A02：未被显式集合覆盖的同类符号/修饰符（NFKC 折叠后等同分隔符）也忽略，
    # 避免再次漏掉单个码点绕过 MustNot。
    folded = unicodedata.normalize("NFKC", char)
    return bool(
        len(folded) == 1
        and folded != char
        and (folded in _EXPLICIT_IGNORABLE or folded in _SYMBOL_SEPARATOR_CHARS)
    )


def normalize_text(text: str | None) -> str:
    """压缩空白与标点（含零宽 / 格式控制字符），便于中文短实体匹配。

    A4-04：先对每个字符做 NFKC 兼容折叠再判断是否可忽略，保证全角
    ``．`` / ``－`` / ``＿`` 折叠为 ASCII ``.`` / ``-`` / ``_`` 后命中
    ``_KEEP_PUNCTUATION`` 而不会被误删（``normalize_text("3．5") == "3.5"``、
    ``normalize_text("A－B") == "a-b"``）；折叠顺序与 ``normalize_for_token_match``
    保持一致，全角 ``～`` 折叠为 ``~`` 后仍按分隔符剥离。
    """
    if not text:
        return ""
    raw_str = str(text)
    chars: list[str] = []
    for index, char in enumerate(raw_str):
        if char in _NUMERIC_SIGN_CHARS and _is_unary_sign_at(raw_str, index):
            # R-02：一元负号位置的 Unicode 数学负号/破折号统一折为 ASCII '-'，
            # 保持与标量/数值 token 路径同口径，且不破坏普通中文破折号分隔符语义。
            folded = "-"
        else:
            folded = _fold_char(char)
        if _is_ignorable_char(folded):
            continue
        chars.append(folded)
    return "".join(chars).lower()


#: 常见区间/省略符号在日期文本中保持边界语义，不折为日期连字符 ``-``。
#:
#: R1-B-01 产品口径（架构决策选项 1）：**仅** ``~`` / ``～`` / ``…`` 视为确定性
#: 日期区间分隔符，不引入“混合破折号/波浪线即区间”的启发式。em dash（``—``）、
#: 波浪线变体（``〜`` / ``∼`` / ``˜``）等仍按日期分隔符折叠为 ``-``，以保护
#: ``2025—03—05`` / ``2025〜03〜05`` / ``2025˜03˜05`` 等既有合法日期契约；因此
#: ``账期 2025-03—05`` 仍按 ``2025-03-05`` 处理（不是假日期），而
#: ``账期 2025-03~05`` / ``2025-03~2025-04`` 因 ``~`` 保留为边界不生成完整日期。
#: 日期正则边界 ``(?<!\d)`` / ``(?!\d)`` 由 ``grading.matchers`` 的日期正则负责，
#: 可阻止 ``2025-03—2025-04`` / ``2025-03-051`` / ``12025-03-05`` 误命中。
_DATE_RANGE_EXCLUDED = frozenset("~～\u2026")


def normalize_date_text(text: str | None) -> str:
    """R6-A01 / R7-A02 / R8-A03：日期匹配归一化：剥离零宽/控制字符，各类破折号/负号统一为 ``-``。

    R1-B-01 产品口径（架构决策选项 1）：仅 ``~`` / ``～`` / ``…`` 作为确定性日期区间
    分隔符原样保留；其余破折号/波浪线变体（``—`` / ``〜`` / ``∼`` / ``˜`` 等）
    统一折叠为 ``-`` 参与日期解析，不添加混合破折号区间启发式，保持
    ``2025—03—05``、``2025〜03〜05``、``2025˜03˜05`` 与 ``2025-03—05`` 的既有契约。
    """
    if not text:
        return ""
    chars: list[str] = []

    def _is_date_dash(char: str) -> bool:
        if char in _DATE_RANGE_EXCLUDED:
            return False
        return (
            char in _DATE_DASH_CHARS
            or char in _SYMBOL_SEPARATOR_CHARS
            or unicodedata.category(char) == "Pd"
        )

    def _append_char(char: str) -> None:
        if _is_invisible_char(char):
            return
        if _is_date_dash(char):
            chars.append("-")
            return
        chars.append(char)

    for raw_char in str(text):
        # R8-A03：先在原始码点上识别符号/修饰符（U+00AF/U+02DC 整体 NFKC 会分解为
        # 「空格 + 组合符」而丢失分隔符语义），再逐字符 NFKC 折叠其余兼容字符。
        if raw_char in _DATE_RANGE_EXCLUDED:
            chars.append(raw_char)
            continue
        if _is_date_dash(raw_char):
            chars.append("-")
            continue
        if _is_invisible_char(raw_char):
            continue
        for folded in unicodedata.normalize("NFKC", raw_char):
            _append_char(folded)
    return re.sub(r"-{2,}", "-", "".join(chars)).lower()


def _normalize_for_token_match_with_index(text: str | None) -> tuple[str, list[int]]:
    """与 ``normalize_for_token_match`` 同口径，并保留每个归一化字符的原文索引。

    SR-08：U+2212 数学负号折叠为 ASCII ``-``，保证 ``−10`` 解析为 ``-10``。
    """
    if not text:
        return "", []
    chars: list[str] = []
    index_map: list[int] = []
    for index, char in enumerate(str(text)):
        if _is_invisible_char(char):
            continue
        # 中文全角逗号 U+FF0C（，）是子句分隔符而非英文千分位逗号，绝不得 NFKC 折叠为 ASCII `,`，
        # 否则 "分别是10，200和300" 会被数字正则粘连为 10200。
        if char in _NUMERIC_SIGN_CHARS:
            folded = "-"
        elif char == "\uff0c":
            folded = char
        else:
            folded = _fold_char(char)
        if _is_invisible_char(folded):
            continue
        lowered = folded.lower()
        for piece in lowered:
            chars.append(piece)
            index_map.append(index)
    return "".join(chars), index_map


def normalize_for_token_match(text: str | None) -> str:
    """R6-A01 / R7-A01 / R8-A08 / SR-08：数字/ASCII token 匹配专用归一化。

    仅剥离不可见 / 格式控制字符（``1\\u200b0`` → ``10``）；可见范围/标点分隔符
    （``~`` / ``—`` / ``～`` / ``…`` / ``〜`` 等）与空白控制字符（``\\n`` /
    ``\\t`` / ``\\r`` 等）保持为词边界，严禁跨数字粘连合并（``范围 10~20 元``
    仍提取 ``[10, 20]``、``10\\n20`` 仍提取 ``[10, 20]`` 而非 ``1020``）；
    U+2212 数学负号折叠为 ASCII ``-``。
    """
    return _normalize_for_token_match_with_index(text)[0]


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

    数字 / ASCII token 在**保留标点的原文**上做边界匹配
    （``(?<![0-9A-Za-z_.])token(?![0-9A-Za-z_.])``），
    这样 ``A2024001（2026-10）`` 仍能命中 ``A2024001``，而 ``10`` 不会命中 ``100`` / ``10.5`` / ``210``。
    D-02：带单位/百分号的混合词（如 ``10元`` / ``5%``）只要以数字开头或结尾，
    同样遵守数值边界，避免 ``10元`` 命中 ``110元``、``5%`` 命中 ``15%``。
    """
    if not candidate:
        return False
    if _NUMERIC_TOKEN.match(candidate):
        token_text = normalize_for_token_match(
            raw_text if raw_text is not None else normalized_text
        )
        if _token_boundary_match(token_text, candidate.lower()):
            return True
        # 千分位金额：1,234.50 需能命中 1234.50
        if "," in token_text:
            return _token_boundary_match(token_text.replace(",", ""), candidate.lower())
        return False
    if raw_text is not None and (
        (candidate.startswith("-") and candidate[1:2].isdigit())
        or (candidate[:1].isascii() and candidate[:1].isdigit())
    ):
        indexed_text, index_map = _normalize_with_index(raw_text)
        start = 0
        while True:
            index = indexed_text.find(candidate, start)
            if index < 0:
                return False
            if not _numeric_text_boundary_ok(indexed_text, index, candidate):
                start = index + 1
                continue
            raw_index = index_map[index] if index_map else 0
            if candidate.startswith("-") and candidate[1:2].isdigit():
                if not _is_unary_sign_at(raw_text, raw_index):
                    start = index + 1
                    continue
            elif _has_unary_sign_before(raw_text, raw_index):
                start = index + 1
                continue
            return True
    start = 0
    while True:
        index = normalized_text.find(candidate, start)
        if index < 0:
            return False
        if _numeric_text_boundary_ok(normalized_text, index, candidate):
            return True
        start = index + 1


def _numeric_text_boundary_ok(text: str, start: int, term: str) -> bool:
    """D-02：文本归一化基座上的数值边界守卫（首/尾 ASCII 数字时生效）。"""
    if not term:
        return False
    first = term[0]
    last = term[-1]
    if first.isascii() and first.isdigit() and start > 0:
        prev = text[start - 1]
        if prev.isascii() and (prev.isalnum() or prev in "._,"):
            return False
    if last.isascii() and last.isdigit():
        end = start + len(term)
        if end < len(text):
            nxt = text[end]
            if nxt.isascii() and (nxt.isalnum() or nxt in "._"):
                return False
    return True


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


#: SR-08：否定词只在同一分句 / 换行内生效，禁止跨句、跨分句、跨换行误判否定。
_CLAUSE_DELIMITERS = frozenset("，,。.；;：:！!？?\n\r(（)）")


def _raw_clause_prefix(raw: str, raw_index: int, window: int = 24) -> str:
    """取原文命中位置之前、同一分句/行内的前缀（遇标点或换行截断）。

    D-03：数字之间的小数点（``1.5``）与时间冒号（``10:30``）不是子句分隔符，
    否则 ``未发现1.5版本系统错误`` / ``未在10:30出现系统错误`` 会被截断而丢失否定词。
    """
    start = max(0, raw_index - window)
    segment = raw[start:raw_index]
    last_delim = -1
    for position, char in enumerate(segment):
        if char not in _CLAUSE_DELIMITERS:
            continue
        absolute = start + position
        if char in {".", ":"}:
            prev_char = raw[absolute - 1] if absolute > 0 else ""
            next_char = raw[absolute + 1] if absolute + 1 < len(raw) else ""
            if prev_char.isdigit() and next_char.isdigit():
                continue
        last_delim = position
    if last_delim >= 0:
        segment = segment[last_delim + 1 :]
    return segment


def _raw_prefix_is_negated(raw: str, raw_index: int) -> bool:
    prefix = normalize_text(_raw_clause_prefix(raw, raw_index))
    return _is_immediately_negated(prefix)


def _normalize_with_index(text: str) -> tuple[str, list[int]]:
    """与 ``normalize_text`` 同口径删除分隔符，并保留每个归一化字符的原文索引。

    R4-A03 / R5-A10：待匹配文本与目标词必须使用同一归一化基座，同时否定守卫
    基于去分隔符后的紧邻前缀匹配。
    """
    raw_str = str(text or "")
    chars: list[str] = []
    index_map: list[int] = []
    for index, char in enumerate(raw_str):
        # 与 normalize_text 同口径：一元负号先折为 ASCII '-'，其余字符先 NFKC 折叠
        # 再判可忽略，避免全角 ．/－/＿/％/＠/＃ 或 U+2212/em dash 负号丢失。
        if char in _NUMERIC_SIGN_CHARS and _is_unary_sign_at(raw_str, index):
            folded = "-"
        else:
            folded = _fold_char(char)
        if _is_ignorable_char(folded):
            continue
        lowered = folded.lower()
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
    raw_text: str,
) -> str | None:
    """数字 / ASCII 整词匹配（SR-08：统一归一化基座 + 整词边界 + 原文分句否定）。"""
    token = stripped.lower()
    token_plain = token.replace(",", "")
    token_text, index_map = _normalize_for_token_match_with_index(raw_text)
    if _unnegated_token_hit(raw_text, token_text, index_map, token):
        return term_text
    if token_plain != token and _unnegated_token_hit(
        raw_text, token_text, index_map, token_plain
    ):
        return term_text
    if "," in token_text:
        plain_chars: list[str] = []
        plain_map: list[int] = []
        for position, char in enumerate(token_text):
            if char == ",":
                continue
            plain_chars.append(char)
            plain_map.append(index_map[position])
        plain_text = "".join(plain_chars)
        if _unnegated_token_hit(raw_text, plain_text, plain_map, token_plain):
            return term_text
    return None


def _unnegated_token_hit(
    raw_text: str,
    token_text: str,
    index_map: list[int],
    token: str,
) -> bool:
    regex = re.compile(
        r"(?<![0-9A-Za-z_.])" + re.escape(token) + r"(?![0-9A-Za-z_.])"
    )
    for match in regex.finditer(token_text):
        raw_index = index_map[match.start()] if index_map else 0
        if token.startswith("-") and token[1:2].isdigit():
            # D-04：仅负数 token 才做一元负号判定；"-v" 等命令行参数按普通整词命中。
            if not _is_unary_sign_at(raw_text, raw_index):
                continue
        elif not token.startswith("-") and _has_unary_sign_before(
            raw_text, raw_index
        ):
            # P1-02 / R-01：正数 token 不得命中带一元负号的数字（如 -10 中的 10），
            # 但范围/日期/编号中的连字符（10-20、2025-03-10、SKU-10）不算负号。
            continue
        if not _raw_prefix_is_negated(raw_text, raw_index):
            return True
    return False


_ANSWER_NUMBER_RE = re.compile(r"(?<![0-9A-Za-z_.])\d+(?:,\d{3})*(?:\.\d+)?")


def _iter_numbers(text: str) -> list[tuple[Decimal, int]]:
    """提取全部数值（含正负号归一与区间语义），返回 (值, 否定判断前缀位置)。"""
    raw = _normalize_numeric_signs(str(text or ""))
    token_text, index_map = _normalize_for_token_match_with_index(raw)
    values: list[tuple[Decimal, int]] = []
    for match in _ANSWER_NUMBER_RE.finditer(token_text):
        parsed = to_decimal(match.group(0))
        if parsed is None:
            continue
        start = match.start()
        raw_digit_index = index_map[start] if index_map else 0
        sign_pos = start - 1
        while sign_pos >= 0 and token_text[sign_pos].isspace():
            sign_pos -= 1
        sign_present = sign_pos >= 0 and token_text[sign_pos] == "-"
        sign_raw_index = (
            index_map[sign_pos]
            if sign_present and index_map
            else max(0, raw_digit_index - 1)
        )
        if sign_present and _is_unary_sign_at(raw, sign_raw_index):
            parsed = -parsed
        prefix_index = sign_raw_index if sign_present else raw_digit_index
        values.append((parsed, prefix_index))
    return values


def iter_numbers(text: str) -> list[Decimal]:
    """提取全部数值（含主要负号变体；不排除否定语境）。"""
    return [value for value, _prefix in _iter_numbers(text)]


def iter_unnegated_numbers(text: str) -> list[Decimal]:
    """R6-A01 / R6-A02 / SR-08 / D-04：提取文本中未被紧邻否定的数值（原文分句边界守卫）。"""
    raw = _normalize_numeric_signs(str(text or ""))
    values: list[Decimal] = []
    for parsed, raw_index in _iter_numbers(raw):
        if not _raw_prefix_is_negated(raw, raw_index):
            values.append(parsed)
    return values


def _ends_with_negation(prefix: str) -> bool:
    return any(prefix.endswith(marker) for marker in _IMMEDIATE_NEGATION_PREFIXES)


def _is_immediately_negated(prefix: str) -> bool:
    """基于去分隔符后的紧邻前缀判断否定；双重否定按奇偶翻转（R5-A11）。

    D-03：桥接词/限定词可连续出现（如「没有检测到任何」），数字/时间片段
    （如「1.5版本」「在10:30出现」）也可被有界跳过，直至回到否定词。
    """
    remaining = str(prefix or "")
    count = 0
    for _ in range(32):  # 有界，防止异常长前缀放大扫描
        if not remaining:
            break
        marker = next(
            (item for item in _IMMEDIATE_NEGATION_PREFIXES if remaining.endswith(item)),
            None,
        )
        if marker is not None:
            count += 1
            remaining = remaining[: -len(marker)]
            continue
        bridge = next(
            (item for item in _NEGATION_BRIDGES if remaining.endswith(item)),
            None,
        )
        if bridge is not None:
            remaining = remaining[: -len(bridge)]
            continue
        numeric_filler = re.search(r"[0-9]+(?::[0-9]+)?(?:\.[0-9]+)?$", remaining)
        if numeric_filler is not None:
            remaining = remaining[: numeric_filler.start()]
            continue
        break
    return count % 2 == 1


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
    for term in terms or []:
        term_text = str(term or "")
        if not term_text:
            continue
        stripped = term_text.strip()
        normalized_term = normalize_for_token_match(stripped)
        is_numeric_term = bool(_NUMERIC_TOKEN.match(normalized_term)) or (
            "," in normalized_term
            and bool(_NUMERIC_TOKEN.match(normalized_term.replace(",", "")))
        )
        if is_numeric_term:
            hit = _format_token_match(term_text, normalized_term, raw)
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
            if not _numeric_text_boundary_ok(normalized_text, index, norm_term):
                start = index + 1
                continue
            # SR-08：否定前缀映射回原文并在分句/换行标点处截断，
            # 既支持词内空格 / 复合否定 / 双重否定，又禁止跨句误判否定。
            raw_index = index_map[index] if index_map else 0
            if norm_term.startswith("-") and norm_term[1:2].isdigit():
                # R-01：带单位/百分号的负向期望词同样要求真正一元负号位置，
                # 防止 "10-20元" / Markdown 列表 "- 100元" 被误判为负数。
                if not _is_unary_sign_at(raw, raw_index):
                    start = index + 1
                    continue
            elif (
                norm_term[:1].isdigit()
                and _has_unary_sign_before(raw, raw_index)
            ):
                start = index + 1
                continue
            if not _raw_prefix_is_negated(raw, raw_index):
                return term_text
            start = index + 1
        # 若目标词本身不含保留标点（如 "含税"），进一步剥离词间插入的破折号/连字符
        # （如 "含－税" / "含-税"）。P1-02：只剥离连字符/破折号变体，且对含 ASCII
        # 数字/字母的目标词禁用回退，避免 "1.0元" / "1-0元" 被拼接成 "10元" 误命中。
        if (
            not any(ch in _KEEP_PUNCTUATION for ch in norm_term)
            and not any(ch.isascii() and ch.isalnum() for ch in norm_term)
        ):
            stripped_chars: list[str] = []
            stripped_map: list[int] = []
            for ch, raw_idx in zip(normalized_text, index_map, strict=True):
                if ch in _DASH_STRIP_CHARS:
                    continue
                stripped_chars.append(ch)
                stripped_map.append(raw_idx)
            stripped_text = "".join(stripped_chars)
            start = 0
            while True:
                index = stripped_text.find(norm_term, start)
                if index < 0:
                    break
                raw_index = stripped_map[index] if stripped_map else 0
                if not _raw_prefix_is_negated(raw, raw_index):
                    return term_text
                start = index + 1
    return None


def find_phrase_violation(text: str, phrases: list[str], window: int = 6) -> str | None:
    """返回第一个未被否定的违规短语（R5-A12：复用统一归一化+紧邻否定基座）。"""
    del window
    hit = contains_any_unnegated(
        text or "", [str(phrase) for phrase in (phrases or []) if phrase]
    )
    return hit


def dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered
