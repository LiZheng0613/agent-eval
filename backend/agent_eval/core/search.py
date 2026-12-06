"""关键词筛选辅助。

界面上的搜索框统一支持用分号分隔多个关键词：命中任意一个关键词即视为匹配。
兼容半角分号 ``;`` 与全角分号 ``；``，并忽略首尾空白与重复词。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, and_, case, cast, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import JSONB

_KEYWORD_SEPARATOR = re.compile(r"[;；]+")
MAX_KEYWORD_TERMS = 20


def split_keywords(keyword: str | None, *, limit: int = MAX_KEYWORD_TERMS) -> list[str]:
    """把搜索框输入拆成关键词列表；空输入返回空列表。"""
    if not keyword:
        return []
    terms: list[str] = []
    seen: set[str] = set()
    for chunk in _KEYWORD_SEPARATOR.split(keyword):
        term = chunk.strip()
        if not term:
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        terms.append(term)
        if len(terms) >= limit:
            break
    return terms


def _escape_like(term: str) -> str:
    """转义 LIKE 通配符，避免用户输入 % / _ / \\ 触发全表通配或误匹配。"""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def keyword_condition(
    columns: Sequence[Any], keyword: str | None
) -> ColumnElement[bool] | None:
    """构造「任一分号分隔关键词命中任一列」的过滤条件。

    多个关键词之间是 OR 关系，便于一次性搜索多个目标；单个关键词内部仍按
    ``LIKE %keyword%`` 做模糊匹配，并转义通配符字面量。
    """
    terms = split_keywords(keyword)
    if not terms:
        return None
    return or_(
        *(
            or_(*(column.ilike(f"%{_escape_like(term)}%", escape="\\") for column in columns))
            for term in terms
        )
    )


def json_array_keyword_condition(
    column: Any, keyword: str | None
) -> ColumnElement[bool] | None:
    """构造「JSON 数组列中任一元素模糊命中任一分号分隔关键词」的过滤条件。

    PostgreSQL 下先转换为 ``JSONB`` 以解码 ``\\uXXXX`` 形式存储的中文文本，
    再通过 ``jsonb_array_elements_text`` 展开数组元素并执行大小写不敏感的
    ``ILIKE`` 子串匹配（已转义 ``%`` / ``_`` / ``\\`` 通配符）。对 NULL 或非数组
    JSON 安全回退为空数组，避免查询时触发类型错误。
    """
    terms = split_keywords(keyword)
    if not terms:
        return None
    jsonb_col = cast(column, JSONB)
    safe_array = case(
        (func.jsonb_typeof(jsonb_col) == "array", jsonb_col),
        else_=cast(literal("[]"), JSONB),
    )
    elem = func.jsonb_array_elements_text(safe_array).table_valued("value")
    term_match = or_(
        *(elem.c.value.ilike(f"%{_escape_like(term)}%", escape="\\") for term in terms)
    )
    subquery = select(literal(1)).select_from(elem).where(term_match)
    if getattr(column, "table", None) is not None:
        subquery = subquery.correlate(column.table)
    return and_(column.is_not(None), exists(subquery))
