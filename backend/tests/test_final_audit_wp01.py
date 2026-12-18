"""Final dual-audit closure regression tests (Domain 1: auth / RBAC / approvals / notifications / redaction / locks)."""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql
from test_rbac_and_onboarding import (
    _admin_headers,
    _domain,
    _login,
    _make_user,
    _project,
    _role,
)

from agent_eval.api.v1 import notifications as notifications_api
from agent_eval.core.context import CurrentUser
from agent_eval.core.crypto import decrypt_value
from agent_eval.core.logging import _redact_text
from agent_eval.core.permissions import DOMAIN_PERMISSION_CODES
from agent_eval.core.project_scope import (
    compute_domain_permissions,
    is_token_project_allowed,
)
from agent_eval.core.secret_masker import (
    MASK,
    has_url_credentials,
    is_sensitive_key,
    is_sensitive_object_key,
    mask_mapping,
    mask_nested,
    mask_pre_hook,
    mask_url_credentials,
)
from agent_eval.core.security import hash_api_token
from agent_eval.db.base import now as db_now
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.user import SysAuditLog, SysUser, sys_user_role
from agent_eval.models.workspace import (
    DomainMember,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.approvals.handlers.base import (
    canonical_hash,
    is_secret_key,
    redact_payload,
)
from agent_eval.services.auth import service as auth_service
from agent_eval.services.notifications import get_notification_channel
from agent_eval.services.notifications.pat_scope import pat_notification_project_ids
from agent_eval.services.workspaces import onboarding as onboarding_service

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]

BASE = "http://t/api/v1"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


async def _max_audit_id() -> int:
    async with open_bypass_session() as db:
        return int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)


async def _purge_audits_after(max_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(SysAuditLog).where(SysAuditLog.id > int(max_id)))
        await db.commit()


async def _purge_users(user_ids: list[int]) -> None:
    if not user_ids:
        return
    async with open_bypass_session() as db:
        await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids)))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
        await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(user_ids)))
        await db.execute(
            delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
        )
        await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


# --------------------------------------------------------------------------- #
# A1-01: notification channel URL masking / encryption completeness
# --------------------------------------------------------------------------- #
def test_a1_01_notification_url_credential_matrix_encrypts_and_masks() -> None:
    plugin = get_notification_channel("GENERIC_WEBHOOK")
    assert plugin is not None
    secret_keys = notifications_api._secret_keys(plugin.config_schema)

    credential_urls = [
        "https://example.com/cb;token=SECRET",
        "https://example.com/cb%3Btoken=SECRET",
        "https://example.com/cb%3Btoken%3DSECRET",
        "https://example.com/hook?to%6ben=SECRET",
        "https://example.com/hook?api%5Fkey=SECRET",
        "https://example.com/hook?x=1%3Btoken%3DSECRET",
        "https://example.com/hook#a=1%26sig=SECRET",
        "https://example.com/chat%3Dkey=SECRET",
        "https://example.com/chat%3Daccess_token%3DSECRET",
        "https://user:pw@example.com/cb",
    ]
    for url in credential_urls:
        assert notifications_api._url_has_sensitive_query(url) is True, url
        stored = notifications_api._encrypt_config({"url": url}, secret_keys)
        assert "url" not in stored and "url_encrypted" in stored, url
        assert "SECRET" not in str(stored) and "pw@" not in str(stored), url
        assert decrypt_value(stored["url_encrypted"]) == url
        echoed = notifications_api._mask_config(stored, secret_keys)["url"]
        assert "SECRET" not in echoed and "pw@" not in echoed, (url, echoed)
        assert "***" in echoed, (url, echoed)
        assert "SECRET" not in notifications_api._mask_url_value(url)

    benign = "https://example.com/hook?page=1&lang=zh"
    assert notifications_api._url_has_sensitive_query(benign) is False
    stored_benign = notifications_api._encrypt_config({"url": benign}, secret_keys)
    assert stored_benign.get("url") == benign and "url_encrypted" not in stored_benign
    assert notifications_api._mask_url_value(benign) == benign


