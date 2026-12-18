"""Final dual-audit closure regression tests (Domain 1: auth / RBAC / approvals / notifications / redaction / locks)."""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import timedelta
from types import SimpleNamespace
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
from agent_eval.api.v1 import telemetry_providers as telemetry_providers_api
from agent_eval.api.v1.workspaces import MemberUpdate, update_member
from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.crypto import decrypt_value
from agent_eval.core.exceptions import ConflictError
from agent_eval.core.logging import _redact_text
from agent_eval.core.permissions import ALL_PERMISSION_CODES, DOMAIN_PERMISSION_CODES
from agent_eval.core.project_scope import (
    compute_domain_permissions,
    is_token_project_allowed,
)
from agent_eval.core.secret_masker import (
    MASK,
    has_url_credentials,
    is_sensitive_credential_key,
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
from agent_eval.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services import asset_collaboration as asset_collab_service
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers.base import (
    canonical_hash,
    is_secret_key,
    redact_payload,
)
from agent_eval.services.auth import service as auth_service
from agent_eval.services.capability.placeholders import redact_secrets
from agent_eval.services.notifications import get_notification_channel
from agent_eval.services.notifications.pat_scope import pat_notification_project_ids
from agent_eval.services.telemetry.secret_scope import collect_sensitive_literals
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


# --------------------------------------------------------------------------- #
# BASE-01 / R1-01 / R1-02 / R1-03 / R1-04 / R2-01 / R2-03 终审复核回归
# --------------------------------------------------------------------------- #
async def _admin_actor() -> CurrentUser:
    async with open_bypass_session() as db:
        row = (
            await db.execute(
                select(SysUser.id, SysUser.username).where(
                    SysUser.username == settings.admin_username
                )
            )
        ).one()
    return CurrentUser(
        id=int(row[0]),
        username=str(row[1]),
        display_name="管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        is_admin=True,
    )


def test_r1_02_r1_03_credential_mask_split_and_structured_call_sites() -> None:
    for key in (
        "api_key",
        "signature",
        "access_token",
        "pin",
        "token",
        "secret",
        "password",
        "credential",
        "ticket",
        "sessionKey",
        "accessKey",
    ):
        assert is_sensitive_credential_key(key) is True, key
    for key in ("key", "sig", "email", "phone", "mobile", "password_masked"):
        assert is_sensitive_credential_key(key) is False, key
    assert is_sensitive_object_key("email") is True
    assert is_sensitive_object_key("phone") is True
    assert is_sensitive_object_key("mobile") is True
    assert is_sensitive_object_key("key") is False
    assert is_sensitive_object_key("sig") is False
    assert is_sensitive_object_key("password_masked") is False
    assert is_sensitive_object_key("signature") is True

    payload = {
        "key": "order_status",
        "sig": "business-sig",
        "email": "ops@example.com",
        "phone": "13800000000",
        "app_secret": "APP-SECRET",
        "api_key": "API-SECRET",
        "password": "PASSWORD",
    }
    mapped = mask_mapping(payload)
    assert mapped["key"] == "order_status"
    assert mapped["sig"] == "business-sig"
    assert mapped["email"] == "ops@example.com"
    assert mapped["phone"] == "13800000000"
    assert mapped["app_secret"] == MASK
    assert mapped["api_key"] == MASK
    assert mapped["password"] == MASK

    nested = mask_nested(
        {
            "body_template": {
                "key": "order_status",
                "sig": "business-sig",
                "email": "ops@example.com",
                "phone": "13800000000",
                "app_secret": "APP-SECRET",
            }
        }
    )
    body = nested["body_template"]
    assert body["key"] == "order_status" and body["sig"] == "business-sig"
    assert body["email"] == "ops@example.com" and body["phone"] == "13800000000"
    assert body["app_secret"] == MASK

    hook = mask_pre_hook(
        {
            "headers": {"key": "h-key", "Authorization": "Bearer S"},
            "body": {
                "key": "body-key",
                "sig": "body-sig",
                "email": "ops@example.com",
                "phone": "13800000000",
                "password": "PW",
            },
        }
    )
    assert hook["headers"]["key"] == "h-key"
    assert hook["headers"]["Authorization"] == MASK
    assert hook["body"]["key"] == "body-key" and hook["body"]["sig"] == "body-sig"
    assert hook["body"]["email"] == "ops@example.com"
    assert hook["body"]["phone"] == "13800000000"
    assert hook["body"]["password"] == MASK

    literals: set[str] = set()
    collect_sensitive_literals(
        {
            "body_template": {
                "key": "order_status",
                "email": "ops@example.com",
                "phone": "13800000000",
                "app_secret": "LITERAL-SECRET",
            }
        },
        literals,
    )
    assert "LITERAL-SECRET" in literals
    assert "order_status" not in literals
    assert "ops@example.com" not in literals
    assert "13800000000" not in literals
    redacted = redact_secrets(
        {"text": "order_status is fine; secret=LITERAL-SECRET"},
        literals,
    )
    assert "order_status" in redacted["text"]
    assert "LITERAL-SECRET" not in redacted["text"]

    encrypted = telemetry_providers_api._encrypt_auth_config(
        {
            "key": "order_status",
            "sig": "business-sig",
            "email": "ops@example.com",
            "api_key": "API-SECRET",
            "password": "PASSWORD",
            "headers": {"key": "nested-key", "token": "TOKEN-SECRET"},
        }
    )
    assert encrypted["key"] == "order_status"
    assert encrypted["sig"] == "business-sig"
    assert encrypted["email"] == "ops@example.com"
    assert "api_key_encrypted" in encrypted and "api_key" not in encrypted
    assert "password_encrypted" in encrypted and "password" not in encrypted
    assert encrypted["headers"]["key"] == "nested-key"
    assert "token_encrypted" in encrypted["headers"]
    masked = telemetry_providers_api._mask_auth_config(encrypted)
    assert masked["key"] == "order_status" and masked["sig"] == "business-sig"
    assert masked["email"] == "ops@example.com"
    assert masked["api_key_encrypted"] == MASK
    assert masked["password_encrypted"] == MASK
    assert masked["headers"]["key"] == "nested-key"
    assert masked["headers"]["token_encrypted"] == MASK

    encrypted_tree = asset_collab_service._encrypt_auth_tree(
        {
            "key": "order_status",
            "sig": "business-sig",
            "email": "ops@example.com",
            "api_key": "API-SECRET",
            "password": "PASSWORD",
        }
    )
    assert encrypted_tree["key"] == "order_status"
    assert encrypted_tree["sig"] == "business-sig"
    assert encrypted_tree["email"] == "ops@example.com"
    assert "api_key_encrypted" in encrypted_tree
    assert "password_encrypted" in encrypted_tree
    assert "API-SECRET" not in str(encrypted_tree)

    model_data: dict[str, Any] = {
        "extra_params": {
            "key": "order_status",
            "sig": "business-sig",
            "email": "ops@example.com",
            "phone": "13800000000",
            "api_key": "API-SECRET",
            "password": "PASSWORD",
        }
    }
    asset_collab_service._apply_secret_strip(
        model_data, asset_collab_service.MODEL_SPEC
    )
    extra = model_data["extra_params"]
    assert extra["key"] == "order_status" and extra["sig"] == "business-sig"
    assert extra["email"] == "ops@example.com" and extra["phone"] == "13800000000"
    assert extra["api_key"] == MASK and extra["password"] == MASK


def test_observation14_url_multi_fragment_and_malformed_fallback_consistent() -> None:
    valid_multi = [
        "https://h/p#a=1#sig=SECRET",
        "https://h/p#a=1#token=SECRET",
        "https://h/p#a=1%23sig=SECRET",
    ]
    for url in valid_multi:
        assert has_url_credentials(url) is True, url
        masked = mask_url_credentials(url)
        assert "SECRET" not in masked, (url, masked)
        assert MASK in masked or "%2A%2A%2A" in masked, (url, masked)

    malformed = "http://[bad/chat?key=SECRET&page=1"
    assert has_url_credentials(malformed) is True
    masked_malformed = mask_url_credentials(malformed)
    assert "SECRET" not in masked_malformed
    assert "page=1" in masked_malformed
    assert MASK in masked_malformed or "%2A%2A%2A" in masked_malformed


async def test_r1_01_domain_roles_response_minimized_without_user_read() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    token_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            bill = await _domain(db, "ask-bill")
            viewer_role = await _role(db, "DOMAIN_VIEWER")
            target = await _make_user(db, f"wp01_r101_{sfx}")
            target.email = f"target-{sfx}@example.com"
            target.phone = f"1380000{sfx[:4]}"
            member_role = await _role(db, "PROJECT_VIEWER")
            db.add(
                ProjectMember(
                    project_id=int(dev.id),
                    user_id=int(target.id),
                    role_id=int(member_role.id),
                )
            )
            await db.commit()
            target_id = int(target.id)
            user_ids.append(target_id)
            domain_id = int(bill.id)
            viewer_id = int(viewer_role.id)
            target_email = target.email
            target_phone = target.phone

        async with _client() as client:
            admin = await _admin_headers(client)
            minted_manage = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": f"wp01-r101-manage-{sfx}",
                    "scopes": ["domain:manage"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert minted_manage.status_code == 201, minted_manage.text
            token_ids.append(int(minted_manage.json()["id"]))
            manage_headers = {
                "Authorization": f"Bearer {minted_manage.json()['token']}"
            }

            forbidden = await client.get(f"/users/{target_id}", headers=manage_headers)
            assert forbidden.status_code == 403, forbidden.text

            minimized = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=manage_headers,
                json={
                    "assignments": [
                        {"domain_id": domain_id, "role_id": viewer_id}
                    ]
                },
            )
            assert minimized.status_code == 200, minimized.text
            body = minimized.json()
            assert body["id"] == target_id
            assert body["username"] == f"wp01_r101_{sfx}"
            assert body["status"] == "ACTIVE"
            assert body["email"] is None and body["phone"] is None
            assert body["roles"] == []
            assert body["projects"] == [] and body["project_count"] == 0
            assert body["domain_count"] == 1 and len(body["domains"]) == 1
            assert target_email not in minimized.text
            assert target_phone not in minimized.text

            minted_full = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": f"wp01-r101-full-{sfx}",
                    "scopes": ["domain:manage", "user:read"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert minted_full.status_code == 201, minted_full.text
            token_ids.append(int(minted_full.json()["id"]))
            full_headers = {
                "Authorization": f"Bearer {minted_full.json()['token']}"
            }
            full = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=full_headers,
                json={
                    "assignments": [
                        {"domain_id": domain_id, "role_id": viewer_id}
                    ]
                },
            )
            assert full.status_code == 200, full.text
            full_body = full.json()
            assert full_body["email"] == target_email
            assert full_body["phone"] == target_phone
            assert full_body["roles"]
            assert full_body["project_count"] == 1 and len(full_body["projects"]) == 1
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


async def test_r1_04_approval_prelocks_targets_before_locking_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ApprovalService()
    row = SimpleNamespace(
        kind="JOIN_PROJECT",
        requested_by_id=7,
        target_domain_id=5,
        target_project_id=3,
        resource_id=None,
        category="ACCESS",
    )
    session = _RecordingSession()
    await service._prelock_approval_membership_targets(session, row)  # type: ignore[arg-type]
    sqls = session.statements
    assert len(sqls) == 3
    assert "FROM sys_user" in sqls[0] and "ORDER BY sys_user.id ASC" in sqls[0]
    assert "FOR UPDATE" in sqls[0]
    assert "FROM agent_domain" in sqls[1] and "FOR UPDATE" in sqls[1]
    assert "FROM project" in sqls[2] and "FOR UPDATE" in sqls[2]

    calls: list[tuple[str, bool] | tuple[str]] = []

    async def _fake_load(
        db: Any, approval_id: int, *, for_update: bool = False
    ) -> Any:
        calls.append(("load", for_update))
        if for_update:
            raise RuntimeError("lock-approval")
        return row

    async def _fake_prelock(db: Any, approval: Any) -> None:
        calls.append(("prelock",))

    monkeypatch.setattr(service, "_load", _fake_load)
    monkeypatch.setattr(
        service, "_prelock_approval_membership_targets", _fake_prelock
    )
    with pytest.raises(RuntimeError, match="lock-approval"):
        await service.approve(1, user=_pat_user(), db=SimpleNamespace())  # type: ignore[arg-type]
    assert calls == [("load", False), ("prelock",), ("load", True)]


async def test_r2_01_member_downgrade_flushes_and_syncs_tokens() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    token_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            dev_id, qa_id = int(dev.id), int(qa.id)
            user = await _make_user(
                db,
                f"wp01_r201_{sfx}",
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_RUNNER"),
                    ("ask-bill-qa", "PROJECT_RUNNER"),
                ),
            )
            user_id = int(user.id)
            user_ids.append(user_id)
            dev_member_id = (
                await db.execute(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == dev_id,
                        ProjectMember.user_id == user_id,
                    )
                )
            ).scalar_one()
            tokens = []
            for label, scope_type, project_id, allowed in (
                ("dev", "PROJECT", dev_id, None),
                ("qa", "PROJECT", qa_id, None),
                ("user", "USER", None, [dev_id, qa_id]),
            ):
                raw = "ae_pat_" + secrets.token_urlsafe(24)
                token = SysApiToken(
                    user_id=user_id,
                    project_id=project_id,
                    name=f"wp01-r201-{label}-{sfx}",
                    token_prefix=raw[:16],
                    token_hash=hash_api_token(raw),
                    scopes=["task:read"],
                    scope_type=scope_type,
                    allowed_project_ids=allowed,
                    expires_at=db_now() + timedelta(days=1),
                )
                db.add(token)
                tokens.append(token)
            await db.flush()
            token_ids.extend(int(item.id) for item in tokens)
            dev_token_id, qa_token_id, user_token_id = token_ids
            await db.commit()

        async with _client() as client:
            admin = await _admin_headers(client)
            resp = await client.patch(
                f"/workspaces/projects/{dev_id}/members/{dev_member_id}",
                headers=admin,
                json={"role_code": "PROJECT_VIEWER"},
            )
            assert resp.status_code == 200, resp.text

        async with open_bypass_session() as db:
            dev_token = await db.get(SysApiToken, dev_token_id)
            qa_token = await db.get(SysApiToken, qa_token_id)
            user_token = await db.get(SysApiToken, user_token_id)
            assert dev_token is not None and dev_token.revoked_at is not None
            assert qa_token is not None and qa_token.revoked_at is None
            assert user_token is not None and user_token.revoked_at is None
            assert list(user_token.allowed_project_ids or []) == [qa_id]
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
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


