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
import secrets
import string
import urllib.parse
import uuid
from datetime import datetime, timedelta
from typing import Any


def to_text(value: Any) -> str:
    """把任意值按 JSON 口径转成文本（bool 小写、None 空串、结构体 JSON）。"""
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
}