async def test_a1_01_notification_channel_api_encrypts_masked_encoded_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _allow_url(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(notifications_api, "assert_url_allowed", _allow_url)
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        user = await _make_user(db, f"wp01_url_{sfx}")
        await db.commit()
        uid, username = int(user.id), user.username

    original_url = "https://example.com/hook?x=1%3Bapi%5Fkey=URLSECRET%3D1"
    channel_id: int | None = None
    try:
        async with _client() as client:
            _, headers = await _login(client, username)
            created = await client.post(
                "/notifications/channels",
                headers=headers,
                json={
                    "name": "WP01 encoded URL",
                    "channel_type": "GENERIC_WEBHOOK",
                    "is_active": True,
                    "config": {"url": original_url},
                },
            )
            assert created.status_code == 201, created.text
            channel_id = int(created.json()["id"])
            masked_url = created.json()["config"]["url"]
            assert "URLSECRET" not in masked_url and "***" in masked_url

            listed = await client.get("/notifications/channels", headers=headers)
            assert listed.status_code == 200, listed.text
            listed_item = next(i for i in listed.json() if i["id"] == channel_id)
            assert listed_item["config"]["url"] == masked_url

            async with open_bypass_session() as db:
                stored = await db.get(notifications_api.NotificationChannel, channel_id)
                assert stored is not None
                assert "url" not in stored.config_json
                assert "url_encrypted" in stored.config_json
                assert "URLSECRET" not in str(stored.config_json)
                assert decrypt_value(stored.config_json["url_encrypted"]) == original_url

            # PATCH masked echo preserves encrypted URL completely (c65af3b contract).
            patched = await client.patch(
                f"/notifications/channels/{channel_id}",
                headers=headers,
                json={"config": {"url": masked_url}},
            )
            assert patched.status_code == 200, patched.text
            async with open_bypass_session() as db:
                stored_after = await db.get(
                    notifications_api.NotificationChannel, channel_id
                )
                assert stored_after is not None
                assert "url" not in stored_after.config_json
                assert decrypt_value(stored_after.config_json["url_encrypted"]) == original_url
    finally:
        if channel_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(notifications_api.NotificationChannel).where(
                        notifications_api.NotificationChannel.id == channel_id
                    )
                )
                await db.commit()
        await _purge_users([uid])


# --------------------------------------------------------------------------- #
# A1-02: approval redaction / canonical hash sensitive keys
# --------------------------------------------------------------------------- #
def test_a1_02_approval_redaction_and_canonical_hash_cover_sensitive_keys() -> None:
    for key in ("signature", "ticket", "sessionKey", "accessKey", "X-Signature"):
        assert is_secret_key(key) is True, key
    for key in ("max_tokens", "token_count", "cookies_template", "has_api_key", "api_keys"):
        assert is_secret_key(key) is False, key

    payload = {
        "X-Signature": "S1",
        "ticket": "T1",
        "sessionKey": "K1",
        "accessKey": "A1",
        "signature": "S2",
        "api_key": "API1",
        "password": "PW1",
        "key": "business-key",
        "sig": "business-sig",
        "has_api_key": True,
        "max_tokens": 256,
        "token_count": 7,
        "cookies_template": {"sid": "LITERAL"},
    }
    redacted = redact_payload(payload)
    for key in (
        "X-Signature",
        "ticket",
        "sessionKey",
        "accessKey",
        "signature",
        "api_key",
        "password",
    ):
        assert redacted[key] == MASK, key
    assert redacted["key"] == "business-key"
    assert redacted["sig"] == "business-sig"
    assert redacted["has_api_key"] is True
    assert redacted["max_tokens"] == 256
    assert redacted["token_count"] == 7
    assert redacted["cookies_template"] == {"sid": MASK}
    assert "S1" not in str(redacted) and "T1" not in str(redacted)
    assert "K1" not in str(redacted) and "A1" not in str(redacted)

    hash_a = canonical_hash(payload)
    rotated = {
        **payload,
        "X-Signature": "ROTATED-SIGNATURE",
        "ticket": "ROTATED-TICKET",
        "sessionKey": "ROTATED-KEY",
        "accessKey": "ROTATED-ACCESS",
        "signature": "ROTATED-S2",
        "api_key": "ROTATED-API",
        "password": "ROTATED-PW",
    }
    assert canonical_hash(rotated) == hash_a
    changed_business = {**payload, "max_tokens": 512}
    assert canonical_hash(changed_business) != hash_a


# --------------------------------------------------------------------------- #
# A1-03: strict token scope type branching for PAT notification scope
# --------------------------------------------------------------------------- #
def _pat_user(**overrides: Any) -> CurrentUser:
    base: dict[str, Any] = {
        "id": 7,
        "username": "pat-user",
        "display_name": "pat-user",
        "roles": frozenset(),
        "permissions": frozenset(),
        "is_admin": False,
        "is_pat": True,
        "token_scopes": frozenset({"notification:read"}),
    }
    base.update(overrides)
    return CurrentUser(**base)


