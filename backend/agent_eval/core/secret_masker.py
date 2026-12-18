"""统一脱敏器：响应 / 审计 / Trace 中敏感键名的统一识别与掩码（P1-05 / P2-12）。

- 键名大小写不敏感，忽略 ``-`` / ``_`` 差异，按子串匹配敏感标记；
- 纯模板变量引用（``{{ var }}``）不含明文，不脱敏；
- 支持 ``***`` 占位符「保留原值」语义：更新接口收到占位符时不覆盖库中原值。
"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote_plus, unquote_plus, urlsplit, urlunsplit

MASK = "***"

#: 敏感键名标记（小写、去掉 - 与 _ 之后做子串匹配）
SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "authorization",
    "proxyauthorization",
    "cookie",
    "xapikey",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "credential",
    "privatekey",
    "accesskey",
    "secretkey",
    "clientsecret",
    "signature",
    "sessionkey",
    # R4-A13：短时下载票据 / WS 票据查询参数（?ticket=...）同样属于凭据。
    "ticket",
)

#: 需要按「完整单词」识别的敏感键名（避免 ``auth`` 误杀 ``author``、``authorization_type``
#: 之外的正常字段；``authCode`` / ``auth_code`` 会先拆成 ``auth`` + ``code`` 再命中）。
#:
#: P3 边界说明（SEC-03）：``sessionId`` 与 ``access`` 刻意保留在敏感集合内。
#: 前者在账务代理/网关场景等价于会话凭据，后者是 OAuth/网关 ``access`` 令牌的
#: 常见键名；``test_secret_masker.py`` 已将两者作为回归契约。反向边界由
#: ``NON_SENSITIVE_KEY_EXACT`` 精确放行 ``accessibility`` / ``access_type`` /
#: ``access_mode`` / ``session_sync`` 等业务字段，避免可读性损失扩大。
SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "auth",
        "jwt",
        "sid",
        "bearer",
        "access",
        "sessionid",
        "pin",
    }
)

#: R3-A12：路径查询 / 矩阵参数常见简写凭据键（精确匹配，避免误杀 monkey / signal 等）。
SENSITIVE_KEY_EXACT: frozenset[str] = frozenset(
    {
        "key",
        "sig",
        "signature",
        "accesstoken",
        "access_token",
        "pin",
    }
)

#: 与敏感词同名片段、但业务上明确不是凭据的键（P1-05 要求绝不误杀）。
NON_SENSITIVE_KEY_EXACT: frozenset[str] = frozenset(
    {
        "authtype",
        "authmode",
        "authmethod",
        "authscheme",
        "authflow",
        "authstatus",
        "authenabled",
        "author",
        "authors",
        "accessibility",
        "accesstype",
        "accessmode",
        "sessiontype",
        "sessionmode",
        "sessionstatus",
        "sessionsync",
        "statement",
        "traceid",
        "spanid",
        "nodeid",
        "queryid",
        "userquery",
        "columns",
        "rows",
        "cachestatus",
    }
)

_VARIABLE_REFERENCE = re.compile(r"^\s*\{\{\s*[^{}]+\s*\}\}\s*$")
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
_KEY_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _normalize_key(key: Any) -> str:
    return re.sub(r"[-_\s]", "", str(key or "")).lower()


def _key_tokens(key: Any) -> list[str]:
    """把 ``x-auth`` / ``authCode`` / ``sessionId`` 拆成小写单词。"""
    text = _CAMEL_BOUNDARY.sub(r"\1 \2", str(key or ""))
    text = _ACRONYM_BOUNDARY.sub(r"\1 \2", text)
    return [token.lower() for token in _KEY_TOKEN_RE.findall(text)]


def is_sensitive_key(key: Any) -> bool:
    """URL query / path / fragment 凭据键判定（含简写 ``key`` / ``sig``，不含 PII）。"""
    normalized = _normalize_key(key)
    if not normalized:
        return False
    if normalized in NON_SENSITIVE_KEY_EXACT:
        return False
    if normalized in SENSITIVE_KEY_EXACT:
        return True
    if any(marker in normalized for marker in SENSITIVE_KEY_MARKERS):
        return True
    return normalized in SENSITIVE_KEY_TOKENS or any(
        token in SENSITIVE_KEY_TOKENS for token in _key_tokens(key)
    )


def is_sensitive_credential_key(key: Any) -> bool:
    """结构化配置 / 协议 / 鉴权树凭据键判定（R1-02 / R1-03）。

    与 :func:`is_sensitive_key` 共享真凭据标记，但排除仅适用于 URL 短参数的
    泛化键 ``key`` / ``sig``，也排除 ``email`` / ``phone`` / ``mobile`` 等
    PII 字段；``*masked`` 展示键同样不重复脱敏/加密。
    """
    normalized = _normalize_key(key)
    if not normalized or normalized in {"key", "sig"}:
        return False
    if normalized.endswith("masked"):
        return False
    return is_sensitive_key(key)


def is_sensitive_object_key(key: Any) -> bool:
    """审计 / 审批 / PII 展示脱敏口径。

    等于 :func:`is_sensitive_credential_key` 加上 ``phone`` / ``mobile`` /
    ``email`` 命中；排除泛化 ``key`` / ``sig`` 与 ``*masked``。结构化协议 /
    鉴权配置/模板不应使用本函数，避免误掩或误加密业务字段与联系方式。
    """
    normalized = _normalize_key(key)
    if not normalized or normalized in {"key", "sig"}:
        return False
    if normalized.endswith("masked"):
        return False
    if any(marker in normalized for marker in ("phone", "mobile", "email")):
        return True
    return is_sensitive_credential_key(key)


def is_placeholder(value: Any) -> bool:
    return isinstance(value, str) and value.strip() == MASK


def is_template_reference(value: Any) -> bool:
    return isinstance(value, str) and _VARIABLE_REFERENCE.match(value) is not None


def mask_value(value: Any) -> Any:
    return MASK


def mask_mapping(
    mapping: dict[str, Any] | None,
    *,
    skip_keys: Iterable[str] = (),
) -> dict[str, Any] | None:
    """对一维字典中命中敏感键名、且值不是纯变量引用的明文值脱敏为 ``***``。

    R1-02：结构化协议 / 模板使用 ``is_sensitive_credential_key``，既保留业务
    字段 ``key`` / ``sig``，也不再误掩 ``email`` / ``phone`` / ``mobile``；
    URL / path 扫描仍使用 ``is_sensitive_key``，审计/PII 使用
    ``is_sensitive_object_key``。
    """
    if not isinstance(mapping, dict):
        return mapping
    skipped = {_normalize_key(item) for item in skip_keys}
    masked: dict[str, Any] = {}
    for key, value in mapping.items():
        if _normalize_key(key) in skipped:
            masked[key] = value
        elif is_sensitive_credential_key(key) and not is_template_reference(value) and value not in (None, ""):
            masked[key] = MASK
        else:
            masked[key] = value
    return masked


def mask_nested(value: Any, *, depth: int = 0) -> Any:
    """递归脱敏任意嵌套的 dict / list（用于 pre_hook.body、模型 extra_params 等）。"""
    if depth > 16:
        return copy.deepcopy(value)
    if isinstance(value, dict):
        masked = mask_mapping(value)
        return {key: mask_nested(item, depth=depth + 1) for key, item in masked.items()}
    if isinstance(value, list):
        return [mask_nested(item, depth=depth + 1) for item in value]
    return copy.deepcopy(value)


def merge_placeholders(
    incoming: Any,
    existing: Any,
    *,
    depth: int = 0,
) -> Any:
    """更新载荷中的 ``***`` 占位符不覆盖库中原值（与 basic_auth 保留语义一致）。"""
    if depth > 16:
        return incoming
    if isinstance(incoming, dict):
        merged = dict(incoming)
        base = existing if isinstance(existing, dict) else {}
        for key, value in incoming.items():
            if is_placeholder(value) and key in base:
                merged[key] = copy.deepcopy(base[key])
            else:
                merged[key] = merge_placeholders(value, base.get(key), depth=depth + 1)
        return merged
    if isinstance(incoming, list) and isinstance(existing, list):
        return [
            merge_placeholders(item, existing[index] if index < len(existing) else None, depth=depth + 1)
            for index, item in enumerate(incoming)
        ]
    return incoming


def mask_pre_hook(pre_hook: Any) -> Any:
    """脱敏前置接口配置中的 headers / body / cookies 敏感字段。

    兼容单步 ``pre_hook`` 对象与多步 ``pre_hooks`` 数组：Cookie 值默认全部视为
    敏感，仅保留纯 ``{{ var }}`` 模板骨架，避免 QA 明文 Cookie 回传给无密钥权限成员。
    """
    if isinstance(pre_hook, list):
        return [mask_pre_hook(item) for item in pre_hook]
    if isinstance(pre_hook, dict):
        masked = dict(pre_hook)
        masked["headers"] = mask_mapping(pre_hook.get("headers") or {})
        masked["body"] = mask_nested(pre_hook.get("body"))
        if isinstance(pre_hook.get("cookies"), dict):
            masked["cookies"] = mask_cookie_mapping(pre_hook.get("cookies"))
        return masked
    return pre_hook


def mask_cookie_mapping(mapping: dict[str, Any] | None) -> dict[str, Any] | None:
    """Cookie 映射全量脱敏：除纯模板引用外，所有字面量值一律掩码。"""
    if not isinstance(mapping, dict):
        return mapping
    return {
        key: (
            value
            if value in (None, "") or is_template_reference(value)
            else MASK
        )
        for key, value in mapping.items()
    }


def mask_cookies_template(mapping: dict[str, Any] | None) -> dict[str, Any] | None:
    """主对话 ``cookies_template`` 的脱敏别名（保持骨架）。"""
    return mask_cookie_mapping(mapping)



_URL_CREDENTIAL_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s@]*:)[^/\s@]+(@)")

#: R7-A05 / R8-A07：单层 / 多层百分号编码的矩阵 / 查询 / 片段分隔符（``%3B`` /
#: ``%26`` / ``%23`` / ``%3F`` 及多层 ``%253B`` / ``%2526`` / ``%2523`` / ``%253F``）。
_ENCODED_SEPARATOR_PATTERN = r"%(?:25)*(?:3[bBfF]|26|23)"
_PARAM_ASSIGN_RE = re.compile(r"=|%(?:25)*3[dD]", re.IGNORECASE)
#: R8-A07：与 environments.py 对齐（5 轮）后仍残留百分号编码的键，fail-closed 掩码。
_RESIDUAL_ENCODED_RE = re.compile(r"%[0-9A-Fa-f]{2}")


def _bounded_unquote_key(value: str, *, rounds: int = 5) -> str:
    """R7-A05 / R8-A07：对参数键做有界解码（5 轮），覆盖多层编码键名。"""
    text = value
    for _ in range(rounds):
        decoded = unquote_plus(text)
        if decoded == text:
            break
        text = decoded
    return text


def _mask_param_assignments(pair: str) -> str:
    """掩码单个分隔片段内任意 ``=`` / ``%3D``（含多层编码）赋值的敏感值。

    与 ``environments._has_path_credentials`` 的 ``segment.split("=")`` 口径对齐：
    片段 ``/chat%3Dkey=SECRET`` 的两个赋值分隔符之间键为 ``key``，命中敏感键后
    从当前赋值分隔符之后整段替换为 ``%2A%2A%2A``。
    """
    if not pair:
        return pair
    matches = list(_PARAM_ASSIGN_RE.finditer(pair))
    if not matches:
        return pair
    prev_end = 0
    for match in matches:
        key = _bounded_unquote_key(pair[prev_end : match.start()]).strip()
        prev_end = match.end()
        if not key or prev_end >= len(pair):
            continue
        if _RESIDUAL_ENCODED_RE.search(key) or is_sensitive_key(key):
            return f"{pair[:match.end()]}{quote_plus(MASK)}"
    return pair


def _mask_delimited_params(section: str, *, separators: str = "&;?") -> str:
    """按字面 / 编码分隔符扫描参数并掩码敏感键值（R5-A05 / R7-A05 / R8-A07）。"""
    if not section:
        return section
    split_re = re.compile(
        rf"([{re.escape(separators)}]|{_ENCODED_SEPARATOR_PATTERN})",
        re.IGNORECASE,
    )
    parts = split_re.split(section)
    for index in range(0, len(parts), 2):
        parts[index] = _mask_param_assignments(parts[index])
    return "".join(parts)


def _mask_path_matrix(path: str) -> str:
    """掩码 URL path 中 ``;`` / ``&`` / 编码分隔符 / ``=`` / ``%3D`` 凭据赋值。

    R5-A05 / R6-A06 / R7-A05 / R8-A06 / A3-03：与 ``environments._has_path_credentials``
    对齐，路径段中 ``/chat%3Dkey=SECRET``、``/chat%3Daccess_token%3DSECRET`` 等
    path / 多层编码赋值形态同样脱敏，良性 ``/chat%3Dpage=1`` 保持原样。
    """
    if not path or not (
        re.search(rf"[;&]|{_ENCODED_SEPARATOR_PATTERN}", path, re.IGNORECASE)
        or _PARAM_ASSIGN_RE.search(path)
    ):
        return path
    parts = re.split(
        rf"([;&]|{_ENCODED_SEPARATOR_PATTERN})", path, flags=re.IGNORECASE
    )
    masked_parts: list[str] = []
    for index, part in enumerate(parts):
        if index % 2 == 1:
            masked_parts.append(part)
        else:
            masked_parts.append(_mask_delimited_params(part, separators="&"))
    return "".join(masked_parts)


def _section_has_sensitive_params(section: str, *, separators: str = "&;?#") -> bool:
    """检测 URL path / query / fragment 片段中任意敏感键赋值（保留空值键命中）。"""
    if not section:
        return False
    split_re = re.compile(
        rf"([{re.escape(separators)}]|{_ENCODED_SEPARATOR_PATTERN})",
        re.IGNORECASE,
    )
    parts = split_re.split(section)
    for index, part in enumerate(parts):
        if index % 2 == 1:
            continue
        prev_end = 0
        for match in _PARAM_ASSIGN_RE.finditer(part):
            key = _bounded_unquote_key(part[prev_end : match.start()]).strip()
            prev_end = match.end()
            if not key:
                continue
            if _RESIDUAL_ENCODED_RE.search(key) or is_sensitive_key(key):
                return True
    return False


def has_url_credentials(url: str | None) -> bool:
    """URL / 相对路径是否携带任意凭据（userinfo、路径赋值、编码分隔符/键、query/fragment）。

    与 :func:`mask_url_credentials` 同口径，但会识别空值敏感键等“即使无可掩码值
    也属于凭据 URL”的形态（通知通道整条 URL 加密判定使用）。
    """
    if not url:
        return False
    raw = str(url)
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return bool(_URL_CREDENTIAL_RE.search(raw)) or _section_has_sensitive_params(
            raw, separators="&;?#"
        )
    if parsed.netloc and "@" in parsed.netloc:
        return True
    return (
        _section_has_sensitive_params(parsed.path, separators=";&?#")
        or _section_has_sensitive_params(parsed.query, separators="&;?")
        or _section_has_sensitive_params(parsed.fragment, separators="&;?#")
    )


def mask_url_credentials(url: str | None) -> str:
    """脱敏连接串与相对路径中的明文密码及敏感查询/矩阵/片段参数，避免落盘日志泄漏。

    R4-A13：除带 scheme 的绝对 URL 外，同时支持 ``/api/v1/...?ticket=...`` /
    ``?token=...`` 等相对请求路径（``mask_url_credentials('/x?ticket=...')``）。
    R5-A05：覆盖 path ``;`` 矩阵参数、query 与 fragment 中 ``[&;]`` 分隔的敏感键。
    """
    if not url:
        return ""
    raw = str(url)
    try:
        parsed = urlsplit(raw)
    except ValueError:
        # 畸形 URL（如非法 IPv6 / 端口）与检测 fallback 保持同口径：同时掩码
        # userinfo 与 query/path/fragment 中的凭据赋值，避免回退分支只掩 userinfo。
        masked_raw = _URL_CREDENTIAL_RE.sub(r"\1" + MASK + r"\2", raw)
        return _mask_delimited_params(masked_raw, separators="&;?#")

    netloc = parsed.netloc
    if netloc and "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, _ = userinfo.split(":", 1)
            netloc = f"{user}:{MASK}@{hostport}"
        elif userinfo:
            netloc = f"{MASK}@{hostport}"

    path = _mask_path_matrix(parsed.path)
    query = (
        _mask_delimited_params(parsed.query, separators="&;?")
        if parsed.query
        else parsed.query
    )
    fragment = (
        _mask_delimited_params(parsed.fragment, separators="&;?#")
        if parsed.fragment
        else parsed.fragment
    )

    return urlunsplit((parsed.scheme, netloc, path, query, fragment))


__all__ = (
    "MASK",
    "SENSITIVE_KEY_MARKERS",
    "has_url_credentials",
    "is_placeholder",
    "is_sensitive_credential_key",
    "is_sensitive_key",
    "is_sensitive_object_key",
    "mask_cookie_mapping",
    "mask_cookies_template",
    "mask_mapping",
    "mask_nested",
    "mask_pre_hook",
    "mask_url_credentials",
    "mask_value",
    "merge_placeholders",
)
