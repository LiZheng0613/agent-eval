"""P2-01：Jinja 沙箱资源耗尽防护（嵌套循环 / 大乘法 / 大幂运算 / 超长输出）。"""

from __future__ import annotations

import time

import pytest

from agent_eval.core.exceptions import ValidationError
from agent_eval.services.templating.engine import (
    MAX_RENDER_LOOP_STEPS,
    MAX_TEMPLATE_CHARS,
    render_prompt,
    render_text,
)


def _render_fails_fast(template: str, variables: dict | None = None) -> str:
    errors: list[str] = []
    started = time.perf_counter()
    render_text(template, variables or {}, errors)
    elapsed = time.perf_counter() - started
    assert errors, template
    assert elapsed < 1.0, f"模板未快速失败，耗时 {elapsed:.2f}s"
    return errors[0]


def test_nested_range_loops_are_bounded() -> None:
    message = _render_fails_fast(
        "{% for i in range(100) %}{% for j in range(200) %}{{ i }}{% endfor %}{% endfor %}"
    )
    assert "循环总步数" in message
    # 单层循环在预算内正常渲染
    rendered, _ = render_text("{% for i in range(50) %}{{ i }}{% endfor %}", {})
    assert rendered == "".join(str(i) for i in range(50))


def test_huge_constant_multiplication_is_rejected() -> None:
    assert "乘法" in _render_fails_fast('{{ "x" * 100000000 }}')


def test_huge_constant_power_is_rejected() -> None:
    assert "幂运算" in _render_fails_fast("{{ 10 ** 10000000 }}")


def test_runtime_multiplication_with_variable_is_rejected() -> None:
    assert "乘法" in _render_fails_fast('{{ "x" * n }}', {"n": 100_000_000})
    assert "幂运算" in _render_fails_fast("{{ 2 ** n }}", {"n": 100_000})


def test_output_size_is_capped() -> None:
    # 每轮 20000 字符 × 1000 轮 = 20MB，超过 2MB 输出上限
    message = _render_fails_fast('{% for i in range(1000) %}{{ "y" * 20000 }}{% endfor %}')
    assert "输出超过上限" in message


def test_template_source_length_is_capped() -> None:
    with pytest.raises(ValidationError):
        render_text("{{ x }}" * (MAX_TEMPLATE_CHARS // 5 + 1), {})
    with pytest.raises(ValidationError):
        render_prompt("a" * (MAX_TEMPLATE_CHARS + 1), {})


def test_budget_is_reset_between_renders() -> None:
    # 第一次消耗完预算后，第二次渲染必须重新获得完整预算
    _render_fails_fast("{% for i in range(1000) %}{% for j in range(1000) %}{% endfor %}{% endfor %}")
    rendered, _ = render_text("{% for i in range(100) %}x{% endfor %}", {})
    assert rendered == "x" * 100
    assert MAX_RENDER_LOOP_STEPS == 10_000


def test_regular_templates_are_unaffected() -> None:
    rendered, missing = render_text(
        "账单金额 {{ amount | round(2) }} 元，共 {{ count }} 笔，{% for i in range(3) %}{{ i }}{% endfor %}",
        {"amount": 1234.567, "count": 3},
    )
    assert rendered == "账单金额 1234.57 元，共 3 笔，012"
    assert missing == []