def test_a1_03_pat_scope_uses_token_scope_type_not_bound_project() -> None:
    global_user = _pat_user(
        is_global_admin_token=True, token_scope_type="GLOBAL", project_id=10
    )
    assert pat_notification_project_ids(global_user) is None

    user_bound = _pat_user(
        token_scope_type="USER",
        project_id=10,
        allowed_project_ids=frozenset({10, 20}),
    )
    assert pat_notification_project_ids(user_bound) == frozenset({10, 20})
    # Request header binding must not narrow USER PAT notification scope.
    assert notifications_api._pat_locked_project_id(user_bound) is None
    assert is_token_project_allowed(user_bound, 20) is True

    user_unrestricted = _pat_user(
        token_scope_type="USER", project_id=10, allowed_project_ids=None
    )
    assert pat_notification_project_ids(user_unrestricted) is None
    user_empty = _pat_user(
        token_scope_type="USER", project_id=10, allowed_project_ids=frozenset()
    )
    assert pat_notification_project_ids(user_empty) == frozenset()

    project_user = _pat_user(token_scope_type="PROJECT", project_id=10)
    assert pat_notification_project_ids(project_user) == frozenset({10})
    assert notifications_api._pat_locked_project_id(project_user) == 10
    assert is_token_project_allowed(project_user, 20) is False

    legacy_locked = _pat_user(project_id=10)
    assert pat_notification_project_ids(legacy_locked) == frozenset({10})
    assert is_token_project_allowed(legacy_locked, 20) is False
    legacy_whitelist = _pat_user(
        project_id=10, allowed_project_ids=frozenset({10, 20})
    )
    assert pat_notification_project_ids(legacy_whitelist) == frozenset({10, 20})
    assert is_token_project_allowed(legacy_whitelist, 20) is True


async def test_a1_03_user_pat_bound_header_notifications_and_workspaces_my() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    token_id: int | None = None
    event_ids: list[int] = []
    delivery_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            dev_id, qa_id = int(dev.id), int(qa.id)
            user = await _make_user(
                db,
                f"wp01_pat_{sfx}",
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                ),
            )
            user_id = int(user.id)
            raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=user_id,
                project_id=None,
                name=f"wp01-user-{sfx}",
                token_prefix=raw_pat[:16],
                token_hash=hash_api_token(raw_pat),
                scopes=["notification:read", "case:read"],
                scope_type="USER",
                allowed_project_ids=[dev_id, qa_id],
                expires_at=db_now() + timedelta(days=1),
            )
            db.add(token)
            await db.flush()
            token_id = int(token.id)
            for tag, proj in (("dev", dev), ("qa", qa)):
                event = NotificationEvent(
                    event_uid=f"wp01-{sfx}-{tag}",
                    event_type="task.completed",
                    category="TASK",
                    project_id=int(proj.id),
                    project_code=proj.code,
                    title=f"{tag} {sfx}",
                    message=f"{tag} body",
                    owner_user_id=user_id,
                )
                db.add(event)
                await db.flush()
                event_ids.append(int(event.id))
                delivery = NotificationDelivery(
                    event_id=int(event.id),
                    user_id=user_id,
                    delivery_kind="INBOX",
                    status="SENT",
                )
                db.add(delivery)
                await db.flush()
                delivery_ids.append(int(delivery.id))
            await db.commit()
        assert user_id is not None and token_id is not None
        headers = {
            "Authorization": f"Bearer {raw_pat}",
            "X-Project-Id": str(dev_id),
        }
        async with _client() as client:
            inbox = await client.get("/notifications", headers=headers)
            assert inbox.status_code == 200, inbox.text
            body = inbox.json()
            assert body["total"] == 2, body
            assert {item["project_id"] for item in body["items"]} == {dev_id, qa_id}

            # QA delivery is inside whitelist and must be markable despite header binding DEV.
            qa_delivery = next(
                item["id"]
                for item in body["items"]
                if item["project_id"] == qa_id
            )
            marked = await client.post(
                f"/notifications/{qa_delivery}/read", headers=headers
            )
            assert marked.status_code == 200, marked.text

            ws = await client.get("/workspaces/my", headers=headers)
            assert ws.status_code == 200, ws.text
            projects = {
                p["code"]: p for d in ws.json()["domains"] for p in d["projects"]
            }
            assert {"ask-bill-dev", "ask-bill-qa"} <= set(projects), projects
            assert "case:read" in projects["ask-bill-qa"]["permissions"]
    finally:
        async with open_bypass_session() as db:
            if delivery_ids:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.id.in_(delivery_ids)
                    )
                )
            if event_ids:
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids))
                )
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            if user_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# A1-04 + A1-08: GLOBAL domain:manage token batch domain roles and permission contract
# --------------------------------------------------------------------------- #
def test_a1_08_global_domain_manage_permission_contract() -> None:
    user = _pat_user(
        is_global_admin_token=True,
        token_scopes=frozenset({"domain:manage"}),
    )
    import asyncio

    perms = asyncio.run(compute_domain_permissions(None, user, 1))  # type: ignore[arg-type]
    assert perms == DOMAIN_PERMISSION_CODES - {"domain:asset_write"}
    assert "domain:read" in perms
    assert "domain:members:manage" in perms
    assert "domain:projects:manage" in perms
    assert "domain:asset_write" not in perms

    asset_only = _pat_user(
        is_global_admin_token=True,
        token_scopes=frozenset({"domain:asset_write"}),
    )
    asset_perms = asyncio.run(compute_domain_permissions(None, asset_only, 1))  # type: ignore[arg-type]
    assert asset_perms == frozenset({"domain:asset_write"})

    wildcard = _pat_user(
        is_global_admin_token=True,
        token_scopes=frozenset({"domain:*"}),
    )
    wildcard_perms = asyncio.run(compute_domain_permissions(None, wildcard, 1))  # type: ignore[arg-type]
    assert wildcard_perms == DOMAIN_PERMISSION_CODES

    docs = (
        __import__("pathlib").Path(__file__).resolve().parents[2]
        / "docs"
        / "architecture"
        / "01-rbac-multi-tenant-and-security.md"
    ).read_text(encoding="utf-8")
    assert 'DOMAIN_PERMISSION_CODES - {"domain:asset_write"}' in docs


