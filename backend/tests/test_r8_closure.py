"""R8 收口回归：7 项 P3 残余/回归（R8-A02 ~ R8-A08）。"""

from __future__ import annotations

from decimal import Decimal

from agent_eval.api.v1.environments import _has_path_credentials
from agent_eval.core.audit import sanitize_audit_detail
from agent_eval.core.logging import _redact_text
from agent_eval.core.secret_masker import mask_url_credentials
from agent_eval.schemas.case import FactAtom
from agent_eval.services.approvals.handlers.base import (
    canonical_hash,
    is_non_sensitive_numeric_key,
    redact_payload,
)
from agent_eval.services.grading.matchers import match_banned, match_fact
from agent_eval.services.grading.normalize import (
    contains_any_unnegated,
    iter_unnegated_numbers,
    normalize_date_text,
    normalize_for_token_match,
)


# --------------------------------------------------------------------------- #
# R8-A02：连字符/空白/camelCase 形式的 cookie template 键仍需掩码字面量
# --------------------------------------------------------------------------- #
def test_r8_a02_cookie_template_key_variants_redact_literals_keep_templates() -> None:
    for key in (
        "cookies_template",
        "cookies-template",
        "cookie-template",
        "Cookies-Template",
        "COOKIES-TEMPLATE",
        "cookies template",
        "cookie template",
        "CookieTemplate",
    ):
        payload = {
            key: {
                "sid": "COOKIEVAL",
                "session": "SESSIONVAL",
                "ref": "{{ sid }}",
            }
        }
        expected = {"sid": "***", "session": "***", "ref": "{{ sid }}"}
        redacted = redact_payload(payload)
        assert redacted[key] == expected, (key, redacted)
        cleaned = sanitize_audit_detail(payload)
        assert cleaned is not None
        assert cleaned[key] == expected, (key, cleaned)
        assert "COOKIEVAL" not in str(redacted)
        assert "SESSIONVAL" not in str(cleaned)

        # 字面量 Cookie 值变化不应影响 canonical_hash（均归一为掩码）；模板引用保持原样。
        assert canonical_hash({key: {"sid": "COOKIEVAL"}}) == canonical_hash(
            {key: {"sid": "OTHER"}}
        ), key
        assert canonical_hash({key: {"sid": "COOKIEVAL"}}) == canonical_hash(
            {key: {"sid": "***"}}
        ), key
        compact_key = (
            key.replace("-", "").replace("_", "").replace(" ", "").lower()
        )
        canonical_key = (
            "cookies_template"
            if compact_key.startswith("cookies")
            else "cookie_template"
        )
        assert canonical_hash({key: {"sid": "COOKIEVAL"}}) == canonical_hash(
            {canonical_key: {"sid": "COOKIEVAL"}}
        ), key
        assert canonical_hash({key: {"ref": "{{ sid }}"}}) == canonical_hash(
            {canonical_key: {"ref": "{{ sid }}"}}
        ), key


# --------------------------------------------------------------------------- #
# R8-A03：日期路径 U+00AF / U+02DC 在 NFKC 前归一为破折号
# --------------------------------------------------------------------------- #
def test_r8_a03_date_normalization_handles_macron_and_small_tilde() -> None:
    for variant in ("\u00af", "\u02dc"):
        text = f"账期 2025{variant}03{variant}05 到期"
        assert normalize_date_text(text) == "账期 2025-03-05 到期", repr(variant)
        banned = FactAtom(id="b.date", kind="date", value="2025-03-05")
        assert match_banned(banned, text) == "2025-03-05", repr(variant)
        missing = FactAtom(id="b.date2", kind="date", value="2025-03-06")
        assert match_banned(missing, text) is None, repr(variant)
        outcome = match_fact(banned, text, [], is_gate=True)
        assert outcome.passed is True, (repr(variant), outcome.to_dict())


