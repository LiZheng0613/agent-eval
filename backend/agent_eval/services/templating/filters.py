"""模板表达式扩展：值转换工具、平台内置过滤器与全局函数。

新增过滤器建议直接在本模块登记到 ``BUILTIN_FILTERS``；运行期动态扩展可调用
``agent_eval.services.templating.register_filter`` / ``register_global``。
"""

from __future__ import annotations

import base64
import calendar
import hashlib
import hmac
import json
import re
import secrets
import string
import urllib.parse
import uuid
from datetime import datetime, timedelta
from typing import Any

import jinja2


class _OmitSentinel:
    """内部哨兵：标记 JSON 对象键或数组元素在渲染结果中应被剔除。"""

    def __repr__(self) -> str:
        return "omit()"


OMIT_SENTINEL = _OmitSentinel()

_MAX_REGEX_PATTERN_LEN = 500
_MAX_REGEX_INPUT_LEN = 512 * 1024


def to_text(value: Any) -> str:
    """把任意值按 JSON 口径转成文本（bool 小写、None 空串、结构体 JSON）。"""
    if value is OMIT_SENTINEL:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else to_text(value)


def _filter_md5(value: Any) -> str:
    """32 位小写 MD5（UTF-8 编码）。"""
    return hashlib.md5(_as_text(value).encode("utf-8")).hexdigest()


def _filter_sha1(value: Any) -> str:
    """40 位小写 SHA-1（UTF-8 编码）。"""
    return hashlib.sha1(_as_text(value).encode("utf-8")).hexdigest()


def _filter_sha256(value: Any) -> str:
    """64 位小写 SHA-256（UTF-8 编码）。"""
    return hashlib.sha256(_as_text(value).encode("utf-8")).hexdigest()