async def test_r2_01_custom_role_disabled_flushes_and_revokes_tokens() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    token_ids: list[int] = []
    role_id: int | None = None
    try:
        admin = await _admin_actor()
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            dev_id = int(dev.id)
            perm_ids = (
                await db.execute(
                    select(SysPermission.id).where(
                        SysPermission.code.in_(["project:read", "project:tokens:self"])
                    )
                )
            ).scalars().all()
            assert len(perm_ids) == 2
            role = SysRole(
                code=f"WP01_R201_CUSTOM_{sfx.upper()}",
                name=f"R2-01 自定义角色 {sfx}",
                is_system=False,
                status="ACTIVE",
                scope="PROJECT",
            )
            db.add(role)
            await db.flush()
            role_id = int(role.id)
            for permission_id in perm_ids:
                await db.execute(
                    sys_role_permission.insert().values(
                        role_id=role_id, permission_id=int(permission_id)
                    )
                )
            user = await _make_user(db, f"wp01_r201_role_{sfx}")
            user_id = int(user.id)
            user_ids.append(user_id)
            db.add(
                ProjectMember(
                    project_id=dev_id, user_id=user_id, role_id=role_id
                )
            )
            tokens = []
            raw_project = "ae_pat_" + secrets.token_urlsafe(24)
            tokens.append(
                SysApiToken(
                    user_id=user_id,
                    project_id=dev_id,
                    name=f"wp01-r201-role-proj-{sfx}",
                    token_prefix=raw_project[:16],
                    token_hash=hash_api_token(raw_project),
                    scopes=["task:read"],
                    scope_type="PROJECT",
                    expires_at=db_now() + timedelta(days=1),
                )
            )
            raw_user = "ae_pat_" + secrets.token_urlsafe(24)
            tokens.append(
                SysApiToken(
                    user_id=user_id,
                    project_id=None,
                    name=f"wp01-r201-role-user-{sfx}",
                    token_prefix=raw_user[:16],
                    token_hash=hash_api_token(raw_user),
                    scopes=["notification:read"],
                    scope_type="USER",
                    allowed_project_ids=[dev_id],
                    expires_at=db_now() + timedelta(days=1),
                )
            )
            db.add_all(tokens)
            await db.flush()
            token_ids.extend(int(item.id) for item in tokens)
            await db.commit()
            project_token_id, user_token_id = token_ids

        async with open_bypass_session() as db:
            await auth_service.update_role(
                db,
                role_id=int(role_id),
                name=None,
                description=None,
                data_scope=None,
                status="DISABLED",
                actor=admin,
            )

        async with open_bypass_session() as db:
            project_token = await db.get(SysApiToken, project_token_id)
            user_token = await db.get(SysApiToken, user_token_id)
            assert project_token is not None and project_token.revoked_at is not None
            assert user_token is not None and user_token.revoked_at is not None
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            if user_ids:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(DomainMember).where(DomainMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
                )
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            if role_id is not None:
                await db.execute(
                    delete(sys_role_permission).where(
                        sys_role_permission.c.role_id == role_id
                    )
                )
                await db.execute(delete(SysRole).where(SysRole.id == role_id))
            await db.commit()
        await _purge_audits_after(max_audit)