# --------------------------------------------------------------------------- #
# R8-A08：Cc 空白字符保持 token 边界，不得把 10\n20 粘连为 1020
# --------------------------------------------------------------------------- #
def test_r8_a08_control_whitespace_keeps_token_boundaries() -> None:
    banned_10_text = FactAtom(id="b.text10", kind="text", value="10")
    banned_1020_text = FactAtom(id="b.text1020", kind="text", value="1020")
    banned_10_set = FactAtom(id="b.set10", kind="set", values=["10"])
    banned_1020_set = FactAtom(id="b.set1020", kind="set", values=["1020"])
    banned_1020_scalar = FactAtom(
        id="b.scalar1020", kind="scalar", value=1020, unit=None, tolerance=0
    )
    for whitespace in ("\n", "\t", "\r", "\x0b", "\x0c", "\r\n"):
        text = f"10{whitespace}20"
        normalized = normalize_for_token_match(text)
        assert normalized != "1020", repr(whitespace)
        assert iter_unnegated_numbers(text) == [Decimal(10), Decimal(20)], repr(
            whitespace
        )
        assert contains_any_unnegated(text, ["10"]) == "10", repr(whitespace)
        assert contains_any_unnegated(text, ["20"]) == "20", repr(whitespace)
        assert contains_any_unnegated(text, ["1020"]) is None, repr(whitespace)

        answer = f"范围 {text} 元"
        assert match_banned(banned_10_text, answer) == "10", repr(whitespace)
        assert match_banned(banned_10_set, answer) == "10", repr(whitespace)
        assert match_banned(banned_1020_text, answer) is None, repr(whitespace)
        assert match_banned(banned_1020_set, answer) is None, repr(whitespace)
        assert match_banned(banned_1020_scalar, answer) is None, repr(whitespace)


# --------------------------------------------------------------------------- #
# R8-A04：diff wrapper 中的非敏感统计 token 数值不再被过度掩码
# --------------------------------------------------------------------------- #
def test_r8_a04_diff_wrapper_and_token_stats_preserved() -> None:
    for key in (
        "judge_prompt_tokens",
        "judge_completion_tokens",
        "judge-prompt-tokens",
        "judge-completion-tokens",
    ):
        assert is_non_sensitive_numeric_key(key) is True, key
        payload = {key: 7}
        assert redact_payload(payload)[key] == 7, key
        cleaned = sanitize_audit_detail(payload)
        assert cleaned is not None and cleaned[key] == 7, key

    for key in (
        "judge_tokens",
        "simulator_tokens",
        "simulator_prompt_tokens",
        "simulator_completion_tokens",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "revoked-tokens",
        "max-tokens",
        "token-id",
        "judge_prompt_tokens",
        "judge_completion_tokens",
    ):
        for path in (key, f"usage.{key}"):
            field_payload = {"field": path, "before": 12, "after": 13}
            redacted_field = redact_payload(field_payload)
            assert redacted_field["before"] == 12, (path, redacted_field)
            assert redacted_field["after"] == 13, (path, redacted_field)
            cleaned_field = sanitize_audit_detail(field_payload)
            assert cleaned_field is not None
            assert cleaned_field["before"] == 12, (path, cleaned_field)
            assert cleaned_field["after"] == 13, (path, cleaned_field)

            path_payload = {"path": path, "old": 12, "new": 13}
            redacted_path = redact_payload(path_payload)
            assert redacted_path["old"] == 12, (path, redacted_path)
            assert redacted_path["new"] == 13, (path, redacted_path)
            cleaned_path = sanitize_audit_detail(path_payload)
            assert cleaned_path is not None
            assert cleaned_path["old"] == 12, (path, cleaned_path)
            assert cleaned_path["new"] == 13, (path, cleaned_path)


