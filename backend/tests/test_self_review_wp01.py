"""Self-Review WP01 regressions (SR-03 / SR-06)."""

from __future__ import annotations

from typing import Any

from agent_eval.api.v1.notifications import _preserve_masked_ciphertexts
from agent_eval.core.audit import sanitize_audit_detail
from agent_eval.services.approvals.handlers.base import redact_payload


def test_sr03_redaction_preserves_revoked_credentials_prefix_and_none() -> None:
    payload: dict[str, Any] = {
        "revoked_credentials": {"revoked_tokens": 2, "revoked_invites": 1},
        "token_prefix": "ae_pat_abcd1234",
        "api_key": None,
        "password": "plain-secret",
    }
    redacted = redact_payload(payload)
    assert redacted["revoked_credentials"] == {
        "revoked_tokens": 2,
        "revoked_invites": 1,
    }
    assert redacted["token_prefix"] == "ae_pat_abcd1234"
    assert "api_key" in redacted and redacted["api_key"] is None
    assert redacted["password"] == "***"

    cleaned = sanitize_audit_detail(payload)
    assert cleaned is not None
    assert cleaned["revoked_credentials"] == {
        "revoked_tokens": 2,
        "revoked_invites": 1,
    }
    assert cleaned["token_prefix"] == "ae_pat_abcd1234"
    assert cleaned["password"] == "***"


def test_sr06_preserve_masked_ciphertexts_never_restores_old_plaintext() -> None:
    old = {"url": "https://old.example", "token": "old-plain-token"}
    new = {"token_encrypted": "NEW-CIPHERTEXT"}
    incoming = {"token": "***"}
    _preserve_masked_ciphertexts(old, new, incoming)
    assert new == {"token_encrypted": "NEW-CIPHERTEXT"}
    assert "token" not in new