async def test_r2_03_member_reread_after_lock_prevents_last_owner_bypass() -> None:
    sfx = uuid.uuid4().hex[:6]
    global_actor = CurrentUser(
        id=1,
        username="global-domain-admin",
        display_name="全局令牌管理员",
        roles=frozenset(),
        permissions=frozenset({"project:members:manage"}),
        is_admin=True,
        is_pat=True,
        is_global_admin_token=True,
        token_scope_type="GLOBAL",
        token_scopes=frozenset({"project:members:manage", "domain:manage"}),
    )
    domain_id: int | None = None
    project_id: int | None = None
    user_id: int | None = None
    try:
        async with open_bypass_session() as db:
            domain = AgentDomain(
                code=f"wp01r203d{sfx}",
                name=f"R2-03 临时域 {sfx}",
                is_active=True,
            )
            db.add(domain)
            await db.flush()
            domain_id = int(domain.id)
            project = Project(
                domain_id=domain_id,
                code=f"wp01-r203-{sfx}",
                name=f"R2-03 临时项目 {sfx}",
                stage="DEV",
                is_active=True,
            )
            db.add(project)
            await db.flush()
            project_id = int(project.id)
            owner_role = await _role(db, "PROJECT_OWNER")
            runner_role = await _role(db, "PROJECT_RUNNER")
            user = await _make_user(db, f"wp01_r203_{sfx}")
            user_id = int(user.id)
            member = ProjectMember(
                project_id=project_id,
                user_id=user_id,
                role_id=int(runner_role.id),
            )
            db.add(member)
            await db.flush()
            member_id = int(member.id)
            owner_role_id = int(owner_role.id)
            await db.commit()

        async with open_bypass_session() as stale_db:
            stale = await stale_db.get(ProjectMember, member_id)
            assert stale is not None
            assert stale.role_id != owner_role_id
            async with open_bypass_session() as other_db:
                other = await other_db.get(ProjectMember, member_id)
                assert other is not None
                other.role_id = owner_role_id
                await other_db.commit()
            with pytest.raises(ConflictError, match="最后一位负责人"):
                await update_member(
                    project_id=project_id,
                    member_id=member_id,
                    payload=MemberUpdate(role_code="PROJECT_VIEWER"),
                    db=stale_db,
                    user=global_actor,
                )
            await stale_db.rollback()

        # Domain upsert: stale DOMAIN_VIEWER object concurrently promoted to sole DOMAIN_OWNER.
        async with open_bypass_session() as db:
            viewer_role = await _role(db, "DOMAIN_VIEWER")
            domain_owner_role = await _role(db, "DOMAIN_OWNER")
            member = DomainMember(
                domain_id=domain_id,
                user_id=user_id,
                role_id=int(viewer_role.id),
            )
            db.add(member)
            await db.flush()
            domain_member_id = int(member.id)
            viewer_role_id = int(viewer_role.id)
            domain_owner_role_id = int(domain_owner_role.id)
            await db.commit()

        async with open_bypass_session() as stale_db:
            stale_member = await stale_db.get(DomainMember, domain_member_id)
            assert stale_member is not None and stale_member.role_id == viewer_role_id
            async with open_bypass_session() as other_db:
                other = await other_db.get(DomainMember, domain_member_id)
                assert other is not None
                other.role_id = domain_owner_role_id
                await other_db.commit()
            with pytest.raises(ConflictError, match="最后一位负责人"):
                await onboarding_service.upsert_domain_member(
                    stale_db,
                    domain_id=domain_id,
                    user_id=user_id,
                    role_id=viewer_role_id,
                    actor=global_actor,
                )
            await stale_db.rollback()
    finally:
        async with open_bypass_session() as db:
            if project_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.project_id == project_id)
                )
                await db.execute(delete(Project).where(Project.id == project_id))
            if domain_id is not None:
                await db.execute(
                    delete(DomainMember).where(DomainMember.domain_id == domain_id)
                )
                await db.execute(
                    delete(AgentDomain).where(AgentDomain.id == domain_id)
                )
            if user_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(
                    delete(DomainMember).where(DomainMember.user_id == user_id)
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()
