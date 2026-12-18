"""可复用的模板表达式引擎（Jinja2 沙箱）。

对外能力：

- ``render_text`` / ``render_structure`` / ``render_prompt``：渲染字符串 / JSON 结构 / Prompt
- ``find_variables``：提取模板引用的变量（不含全局函数）
- ``register_filter`` / ``register_global``：运行期注册自定义过滤器与全局函数
- ``available_filters`` / ``available_globals``：列出可用函数，供前端提示或文档生成

语法与函数清单见 ``docs/TEMPLATE_EXPRESSION_SYNTAX.md``。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextvars import ContextVar
from functools import lru_cache
from typing import Any

import jinja2
from jinja2 import meta
from jinja2.sandbox import SandboxedEnvironment

from agent_eval.core.exceptions import ValidationError
from agent_eval.services.templating.filters import (
    BUILTIN_FILTERS,
    BUILTIN_GLOBALS,
    OMIT_SENTINEL,
    to_text,
)

PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
FULL_PLACEHOLDER = re.compile(r"^\s*\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}\s*$")
SINGLE_EXPRESSION = re.compile(r"^\s*\{\{(.*?)\}\}\s*$", re.DOTALL)
# 表达式片段（非贪婪匹配到最近的一组 }}，用于缺失变量时整段保留原文）
_TEMPLATE_SEGMENT = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_REGISTRY_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_GUARDED_VAR_RE = re.compile(
    r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\|\s*(?:default|d)\b|\bis\s+(?:not\s+)?(?:defined|undefined)\b)"
)
_MISSING_PREFIX = "__BTMISSING"


_MAX_SAFE_RANGE = 1000
#: 模板源码长度上限（P2-01）
MAX_TEMPLATE_CHARS = 64 * 1024
#: 单次渲染的全局循环总步数上限（嵌套 range 的累计迭代次数）
MAX_RENDER_LOOP_STEPS = 10_000
#: 单次渲染输出最大字符数
MAX_RENDER_OUTPUT_CHARS = 2 * 1024 * 1024
#: 乘法 / 幂运算的安全上限（常量折叠与运行期均生效）
MAX_MULTIPLIER = 20_000
MAX_POW_EXPONENT = 256
#: R2-A26：模板 AST 深度 / 节点数 / 序列拼接预算
MAX_TEMPLATE_AST_DEPTH = 64
MAX_TEMPLATE_AST_NODES = 2000
MAX_RENDER_CONCAT_ITEMS = 100_000

_loop_budget: ContextVar[list[int] | None] = ContextVar("template_loop_budget", default=None)


class _TemplateBudgetError(ValueError):
    """模板超出资源预算（循环步数 / 乘法 / 幂 / 输出大小）。"""


def _check_binop_operands(operator: str, left: Any, right: Any) -> None:
    """乘法/幂/加号拼接预算：防止超大序列或字符串分配与递归溢出。"""
    if operator == "**":
        if (
            isinstance(right, (int, float))
            and not isinstance(right, bool)
            and abs(right) > MAX_POW_EXPONENT
        ):
            raise _TemplateBudgetError(f"模板幂运算指数超过安全上限 ({MAX_POW_EXPONENT})")
        return
    if operator == "+":
        if isinstance(left, (str, bytes)) and isinstance(right, (str, bytes)):
            if len(left) + len(right) > MAX_RENDER_OUTPUT_CHARS:
                raise _TemplateBudgetError(
                    f"模板字符串拼接结果超过安全上限 ({MAX_RENDER_OUTPUT_CHARS} 字符)"
                )
        elif (
            isinstance(left, (list, tuple))
            and isinstance(right, (list, tuple))
            and len(left) + len(right) > MAX_RENDER_CONCAT_ITEMS
        ):
            raise _TemplateBudgetError(
                f"模板序列拼接结果超过安全上限 ({MAX_RENDER_CONCAT_ITEMS} 项)"
            )
        return
    if operator != "*":
        return
    sequence, count = (
        (left, right) if isinstance(left, (str, bytes, list, tuple, dict)) else (right, left)
    )
    if not isinstance(sequence, (str, bytes, list, tuple, dict)):
        return  # 纯数值乘法（如 万元 → 元）不受限制
    if isinstance(count, bool) or not isinstance(count, int):
        return
    if abs(count) > MAX_MULTIPLIER or abs(count) * len(sequence) > MAX_RENDER_OUTPUT_CHARS:
        raise _TemplateBudgetError(f"模板乘法倍数超过安全上限 ({MAX_MULTIPLIER})")


def _validate_template_ast(ast: Any) -> None:
    """R2-A26：迭代校验模板 AST 深度与节点总数，避免深层递归/超大表达式。"""
    stack: list[tuple[Any, int]] = [(ast, 1)]
    node_count = 0
    while stack:
        node, depth = stack.pop()
        node_count += 1
        if depth > MAX_TEMPLATE_AST_DEPTH:
            raise _TemplateBudgetError(
                f"模板表达式嵌套深度超过安全上限 ({MAX_TEMPLATE_AST_DEPTH})"
            )
        if node_count > MAX_TEMPLATE_AST_NODES:
            raise _TemplateBudgetError(
                f"模板表达式节点数超过安全上限 ({MAX_TEMPLATE_AST_NODES})"
            )
        for child in node.iter_child_nodes():
            stack.append((child, depth + 1))


def _parse_checked(template: str, env: SandboxedEnvironment) -> Any:
    try:
        parsed = env.parse(template)
    except RecursionError as exc:
        raise _TemplateBudgetError("模板表达式递归过深，超过解析安全上限") from exc
    except MemoryError as exc:
        raise _TemplateBudgetError("模板解析内存超过安全上限") from exc
    _validate_template_ast(parsed)
    return parsed


def _compile_checked(env: SandboxedEnvironment, template: str) -> jinja2.Template:
    _parse_checked(template, env)
    try:
        return env.from_string(template)
    except RecursionError as exc:
        raise _TemplateBudgetError("模板表达式递归过深，超过编译安全上限") from exc
    except MemoryError as exc:
        raise _TemplateBudgetError("模板编译内存超过安全上限") from exc


def _counted_iter_call(iter_node: Any) -> jinja2.nodes.Call:
    """AUDIT-053：构造 ``environment.counted_iter(<iterable>)`` 表达式节点。

    Jinja 生成代码的作用域内始终存在 ``environment`` 形参（本项目自定义
    ``call_binop`` 已依赖该约定），可直接用 Name 引用，不会污染模板变量。
    """
    return jinja2.nodes.Call(
        jinja2.nodes.EnvironmentAttribute("counted_iter"),
        [iter_node],
        [],
        None,
        None,
    )


class _BudgetedCodeGen(jinja2.compiler.CodeGenerator):
    """乘法 / 幂运算一律经 environment.call_binop 执行（禁用编译期常量折叠）。"""

    def visit_For(self, node: jinja2.nodes.For, frame: Any) -> None:
        original = node.iter
        node.iter = _counted_iter_call(original)
        try:
            super().visit_For(node, frame)
        finally:
            node.iter = original

    def _guarded_binop(self, node: Any, frame: Any, op: str) -> None:
        self.write(f"environment.call_binop(context, {op!r}, ")
        self.visit(node.left, frame)
        self.write(", ")
        self.visit(node.right, frame)
        self.write(")")

    def visit_Mul(self, node: Any, frame: Any) -> None:
        self._guarded_binop(node, frame, "*")

    def visit_Pow(self, node: Any, frame: Any) -> None:
        self._guarded_binop(node, frame, "**")

    def visit_Add(self, node: Any, frame: Any) -> None:
        self._guarded_binop(node, frame, "+")

    @staticmethod
    def _contains_guarded_binop(node: Any) -> bool:
        if isinstance(node, jinja2.nodes.BinExpr) and node.operator in {"*", "**", "+"}:
            return True
        return any(
            _BudgetedCodeGen._contains_guarded_binop(child)
            for child in getattr(node, "iter_child_nodes", lambda: [])()
        )

    def _output_child_to_const(self, node: Any, frame: Any, finalize: Any) -> Any:
        # 含乘法 / 幂运算的表达式不做编译期折叠，交给运行期 call_binop 校验
        if self._contains_guarded_binop(node):
            raise jinja2.nodes.Impossible()
        return super()._output_child_to_const(node, frame, finalize)


_original_binexpr_as_const = jinja2.nodes.BinExpr.as_const


def _guarded_binexpr_as_const(self: jinja2.nodes.BinExpr, eval_ctx: jinja2.nodes.EvalContext) -> Any:
    """全局禁止 Jinja 在编译期折叠 ``*`` / ``**`` / ``+``（{% if %} 等语句也会触发 as_const）。"""
    if self.operator in {"*", "**", "+"}:
        raise jinja2.nodes.Impossible()
    return _original_binexpr_as_const(self, eval_ctx)


jinja2.nodes.BinExpr.as_const = _guarded_binexpr_as_const  # type: ignore[method-assign]


class _BudgetedIterable:
    """通用 ``{% for %}`` 迭代器：逐项消耗预算，并保留 ``len()`` 供 Jinja 使用。

    返回可迭代对象而不是生成器，确保 ``iter(iterable)`` 的 ``TypeError`` 在
    ``counted_iter`` 调用点同步抛出（与 Jinja 原生行为一致）；同时实现
    ``__len__``，让 ``loop.length`` / ``loop.revindex`` 对列表 / 元组 / 字典
    等 Sized 对象保持正确。
    """

    __slots__ = ("_iterable", "_iterator")

    def __init__(self, iterable: Any, iterator: Any) -> None:
        self._iterable = iterable
        self._iterator = iterator

    def __iter__(self) -> _BudgetedIterable:
        return self

    def __next__(self) -> Any:
        item = next(self._iterator)
        budget = _loop_budget.get()
        if budget is not None:
            budget[0] -= 1
            if budget[0] < 0:
                raise _TemplateBudgetError(
                    f"模板循环总步数超过安全上限 ({MAX_RENDER_LOOP_STEPS})"
                )
        return item

    def __len__(self) -> int:
        return len(self._iterable)


class _BudgetedSandbox(SandboxedEnvironment):
    """带资源预算的沙箱：拦截超长乘法 / 大幂运算 / 输出与循环膨胀。"""

    code_generator_class = _BudgetedCodeGen

    def call_binop(self, context: Any, operator: str, left: Any, right: Any) -> Any:
        _check_binop_operands(operator, left, right)
        return super().call_binop(context, operator, left, right)

    def counted_iter(self, iterable: Any) -> _BudgetedIterable:
        """通用 ``{% for %}`` 迭代预算：不再只依赖 ``range()`` 限制。"""
        # 非可迭代对象必须在这里同步抛 TypeError；生成器函数会把异常延迟到
        # 迭代阶段，``return iterable`` 只会变成一次静默的 StopIteration。
        return _BudgetedIterable(iterable, iter(iterable))

    def concat(self, seq: Any) -> str:
        """AUDIT-053：边迭代边累计输出长度，超限立即中断，不等全量拼接完成。"""
        parts: list[str] = []
        total = 0
        for item in seq:
            text = str(item)
            total += len(text)
            if total > MAX_RENDER_OUTPUT_CHARS:
                raise _TemplateBudgetError(
                    f"模板渲染输出超过上限 {MAX_RENDER_OUTPUT_CHARS} 字符"
                )
            parts.append(text)
        return "".join(parts)


def _safe_range(*args: Any) -> Any:
    """限制模板内 range 上界，防止单次 range 预分配超大序列。

    嵌套 / 通用循环的累计步数由 ``_BudgetedSandbox.counted_iter`` 统一计数。
    """
    r = range(*args)
    if len(r) > _MAX_SAFE_RANGE:
        raise ValueError(f"模板 range 迭代次数超过安全上限 ({_MAX_SAFE_RANGE})")
    return r


def _build_env(*, undefined: type[jinja2.Undefined] = jinja2.StrictUndefined) -> SandboxedEnvironment:
    """构建沙箱渲染环境：禁止属性逃逸，按 JSON 口径输出值，不做 HTML 转义。"""
    env = _BudgetedSandbox(
        autoescape=False,
        undefined=undefined,
        finalize=to_text,
        keep_trailing_newline=False,
    )
    env.filters.update(BUILTIN_FILTERS)
    env.globals.update(BUILTIN_GLOBALS)
    env.globals["range"] = _safe_range
    return env


_ENV = _build_env()
# 响应提取专用沙箱：访问缺失嵌套键安全退化为空值，不因局部字段缺省返回源码或报错
_EXTRACT_ENV = _build_env(undefined=jinja2.ChainableUndefined)


# ---------------------------------------------------------------------- #
# 运行期扩展
# ---------------------------------------------------------------------- #
def register_filter(name: str, func: Callable[..., Any]) -> None:
    """注册自定义过滤器，模板中通过 ``{{ var | name(...) }}`` 调用。"""
    if not _REGISTRY_NAME.match(name):
        raise ValueError(f"过滤器名不合法: {name!r}，需匹配 [A-Za-z_][A-Za-z0-9_]*")
    if not callable(func):
        raise TypeError(f"过滤器 {name!r} 必须是可调用对象")
    _ENV.filters[name] = func
    _EXTRACT_ENV.filters[name] = func


def register_global(name: str, func: Callable[..., Any]) -> None:
    """注册全局函数，模板中通过 ``{{ name(...) }}`` 调用。"""
    if not _REGISTRY_NAME.match(name):
        raise ValueError(f"全局函数名不合法: {name!r}，需匹配 [A-Za-z_][A-Za-z0-9_]*")
    if not callable(func):
        raise TypeError(f"全局函数 {name!r} 必须是可调用对象")
    _ENV.globals[name] = func
    _EXTRACT_ENV.globals[name] = func
    # 全局函数名参与“缺失变量”判定，注册后需要让模板解析缓存失效
    _template_names.cache_clear()


def available_filters() -> list[str]:
    """列出当前可用的全部过滤器（Jinja2 内置 + 平台扩展）。"""
    return sorted(_ENV.filters)


def available_globals() -> list[str]:
    """列出当前可用的全部全局函数。"""
    return sorted(_ENV.globals)


# ---------------------------------------------------------------------- #
# 模板解析与编译（按模板字符串缓存）
# ---------------------------------------------------------------------- #
@lru_cache(maxsize=1024)
def _template_names(template: str) -> frozenset[str]:
    """解析模板引用的变量名，排除 Jinja 全局函数（now / uuid / range 等）。"""
    parsed = _parse_checked(template, _ENV)
    return frozenset(meta.find_undeclared_variables(parsed) - set(_ENV.globals))


@lru_cache(maxsize=1024)
def _compile(template: str) -> jinja2.Template:
    return _compile_checked(_ENV, template)


def _known_callables() -> frozenset[str]:
    return frozenset(_ENV.filters) | frozenset(_ENV.globals)


def _ordered_names(template: str, names: frozenset[str] | set[str]) -> list[str]:
    """按模板中的出现顺序返回变量名，解析器无法定位的追加在末尾。"""
    ordered: list[str] = []
    for name in _IDENTIFIER.findall(template):
        if name in names and name not in ordered:
            ordered.append(name)
    for name in sorted(names):
        if name not in ordered:
            ordered.append(name)
    return ordered


def _syntax_message(exc: jinja2.TemplateSyntaxError) -> str:
    detail = exc.message or str(exc)
    line = f"（第 {exc.lineno} 行）" if exc.lineno else ""
    return f"模板表达式语法错误{line}: {detail}"


# ---------------------------------------------------------------------- #
# 渲染
# ---------------------------------------------------------------------- #
def find_variables(template: str) -> list[str]:
    """提取模板中引用的全部变量（不含 Jinja 全局函数）。"""
    try:
        names = _template_names(template)
    except (
        jinja2.TemplateSyntaxError,
        _TemplateBudgetError,
        RecursionError,
        MemoryError,
    ):
        # 语法错误 / AST 预算超限时退回粗粒度识别（表达式片段内的标识符，排除过滤器/全局函数），
        # 保证预览与变量来源标注在模板写错时仍然可用
        names = {
            name
            for segment in _TEMPLATE_SEGMENT.findall(template)
            for name in _IDENTIFIER.findall(segment)
        } - _known_callables()
    return _ordered_names(template, names)


def _protect_missing(template: str, absent: set[str]) -> tuple[str, dict[str, str]]:
    """把引用缺失变量的表达式片段替换成哨兵，渲染后还原为原文。

    这样已知变量正常渲染，缺失变量的表达式保留 ``{{ ... }}`` 原文，
    与历史占位符行为一致（不会被 Jinja 渲染成空串）。
    """
    if not absent:
        return template, {}
    prefix = _MISSING_PREFIX
    while prefix in template:
        prefix += "_"
    originals: dict[str, str] = {}

    def _replace(match: re.Match[str]) -> str:
        segment = match.group(0)
        try:
            refs = _template_names(segment)
        except (
            jinja2.TemplateSyntaxError,
            _TemplateBudgetError,
            RecursionError,
            MemoryError,
        ):
            return segment
        if not refs & absent:
            return segment
        token = f"{prefix}{len(originals)}__"
        originals[token] = segment
        return token

    return _TEMPLATE_SEGMENT.sub(_replace, template), originals


def render_text(
    template: str,
    variables: dict[str, Any],
    errors: list[str] | None = None,
) -> tuple[str, list[str]]:
    """渲染字符串，缺失变量保留占位符原文并返回缺失列表。

    ``errors`` 为可选的错误收集通道：表达式语法错误、沙箱拦截等会写入该列表，
    文本本身保持原文返回（调用方据此决定是否中断请求）。
    """
    missing: list[str] = []
    if "{{" not in template and "{%" not in template:
        if len(template) > MAX_TEMPLATE_CHARS:
            raise ValidationError(f"模板长度超过上限 {MAX_TEMPLATE_CHARS} 字符")
        return template, missing
    if len(template) > MAX_TEMPLATE_CHARS:
        raise ValidationError(f"模板长度超过上限 {MAX_TEMPLATE_CHARS} 字符")
    try:
        declared = _template_names(template)
    except jinja2.TemplateSyntaxError as exc:
        if errors is not None:
            errors.append(_syntax_message(exc))
        return template, missing
    except (_TemplateBudgetError, RecursionError, MemoryError) as exc:
        if errors is not None:
            errors.append(f"模板表达式渲染失败: {exc}")
        return template, missing

    guarded = set(_GUARDED_VAR_RE.findall(template))
    absent = {
        name
        for name in declared
        if variables.get(name) is None and name not in guarded
    }
    if absent:
        missing = _ordered_names(template, frozenset(absent))
        if "{%" in template:
            # 含语句块时整段保留，避免 if / for 分支在缺变量时被半渲染
            return template, missing

    protected, originals = _protect_missing(template, absent)
    render_variables = {
        name: value for name, value in variables.items() if value is not None
    }
    budget_token = _loop_budget.set([MAX_RENDER_LOOP_STEPS])
    try:
        rendered = _compile(protected).render(render_variables)
        if len(rendered) > MAX_RENDER_OUTPUT_CHARS:
            raise _TemplateBudgetError(
                f"模板渲染输出超过上限 {MAX_RENDER_OUTPUT_CHARS} 字符"
            )
    except jinja2.TemplateSyntaxError as exc:
        if errors is not None:
            errors.append(_syntax_message(exc))
        return template, missing
    except (
        jinja2.TemplateError,
        ArithmeticError,
        TypeError,
        ValueError,
        LookupError,
        UnicodeError,
        RecursionError,
        MemoryError,
    ) as exc:
        if errors is not None:
            errors.append(f"模板表达式渲染失败: {exc}")
        return template, missing
    finally:
        _loop_budget.reset(budget_token)

    for token, original in originals.items():
        rendered = rendered.replace(token, original)
    return rendered, missing


_UNDEFINED_NAME_RE = re.compile(r"'([A-Za-z_][A-Za-z0-9_]*)' is undefined")


def _extract_undefined_name(exc: jinja2.UndefinedError) -> str | None:
    match = _UNDEFINED_NAME_RE.search(str(exc))
    return match.group(1) if match else None


def _evaluate_single_expression(
    template: str,
    variables: dict[str, Any],
    missing: list[str],
    errors: list[str] | None = None,
) -> tuple[bool, Any]:
    """尝试把纯单表达式 ``{{ expr }}`` 渲染为原生 Python/JSON 类型（保留 int/bool/dict/OMIT）。

    返回 ``(是否接管, 值)``；含多段占位或语句块时返回 ``(False, template)`` 走 ``render_text``。
    """
    if "{%" in template:
        return False, template
    segments = _TEMPLATE_SEGMENT.findall(template)
    if len(segments) != 1:
        return False, template
    match = SINGLE_EXPRESSION.match(template)
    if not match:
        return False, template
    if len(template) > MAX_TEMPLATE_CHARS:
        raise ValidationError(f"模板长度超过上限 {MAX_TEMPLATE_CHARS} 字符")
    try:
        declared = _template_names(template)
    except jinja2.TemplateSyntaxError as exc:
        if errors is not None:
            errors.append(_syntax_message(exc))
        return True, template
    except (_TemplateBudgetError, RecursionError, MemoryError) as exc:
        if errors is not None:
            errors.append(f"模板表达式渲染失败: {exc}")
        return True, template

    expr = match.group(1).strip()
    if not expr:
        return True, template

    # 含条件短路（if/else 或 has_var）时交给运行期 StrictUndefined 求值，避免未走分支误报缺失
    conditional = " if " in f" {expr} " or "has_var(" in expr
    if not conditional:
        guarded = set(_GUARDED_VAR_RE.findall(template))
        absent = {
            name
            for name in declared
            if variables.get(name) is None and name not in guarded
        }
        if absent:
            for name in _ordered_names(template, frozenset(absent)):
                if name not in missing:
                    missing.append(name)
            return True, template

    budget_token = _loop_budget.set([MAX_RENDER_LOOP_STEPS])
    try:
        render_vars = {
            name: value for name, value in variables.items() if value is not None
        }
        value = _compile_expression(expr)(**render_vars)
        if isinstance(value, str) and len(value) > MAX_RENDER_OUTPUT_CHARS:
            raise _TemplateBudgetError(
                f"模板渲染输出超过上限 {MAX_RENDER_OUTPUT_CHARS} 字符"
            )
        return True, value
    except jinja2.UndefinedError as exc:
        name = _extract_undefined_name(exc)
        if name and name not in missing:
            missing.append(name)
        elif errors is not None:
            errors.append(f"模板变量缺失: {exc}")
        return True, template
    except jinja2.TemplateSyntaxError as exc:
        if errors is not None:
            errors.append(_syntax_message(exc))
        return True, template
    except (
        jinja2.TemplateError,
        ArithmeticError,
        TypeError,
        ValueError,
        LookupError,
        UnicodeError,
        RecursionError,
        MemoryError,
    ) as exc:
        if errors is not None:
            errors.append(f"模板表达式渲染失败: {exc}")
        return True, template
    finally:
        _loop_budget.reset(budget_token)


def render_structure(
    value: Any,
    variables: dict[str, Any],
    missing: list[str] | None = None,
    errors: list[str] | None = None,
) -> Any:
    """递归渲染 dict/list/str；纯表达式保留原类型，值为 ``omit()`` 时自动剔除键/元素。"""
    if missing is None:
        missing = []
    if isinstance(value, str):
        exact = FULL_PLACEHOLDER.match(value)
        if exact:
            name = exact.group(1)
            if variables.get(name) is not None:
                return variables[name]
            if name not in missing:
                missing.append(name)
            return value
        if "{{" in value:
            handled, evaluated = _evaluate_single_expression(
                value, variables, missing, errors
            )
            if handled:
                return evaluated
        rendered, local_missing = render_text(value, variables, errors)
        for name in local_missing:
            if name not in missing:
                missing.append(name)
        return rendered
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            rendered_item = render_structure(item, variables, missing, errors)
            if rendered_item is OMIT_SENTINEL:
                continue
            result[key] = rendered_item
        return result
    if isinstance(value, list):
        items: list[Any] = []
        for item in value:
            rendered_item = render_structure(item, variables, missing, errors)
            if rendered_item is OMIT_SENTINEL:
                continue
            items.append(rendered_item)
        return items
    return value


def validate_jinja_template(template: str, *, where: str = "模板") -> str:
    """保存期校验 Jinja2 模板语法、长度与资源预算；非法直接抛 ValueError（API 层转为 422）。"""
    if not isinstance(template, str) or not template.strip():
        raise ValueError(f"{where} 不能为空")
    if len(template) > MAX_TEMPLATE_CHARS:
        raise ValueError(f"{where} 长度超过上限 {MAX_TEMPLATE_CHARS} 字符")
    try:
        _parse_checked(template, _ENV)
        _compile_checked(_ENV, template)
    except jinja2.TemplateSyntaxError as exc:
        raise ValueError(f"{where} {_syntax_message(exc)}") from exc
    except _TemplateBudgetError as exc:
        raise ValueError(f"{where} {exc}") from exc
    except RecursionError as exc:
        raise ValueError(f"{where} 模板表达式递归过深，超过安全上限") from exc
    except MemoryError as exc:
        raise ValueError(f"{where} 模板表达式内存超过安全上限") from exc
    return template


def render_json_template(
    template: str,
    variables: dict[str, Any],
    missing: list[str] | None = None,
    errors: list[str] | None = None,
) -> Any:
    """把整段 Jinja2 模板字符串渲染后解析为 JSON 对象/数组。

    含 ``{%`` 语句块时在运行期由 ``StrictUndefined`` 按实际执行分支判定缺失变量，
    避免未进入的条件分支（如 ``{% if has_var('db_id') %}{{ db_id }}{% endif %}``）误报变量缺失。
    """
    if missing is None:
        missing = []
    if "{%" in template or " if " in template:
        if len(template) > MAX_TEMPLATE_CHARS:
            raise ValidationError(f"模板长度超过上限 {MAX_TEMPLATE_CHARS} 字符")
        budget_token = _loop_budget.set([MAX_RENDER_LOOP_STEPS])
        try:
            render_vars = {
                name: value for name, value in variables.items() if value is not None
            }
            rendered = _compile(template).render(render_vars)
            if len(rendered) > MAX_RENDER_OUTPUT_CHARS:
                raise _TemplateBudgetError(
                    f"模板渲染输出超过上限 {MAX_RENDER_OUTPUT_CHARS} 字符"
                )
        except jinja2.UndefinedError as exc:
            name = _extract_undefined_name(exc)
            if name and name not in missing:
                missing.append(name)
            elif errors is not None:
                errors.append(f"请求体模板变量缺失: {exc}")
            return {}
        except jinja2.TemplateSyntaxError as exc:
            if errors is not None:
                errors.append(_syntax_message(exc))
            return {}
        except (
            jinja2.TemplateError,
            ArithmeticError,
            TypeError,
            ValueError,
            LookupError,
            UnicodeError,
            RecursionError,
            MemoryError,
        ) as exc:
            if errors is not None:
                errors.append(f"模板表达式渲染失败: {exc}")
            return {}
        finally:
            _loop_budget.reset(budget_token)
    else:
        local_errors: list[str] = []
        rendered, local_missing = render_text(template, variables, local_errors)
        for name in local_missing:
            if name not in missing:
                missing.append(name)
        if errors is not None:
            errors.extend(local_errors)
        if local_missing or local_errors:
            return {}
    stripped = rendered.strip()
    if not stripped:
        return {}
    try:
        return json.loads(stripped)
    except ValueError as exc:
        if errors is not None:
            errors.append(f"请求体模板渲染结果不是合法 JSON: {exc}")
        return {}


def render_body_template(
    body_template: Any,
    variables: dict[str, Any],
    missing: list[str] | None = None,
    errors: list[str] | None = None,
) -> Any:
    """统一渲染请求体模板：支持 JSON 结构（dict/list）与整段 Jinja2 模板字符串。"""
    if isinstance(body_template, str):
        return render_json_template(body_template, variables, missing, errors)
    return render_structure(body_template, variables, missing, errors)


@lru_cache(maxsize=512)
def _compile_extraction(template: str) -> jinja2.Template:
    return _compile_checked(_EXTRACT_ENV, template)


def render_extraction_template(
    template: str,
    context_vars: dict[str, Any],
    *,
    output: str = "text",
    errors: list[str] | None = None,
) -> Any:
    """在带资源预算与 ChainableUndefined 的沙箱中求值响应提取模板。

    非空输出时：``output='text'`` 返回去首尾空白字符串；``output='json'`` 解析为 JSON 对象/数组。
    语法、预算异常或空结果统一安全降级为 ``None``。
    """
    if not isinstance(template, str) or not template.strip():
        return None
    if len(template) > MAX_TEMPLATE_CHARS:
        if errors is not None:
            errors.append(f"提取模板长度超过上限 {MAX_TEMPLATE_CHARS} 字符")
        return None
    budget_token = _loop_budget.set([MAX_RENDER_LOOP_STEPS])
    try:
        rendered = _compile_extraction(template).render(context_vars)
        if len(rendered) > MAX_RENDER_OUTPUT_CHARS:
            raise _TemplateBudgetError(
                f"模板渲染输出超过上限 {MAX_RENDER_OUTPUT_CHARS} 字符"
            )
    except (
        jinja2.TemplateError,
        ArithmeticError,
        TypeError,
        ValueError,
        LookupError,
        UnicodeError,
        RecursionError,
        MemoryError,
    ) as exc:
        if errors is not None:
            errors.append(f"提取模板求值失败: {exc}")
        return None
    finally:
        _loop_budget.reset(budget_token)
    stripped = rendered.strip()
    if not stripped:
        return None
    if output == "json":
        try:
            return json.loads(stripped)
        except ValueError as exc:
            if errors is not None:
                errors.append(f"提取模板 JSON 解析失败: {exc}")
            return None
    return stripped


def render_prompt(template: str, variables: dict[str, Any], *, strict: bool = True) -> str:
    """渲染 Prompt，strict 模式下缺失变量或表达式错误直接报错。"""
    errors: list[str] = []
    rendered, missing = render_text(template, variables, errors)
    if strict:
        if errors:
            raise ValidationError("模板表达式错误: " + "; ".join(errors))
        if missing:
            raise ValidationError(f"模板变量缺失: {', '.join(missing)}")
    return rendered


@lru_cache(maxsize=512)
def _compile_expression(expression: str) -> Any:
    wrapped = "{{ " + expression + " }}"
    try:
        parsed = _ENV.parse(wrapped)
        _validate_template_ast(parsed)
    except jinja2.TemplateSyntaxError:
        # 语法错误交由 compile_expression 给出原始错误信息
        pass
    except (RecursionError, MemoryError) as exc:
        raise _TemplateBudgetError("模板表达式解析递归或内存超过编译安全上限") from exc
    try:
        return _ENV.compile_expression(expression)
    except RecursionError as exc:
        raise _TemplateBudgetError("模板表达式递归过深，超过编译安全上限") from exc
    except MemoryError as exc:
        raise _TemplateBudgetError("模板表达式编译内存超过安全上限") from exc


def evaluate_expression(
    expression: str,
    variables: dict[str, Any],
    errors: list[str] | None = None,
) -> Any:
    """在 Jinja2 沙箱中求值单个布尔/任意表达式（``pre_hooks[].skip_if``）。

    未定义变量按 ``None`` 处理（``skip_if`` 缺省视为不跳过），语法或预算错误
    写入 ``errors`` 并返回 ``None``，由调用方决定是否中断。
    """
    raw = (expression or "").strip()
    if not raw:
        return None
    if len(raw) > MAX_TEMPLATE_CHARS:
        if errors is not None:
            errors.append(f"模板表达式长度超过上限 {MAX_TEMPLATE_CHARS} 字符")
        return None
    budget_token = _loop_budget.set([MAX_RENDER_LOOP_STEPS])
    try:
        render_vars = {
            name: value for name, value in variables.items() if value is not None
        }
        return _compile_expression(raw)(**render_vars)
    except jinja2.UndefinedError:
        return None
    except jinja2.TemplateSyntaxError as exc:
        if errors is not None:
            errors.append(_syntax_message(exc))
        return None
    except (
        jinja2.TemplateError,
        ArithmeticError,
        TypeError,
        ValueError,
        LookupError,
        UnicodeError,
        RecursionError,
        MemoryError,
    ) as exc:
        if errors is not None:
            errors.append(f"模板表达式求值失败: {exc}")
        return None
    finally:
        _loop_budget.reset(budget_token)