async def test_a1_04_global_token_batch_domain_roles_add_upgrade_downgrade_remove() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    token_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            bill = await _domain(db, "ask-bill")
            viewer = await _role(db, "DOMAIN_VIEWER")
            qa_lead = await _role(db, "DOMAIN_QA_LEAD")
            sys_admin_role = await _role(db, "SYSTEM_ADMIN")
            target = await _make_user(db, f"wp01_target_{sfx}")
            privileged_target = await _make_user(
                db, f"wp01_priv_{sfx}", platform_roles=("PLATFORM_AUDITOR",)
            )
            target_id = int(target.id)
            privileged_target_id = int(privileged_target.id)
            await db.commit()
            user_ids.extend([target_id, privileged_target_id])
            domain_id = int(bill.id)
            viewer_id, qa_lead_id = int(viewer.id), int(qa_lead.id)
            sys_admin_role_id = int(sys_admin_role.id)

        async with _client() as client:
            admin = await _admin_headers(client)
            minted = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": f"wp01-global-{sfx}",
                    "scopes": ["domain:manage"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert minted.status_code == 201, minted.text
            token_ids.append(int(minted.json()["id"]))
            global_headers = {"Authorization": f"Bearer {minted.json()['token']}"}

            # Add
            resp = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=global_headers,
                json={"assignments": [{"domain_id": domain_id, "role_id": viewer_id}]},
            )
            assert resp.status_code == 200, resp.text
            # Upgrade
            resp = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=global_headers,
                json={"assignments": [{"domain_id": domain_id, "role_id": qa_lead_id}]},
            )
            assert resp.status_code == 200, resp.text
            # Downgrade
            resp = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=global_headers,
                json={"assignments": [{"domain_id": domain_id, "role_id": viewer_id}]},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                member = await db.scalar(
                    select(DomainMember).where(
                        DomainMember.domain_id == domain_id,
                        DomainMember.user_id == target_id,
                    )
                )
                assert member is not None and int(member.role_id) == viewer_id

            # Remove
            resp = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=global_headers,
                json={"assignments": []},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (
                    await db.scalar(
                        select(DomainMember.id).where(
                            DomainMember.domain_id == domain_id,
                            DomainMember.user_id == target_id,
                        )
                    )
                    is None
                )

            # Platform role cannot be assigned through domain-roles; privileged platform user rejected.
            resp = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=global_headers,
                json={
                    "assignments": [
                        {"domain_id": domain_id, "role_id": sys_admin_role_id}
                    ]
                },
            )
            assert resp.status_code == 422, resp.text
            resp = await client.put(
                f"/users/{privileged_target_id}/domain-roles",
                headers=global_headers,
                json={"assignments": [{"domain_id": domain_id, "role_id": viewer_id}]},
            )
            assert resp.status_code == 403, resp.text
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            if user_ids:
                await db.execute(
                    delete(DomainMember).where(DomainMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
                )
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# A1-05: structured object masking keeps business key/sig
# --------------------------------------------------------------------------- #
def test_a1_05_structured_masking_preserves_business_key_and_sig() -> None:
    assert is_sensitive_key("key") is True
    assert is_sensitive_key("sig") is True
    assert is_sensitive_object_key("key") is False
    assert is_sensitive_object_key("sig") is False

    mapping = mask_mapping(
        {
            "key": "order_status",
            "sig": "business-signature-label",
            "api_key": "API-SECRET",
            "signature": "SIGN-SECRET",
            "access_token": "ACCESS-SECRET",
            "pin": "1234",
            "token": "TOKEN-SECRET",
            "secret": "SECRET",
            "password": "PASSWORD",
            "credential": "CREDENTIAL",
        }
    )
    assert mapping["key"] == "order_status"
    assert mapping["sig"] == "business-signature-label"
    for sensitive in (
        "api_key",
        "signature",
        "access_token",
        "pin",
        "token",
        "secret",
        "password",
        "credential",
    ):
        assert mapping[sensitive] == MASK, sensitive

    nested = mask_nested(
        {
            "body_template": {
                "key": "biz-key",
                "sig": "biz-sig",
                "nested": {"api_key": "NESTED-KEY", "key": "inner-key"},
            }
        }
    )
    body = nested["body_template"]
    assert body["key"] == "biz-key" and body["sig"] == "biz-sig"
    assert body["nested"]["api_key"] == MASK
    assert body["nested"]["key"] == "inner-key"

    pre_hook = mask_pre_hook(
        {
            "headers": {"key": "header-key", "X-API-Key": "HDR-SECRET"},
            "body": {"key": "body-key", "sig": "body-sig", "password": "PW"},
        }
    )
    assert pre_hook["headers"]["key"] == "header-key"
    assert pre_hook["headers"]["X-API-Key"] == MASK
    assert pre_hook["body"]["key"] == "body-key"
    assert pre_hook["body"]["sig"] == "body-sig"
    assert pre_hook["body"]["password"] == MASK

    # URL/path scanning still recognizes short credential keys key/sig.
    masked_url = mask_url_credentials("/chat?key=URLSECRET&sig=SIGSECRET")
    assert "URLSECRET" not in masked_url and "SIGSECRET" not in masked_url
    assert "%2A%2A%2A" in masked_url


# --------------------------------------------------------------------------- #
# A3-02: auth header redaction covers Digest / AWS4 / Negotiate multi-parameter values
# --------------------------------------------------------------------------- #
def test_a3_02_auth_header_redaction_covers_digest_aws4_negotiate() -> None:
    digest = (
        'Authorization: Digest username="Mufasa", realm="test", '
        'nonce="abc", response="SECRETRESP"\nGET /ok HTTP/1.1'
    )
    redacted_digest = _redact_text(digest)
    assert "SECRETRESP" not in redacted_digest
    assert "Mufasa" not in redacted_digest
    assert redacted_digest.startswith("Authorization: Digest ***")
    assert "\nGET /ok HTTP/1.1" in redacted_digest

    aws4 = (
        "Proxy-Authorization: AWS4-HMAC-SHA256 "
        "Credential=AKIAEXAMPLE/20260101/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;x-amz-date, Signature=SECRETSIG"
    )
    redacted_aws4 = _redact_text(aws4)
    for secret in ("AKIAEXAMPLE", "SECRETSIG", "SignedHeaders"):
        assert secret not in redacted_aws4
    assert redacted_aws4.startswith("Proxy-Authorization: AWS4-HMAC-SHA256 ***")

    negotiate = "Authorization: Negotiate YIIFb3NlY3JldA=="
    redacted_negotiate = _redact_text(negotiate)
    assert "YIIFb3NlY3JldA==" not in redacted_negotiate
    assert redacted_negotiate == "Authorization: Negotiate ***"

    json_auth = '{"authorization": "Bearer JSONSECRET", "x": 1}'
    redacted_json = _redact_text(json_auth)
    assert "JSONSECRET" not in redacted_json
    parsed = json.loads(redacted_json)
    assert parsed["authorization"] == "Bearer ***"
    assert parsed["x"] == 1


# --------------------------------------------------------------------------- #
# A3-03: path encoded assignment redaction aligned with path guard
# --------------------------------------------------------------------------- #
def test_a3_03_path_encoded_assignment_redaction() -> None:
    from agent_eval.api.v1.environments import _has_path_credentials

    for raw in (
        "/chat%3Dkey=SECRET",
        "/chat%3Daccess_token%3DSECRET",
        "/chat=key=SECRET",
        "https://h/chat%3Dkey=SECRET",
        "/chat%3Bsig=SECRET",
    ):
        assert _has_path_credentials(raw) is True, raw
        assert has_url_credentials(raw) is True, raw
        masked = mask_url_credentials(raw)
        assert "SECRET" not in masked, (raw, masked)
        assert "%2A%2A%2A" in masked, (raw, masked)
        redacted = _redact_text(f"GET {raw} HTTP/1.1")
        assert "SECRET" not in redacted, (raw, redacted)
        assert "%2A%2A%2A" in redacted, (raw, redacted)

    for benign in ("/chat%3Dpage=1", "/chat;page=1", "/chat?page=1"):
        assert _has_path_credentials(benign) is False, benign
        assert has_url_credentials(benign) is False, benign
        assert mask_url_credentials(benign) == benign, benign


# --------------------------------------------------------------------------- #
# A1-06: unified FOR UPDATE lock ordering
# --------------------------------------------------------------------------- #
class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, stmt: Any) -> None:
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))