# --------------------------------------------------------------------------- #
# R8-A05：diff 路径中的连字符敏感键（config.api-key / config.X-API-Key）仍掩码
# --------------------------------------------------------------------------- #
def test_r8_a05_diff_path_hyphenated_sensitive_keys_masked() -> None:
    for path in (
        "config.api-key",
        "config.X-API-Key",
        "config.x-api-key",
        'config["api-key"]',
        "credentials.access-token",
    ):
        field_payload = {
            "field": path,
            "before": "BEFORE_SECRET",
            "after": "AFTER_SECRET",
        }
        redacted_field = redact_payload(field_payload)
        assert redacted_field["before"] == "***", (path, redacted_field)
        assert redacted_field["after"] == "***", (path, redacted_field)
        cleaned_field = sanitize_audit_detail(field_payload)
        assert cleaned_field is not None
        assert cleaned_field["before"] == "***", (path, cleaned_field)
        assert cleaned_field["after"] == "***", (path, cleaned_field)

        path_payload = {"path": path, "old": "OLD_SECRET", "new": "NEW_SECRET"}
        redacted_path = redact_payload(path_payload)
        assert redacted_path["old"] == "***", (path, redacted_path)
        assert redacted_path["new"] == "***", (path, redacted_path)
        cleaned_path = sanitize_audit_detail(path_payload)
        assert cleaned_path is not None
        assert cleaned_path["old"] == "***", (path, cleaned_path)
        assert cleaned_path["new"] == "***", (path, cleaned_path)

    benign = {"field": "config.page", "before": "OLD", "after": "NEW"}
    assert redact_payload(benign) == benign


# --------------------------------------------------------------------------- #
# R8-A06：路径守卫多重 # / fragment 内 ? / 无分隔编码 = 绕过
# --------------------------------------------------------------------------- #
def test_r8_a06_path_guard_nested_fragment_query_and_encoded_assignment() -> None:
    for raw in (
        "/chat%23%23key=SECRET",
        "/chat##key=SECRET",
        "/chat#a#key=SECRET",
        "/chat#route?key=SECRET",
        "/chat%23route%3Fkey=SECRET",
        "/chat%3Dkey=SECRET",
        "/chat%3Daccess_token%3DSECRET",
    ):
        assert _has_path_credentials(raw) is True, raw

    for raw in (
        "/chat##page=1",
        "/chat#route?page=1",
        "/chat%3Dpage=1",
        "/api/v1/x?x=1#page=2",
        "/chat;page=1",
        "/chat%3Bpage=1",
    ):
        assert _has_path_credentials(raw) is False, raw


# --------------------------------------------------------------------------- #
# R8-A07：日志脱敏 %3F / fragment ? / 5 轮深层编码键与 fail-closed
# --------------------------------------------------------------------------- #
def test_r8_a07_encoded_query_fragment_and_deep_key_redaction() -> None:
    for raw_url in (
        "/chat%3Fkey=SECRET",
        "/x#frag?key=SECRET",
        "/chat%23route%3Fkey=SECRET",
        "/api/v1/x?%252525256bey=SECRET",
        "/api/v1/x?a=1%3Ftoken=SECRET",
        # 超过 5 轮仍有 %XX 残留：fail-closed 掩码参数值
        "/api/v1/x?%25252525256bey=SECRET",
    ):
        masked = mask_url_credentials(raw_url)
        assert "SECRET" not in masked, (raw_url, masked)
        assert "%2A%2A%2A" in masked, (raw_url, masked)

    for text, secret in (
        ("GET /api/v1/x%3Faccess_token%3DSECRET HTTP/1.1", "SECRET"),
        ("GET /api/v1/chat%3Fkey=SECRET HTTP/1.1", "SECRET"),
        ("GET /x#frag?key=SECRET HTTP/1.1", "SECRET"),
        ("GET /chat%23route%3Fkey=SECRET HTTP/1.1", "SECRET"),
        ("GET /api/v1/x?%252525256bey=SECRET HTTP/1.1", "SECRET"),
        ("GET /api/v1/x?%25252525256bey=SECRET HTTP/1.1", "SECRET"),
        ("chat%3Fkey=SECRET", "SECRET"),
    ):
        redacted = _redact_text(text)
        assert secret not in redacted, (text, redacted)
        assert "%2A%2A%2A" in redacted, (text, redacted)

    for raw_url in (
        "/chat%3Bpage=1",
        "/chat%3Bpage%3D1",
        "/chat%253Bpage=1",
        "/chat%3Fpage=1",
        "/x#frag?page=1",
    ):
        assert mask_url_credentials(raw_url) == raw_url, raw_url