def _filter_hmac_sha256(value: Any, secret: Any) -> str:
    """64 位小写 HMAC-SHA256 签名，如 ``{{ payload | hmac_sha256(app_secret) }}``。"""
    return hmac.new(
        _as_text(secret).encode("utf-8"),
        _as_text(value).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _filter_hmac_sha256_b64(value: Any, secret: Any) -> str:
    """Base64 编码的 HMAC-SHA256 签名。"""
    digest = hmac.new(
        _as_text(secret).encode("utf-8"),
        _as_text(value).encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def _filter_base64(value: Any) -> str:
    """Base64 编码（UTF-8 原文 → ASCII 密文）。"""
    return base64.b64encode(_as_text(value).encode("utf-8")).decode("ascii")


def _filter_base64_decode(value: Any) -> str:
    """Base64 解码，非法输入按替换字符处理。"""
    return base64.b64decode(_as_text(value).encode("ascii")).decode("utf-8", "replace")


def _filter_url_encode(value: Any) -> str:
    """URL 百分号编码（连 ``/`` 也编码，适合直接拼进查询参数）。"""
    return urllib.parse.quote(_as_text(value), safe="")


def _filter_url_decode(value: Any) -> str:
    """URL 百分号解码。"""
    return urllib.parse.unquote(_as_text(value))


def _filter_json_encode(value: Any) -> str:
    """序列化为 JSON 文本（保留中文不转义）。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def _filter_json_decode(value: Any) -> Any:
    """把 JSON 字符串解析为 Python 对象。"""
    if isinstance(value, (dict, list)):
        return value
    return json.loads(_as_text(value))


def _filter_safe_json_decode(value: Any) -> Any:
    """容错 JSON 解析：非字符串或畸形 JSON 返回 None 而不抛异常。"""
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except (ValueError, TypeError):
        return None


def _filter_regex_search(value: Any, pattern: str, group: int | str = 0) -> str | None:
    """安全正则提取首个匹配分组；未命中或正则非法返回 None。"""
    if value is None or not isinstance(pattern, str) or len(pattern) > _MAX_REGEX_PATTERN_LEN:
        return None
    text = _as_text(value)
    if len(text) > _MAX_REGEX_INPUT_LEN:
        text = text[:_MAX_REGEX_INPUT_LEN]
    try:
        match = re.search(pattern, text)
    except re.error:
        return None
    if not match:
        return None
    try:
        return match.group(group)
    except (IndexError, KeyError, TypeError):
        return None


def _filter_regex_findall(value: Any, pattern: str) -> list[Any]:
    """安全正则提取全部匹配项；未命中或正则非法返回空列表。"""
    if value is None or not isinstance(pattern, str) or len(pattern) > _MAX_REGEX_PATTERN_LEN:
        return []
    text = _as_text(value)
    if len(text) > _MAX_REGEX_INPUT_LEN:
        text = text[:_MAX_REGEX_INPUT_LEN]
    try:
        return re.findall(pattern, text)
    except re.error:
        return []


def _filter_regex_replace(value: Any, pattern: str, repl: str = "") -> str:
    """安全正则替换；正则非法时原样返回文本。"""
    text = _as_text(value)
    if not isinstance(pattern, str) or len(pattern) > _MAX_REGEX_PATTERN_LEN:
        return text
    if len(text) > _MAX_REGEX_INPUT_LEN:
        text = text[:_MAX_REGEX_INPUT_LEN]
    try:
        return re.sub(pattern, _as_text(repl), text)
    except re.error:
        return text


def _global_now(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """当前本地时间，按 strftime 格式输出，如 ``{{ now('%Y%m%d') }}``。"""
    return datetime.now().strftime(str(fmt))


def _global_today(fmt: str = "%Y-%m-%d") -> str:
    """当天日期字符串，如 ``{{ today('%Y%m%d') }}``。"""
    return datetime.now().strftime(str(fmt))


def _global_date_offset(days: int = 0, fmt: str = "%Y-%m-%d") -> str:
    """按天偏移的日期字符串，如 ``{{ date_offset(-1) }}`` 表示昨天。"""
    return (datetime.now() + timedelta(days=int(days))).strftime(str(fmt))


def _global_month_offset(months: int = 0, fmt: str = "%Y-%m") -> str:
    """按月偏移的日期字符串，如 ``{{ month_offset(-1, '%Y%m') }}`` 表示上月账期。"""
    current = datetime.now()
    total_months = current.year * 12 + (current.month - 1) + int(months)
    year, month_zero = divmod(total_months, 12)
    month = month_zero + 1
    day = min(current.day, calendar.monthrange(year, month)[1])
    return current.replace(year=year, month=month, day=day).strftime(str(fmt))


def _global_timestamp() -> int:
    """当前 Unix 秒级时间戳（整数）。"""
    return int(datetime.now().timestamp())


def _global_timestamp_ms() -> int:
    """当前 Unix 毫秒级时间戳（整数）。"""
    return int(datetime.now().timestamp() * 1000)


def _global_uuid() -> str:
    """随机 UUID4 字符串，如 ``{{ uuid() }}``。"""
    return str(uuid.uuid4())


def _global_uuid_hex() -> str:
    """32 位无横杠随机 UUID4，如 ``{{ uuid_hex() }}``。"""
    return uuid.uuid4().hex


def _global_random_int(min_val: int = 0, max_val: int = 999999) -> int:
    """安全随机整数（闭区间 ``[min_val, max_val]``）。"""
    low = int(min_val)
    high = int(max_val)
    if low > high:
        low, high = high, low
    return low + secrets.randbelow(high - low + 1)


_ALPHANUM = string.ascii_letters + string.digits


def _global_random_str(length: int = 16) -> str:
    """安全随机字母数字串（长度限制 1..256）。"""
    size = max(1, min(int(length), 256))
    return "".join(secrets.choice(_ALPHANUM) for _ in range(size))


@jinja2.pass_context
def _global_var(context: jinja2.runtime.Context, name: str, default: Any = None) -> Any:
    """安全读取请求/环境/前置变量，缺失或为 None 时返回 default（不触发变量缺失）。"""
    key = str(name)
    value = context.vars[key] if key in context.vars else context.parent.get(key)
    return default if value is None else value


@jinja2.pass_context
def _global_has_var(context: jinja2.runtime.Context, name: str) -> bool:
    """判断变量是否存在且非空（0 与 False 视为存在，None 与空串视为不存在）。"""
    key = str(name)
    value = context.vars[key] if key in context.vars else context.parent.get(key)
    return value is not None and value != ""


def _global_omit() -> _OmitSentinel:
    """返回字段剔除哨兵：在 JSON 对象/数组中求值为 omit() 时省略该项。"""
    return OMIT_SENTINEL


def _global_when(
    condition: Any, true_value: Any, false_value: Any = OMIT_SENTINEL
) -> Any:
    """条件取值：条件为真返回 true_value，否则返回 false_value（默认省略字段）。"""
    return true_value if condition else false_value


def _global_pick(
    key: Any, mapping: Any, default: Any = OMIT_SENTINEL
) -> Any:
    """按变量查表映射：命中返回映射值，否则返回 default（默认省略字段）。"""
    if not isinstance(mapping, dict):
        return default
    if key in mapping:
        return mapping[key]
    key_str = "" if key is None else str(key)
    if key_str in mapping:
        return mapping[key_str]
    return default


#: 平台扩展过滤器（Jinja2 内置过滤器另行由引擎提供）
BUILTIN_FILTERS = {
    "md5": _filter_md5,
    "sha1": _filter_sha1,
    "sha256": _filter_sha256,
    "hmac_sha256": _filter_hmac_sha256,
    "hmac_sha256_b64": _filter_hmac_sha256_b64,
    "base64": _filter_base64,
    "base64_encode": _filter_base64,
    "base64_decode": _filter_base64_decode,
    "url_encode": _filter_url_encode,
    "url_decode": _filter_url_decode,
    "json_encode": _filter_json_encode,
    "json_decode": _filter_json_decode,
    "safe_json_decode": _filter_safe_json_decode,
    "regex_search": _filter_regex_search,
    "regex_findall": _filter_regex_findall,
    "regex_replace": _filter_regex_replace,
}

#: 平台扩展全局函数
BUILTIN_GLOBALS = {
    "now": _global_now,
    "today": _global_today,
    "date_offset": _global_date_offset,
    "month_offset": _global_month_offset,
    "timestamp": _global_timestamp,
    "timestamp_ms": _global_timestamp_ms,
    "uuid": _global_uuid,
    "uuid_hex": _global_uuid_hex,
    "random_int": _global_random_int,
    "random_str": _global_random_str,
    "var": _global_var,
    "has_var": _global_has_var,
    "omit": _global_omit,
    "when": _global_when,
    "pick": _global_pick,
}