async def test_a1_06_lock_helpers_emit_ordered_for_update_sql() -> None:
    session = _RecordingSession()
    await onboarding_service.lock_user_rows_for_update(session, 9, 2)
    await onboarding_service.lock_domain_row_for_update(session, 5)
    await onboarding_service.lock_project_row_for_update(session, 3)
    await auth_service._lock_user_rows_for_update(
        session, [8, 1], include_active_admins=True
    )
    sqls = session.statements
    assert len(sqls) == 4
    assert "ORDER BY sys_user.id ASC" in sqls[0] and "FOR UPDATE" in sqls[0]
    assert "FROM agent_domain" in sqls[1] and "FOR UPDATE" in sqls[1]
    assert "ORDER BY agent_domain.id ASC" in sqls[1]
    assert "FROM project" in sqls[2] and "FOR UPDATE" in sqls[2]
    assert "ORDER BY project.id ASC" in sqls[2]
    assert "ORDER BY sys_user.id ASC" in sqls[3] and "FOR UPDATE" in sqls[3]
    assert "sys_user.status" in sqls[3]


# --------------------------------------------------------------------------- #
# A1-07: export preflight allows soft-deleted cases (consistent with real export)
# --------------------------------------------------------------------------- #
async def test_a1_07_export_preflight_allows_soft_deleted_case_with_permissions() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    case_id: int | None = None
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            dev_id = int(dev.id)
            trashed = CaseModel(
                project_id=dev_id,
                code=f"WP01-DEL-{sfx}",
                name=f"soft-deleted {sfx}",
                case_type="SINGLE",
                query="q",
                status="DISABLED",
                deleted_at=db_now(),
                deleted_from_status="ACTIVE",
                lineage_key=uuid.uuid4().hex,
            )
            db.add(trashed)
            await db.flush()
            case_id = int(trashed.id)
            viewer = await _make_user(
                db,
                f"wp01_viewer_{sfx}",
                project_memberships=(("ask-bill-dev", "PROJECT_VIEWER"),),
            )
            user_ids.append(int(viewer.id))
            await db.commit()

        assert case_id is not None
        async with _client() as client:
            admin = await _admin_headers(client)
            ok = await client.get(
                "/auth/export-preflight",
                headers={**admin, "X-Project-Id": str(dev_id)},
                params={"target": "case_executions", "target_id": case_id},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json() == {
                "ok": True,
                "target": "case_executions",
                "target_id": case_id,
            }

            # Permission constraint preserved: PROJECT_VIEWER lacks export permission.
            _, viewer_headers = await _login(client, f"wp01_viewer_{sfx}")
            denied = await client.get(
                "/auth/export-preflight",
                headers={**viewer_headers, "X-Project-Id": str(dev_id)},
                params={"target": "case_executions", "target_id": case_id},
            )
            assert denied.status_code == 403, denied.text
    finally:
        async with open_bypass_session() as db:
            if case_id is not None:
                await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
            if user_ids:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
                )
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()
        await _purge_audits_after(max_audit)
