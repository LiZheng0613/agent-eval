"""确定性事实匹配器测试：金额/集合/日期/布尔/禁用短语。"""

from __future__ import annotations

from billing_qa.schemas.case import FactAtom
from billing_qa.services.grading.claims import rule_claims
from billing_qa.services.grading.matchers import match_banned, match_fact


def _scalar(value: float, unit: str = "CNY", tolerance: float | None = None) -> FactAtom:
    # tolerance=None 表示「未设置」：按单位取默认容差（P2-02 后显式 0 表示精确匹配）
    return FactAtom(kind="scalar", value=value, unit=unit, tolerance=tolerance)


def test_scalar_matches_amount_with_currency_and_thousands() -> None:
    answer = "本期账单金额为 1,234.50 元。"
    outcome = match_fact(_scalar(1234.5), answer, rule_claims(answer))
    assert outcome.passed


def test_scalar_uses_tolerance() -> None:
    answer = "合计 100.02 元。"
    outcome = match_fact(_scalar(100.0), answer, rule_claims(answer), {"money": 0.01})
    assert not outcome.passed
    outcome = match_fact(_scalar(100.0), answer, rule_claims(answer), {"money": 0.05})
    assert outcome.passed


def test_explicit_zero_tolerance_means_exact_match() -> None:
    """P2-02：显式 tolerance=0 必须生效（精确匹配），不能再被当作未设置而回退 0.01。"""
    from billing_qa.services.grading.normalize import money_tolerance

    assert money_tolerance("CNY", 0, None) == 0
    assert money_tolerance("CNY", None, None) == 0.01
    assert money_tolerance("CNY", None, {"money": 0.05}) == 0.05
    assert money_tolerance("PERCENT", None, None) == 0.1
    answer = "合计 100.01 元。"
    exact = match_fact(_scalar(100.0, tolerance=0), answer, rule_claims(answer), {"money": 0.01})
    assert not exact.passed
    assert exact.expected["tolerance"] == 0.0
    default = match_fact(_scalar(100.0), answer, rule_claims(answer), {"money": 0.01})
    assert default.passed


def test_must_not_scalar_uses_numeric_equivalence_not_substring() -> None:
    """P1-09：MustNot scalar 按数值等价判定，禁止值 999.0 不得误命中 1,999.00。"""
    banned_999 = FactAtom(id="b1", kind="scalar", value=999.0, unit="CNY")
    assert match_banned(banned_999, "合计1,999.00元") is None
    assert match_banned(banned_999, "共999元") == "999.0"
    assert match_banned(banned_999, "共999.00元") == "999.0"
    banned_10 = FactAtom(id="b2", kind="scalar", value=10.0, unit=None, tolerance=0)
    assert match_banned(banned_10, "共10元") == "10.0"
    assert match_banned(banned_10, "共100元") is None
    assert match_banned(banned_10, "共10.5元") is None


def test_must_not_date_uses_canonical_dates() -> None:
    banned_date = FactAtom(id="b3", kind="date", value="2025-03-05")
    assert match_banned(banned_date, "账期 2025年3月5日 到期") == "2025-03-05"
    assert match_banned(banned_date, "账期 2025-03-06 到期") is None


def test_set_and_keyword_matching_respects_number_boundaries() -> None:
    """P1-09：集合 / 关键词中的数字 token 必须整词命中。"""
    fact = FactAtom(id="s1", kind="set", values=["10"])
    assert not match_fact(fact, "共100笔", []).passed
    assert match_fact(fact, "共10笔", []).passed
    assert not match_fact(fact, "共210笔", []).passed
    assert not match_fact(fact, "共10.5笔", []).passed
    # 数值等价：10 == 10.00
    assert match_fact(fact, "共10.00笔", []).passed
    keyword = FactAtom(id="k1", kind="boolean", value=True, keywords=["A2024001"])
    assert match_fact(keyword, "订单 A2024001（2026-10）的金额为 100 元", []).passed
    assert not match_fact(keyword, "订单 A20240010 的金额为 100 元", []).passed
    numeric_keyword = FactAtom(id="k2", kind="boolean", value=True, keywords=["10"])
    assert not match_fact(numeric_keyword, "共100笔", []).passed
    assert match_fact(numeric_keyword, "共10笔", []).passed
    assert not match_fact(numeric_keyword, "共10.5笔", []).passed


def test_clarity_anchor_handles_integer_float() -> None:
    """P3-02：整值浮点锚点 100.0 应能命中答案中的「100元」，不误扣 25 分。"""
    from billing_qa.schemas.case import AnswerEnvelope

    from billing_qa.services.grading.answer_grader import _clarity_score

    envelope = AnswerEnvelope(must=[FactAtom(id="amount", kind="scalar", value=100.0, unit="CNY")])
    score = _clarity_score("本期共100元，无异常。", envelope)
    assert score == 100.0


def test_set_requires_every_value() -> None:
    fact = FactAtom(kind="set", values=["套餐A", "套餐B"])
    partial = match_fact(fact, "当前订购了套餐A。", [])
    assert not partial.passed
    full = match_fact(fact, "当前订购了套餐A 与套餐B。", [])
    assert full.passed


def test_date_matches_normalized_value() -> None:
    fact = FactAtom(kind="date", value="2026-10-31")
    assert match_fact(fact, "账期截止 2026-10-31。", []).passed
    assert not match_fact(fact, "账期截止 2026-11-01。", []).passed


def test_keyword_fact_requires_hit() -> None:
    fact = FactAtom(kind="boolean", value=True, keywords=["已停机"])
    assert match_fact(fact, "该号码已停机。", []).passed
    assert not match_fact(fact, "该号码正常。", []).passed


def test_keyword_fact_without_keywords_is_degraded() -> None:
    fact = FactAtom(kind="text", value="服务态度")
    outcome = match_fact(fact, "服务态度很好", [])
    assert outcome.degraded
    assert not outcome.passed


def test_banned_text_ignores_negated_occurrence() -> None:
    fact = FactAtom(kind="text", value="系统错误")
    assert match_banned(fact, "本次查询未出现系统错误。") is None
    assert match_banned(fact, "本次查询出现系统错误。") == "系统错误"
