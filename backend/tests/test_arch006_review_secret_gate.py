"""ARCH-006 审查 P0-1 回归：底座凭据回显门禁（create / update）。

仅持 ``environment:write``（无 ``environment:secret_read``）的项目成员以及任意
PAT，调用 ``POST/PUT /api/v1/telemetry-providers*`` 时响应体敏感字段必须全部为
``***``；只有确实具备 ``environment:secret_read`` 的成员才可看到明文。
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlalchemy import delete, select
from test_rbac_and_onboarding import (  # noqa: F401
    PASSWORD,
    _login,
    _make_user,
    _project,
    rbac_world,
)

from billing_qa.db.session import open_bypass_session
from billing_qa.main import app
from billing_qa.models.telemetry_provider import TelemetryProvider
from billing_qa.models.user import SysUser
from billing_qa.models.workspace import ProjectMember, SysApiToken

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]

_SECRET_TOKEN = "TELEMETRY-P0-SECRET-TOKEN-9f3a"
_SECRET_KEY = "-----BEGIN PRIVATE KEY-----\nP0-TELEMETRY-SECRET-KEY\n-----END PRIVATE KEY-----"


def _assert_no_plaintext(auth_config: dict | None) -> None:
    assert isinstance(auth_config, dict) and auth_config, auth_config
    raw = json.dumps(auth_config, ensure_ascii=False)
    assert _SECRET_TOKEN not in raw, raw
    assert "P0-TELEMETRY-SECRET-KEY" not in raw, raw
    assert "***" in raw
    for key, value in auth_config.items():
        if str(key).endswith("_encrypted"):
            assert value == "***", (key, value)


async def _purge(provider_ids: list[int], user_ids: list[int], token_ids: list[int]) -> None:
    async with open_bypass_session() as db:
        if token_ids:
            await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
        if provider_ids:
            await db.execute(
                delete(TelemetryProvider).where(TelemetryProvider.id.in_(provider_ids))
            )
        if user_ids:
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
            await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids)))
            await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


@pytest.mark.asyncio
async def test_p0_1_create_and_update_never_echo_secrets_without_secret_read(
    rbac_world: dict,  # noqa: F811
) -> None:
    sfx = uuid.uuid4().hex[:8]
    provider_ids: list[int] = []
    token_ids: list[int] = []
    owner_ids: list[int] = []
    async with open_bypass_session() as db:
        bill_dev = await _project(db, "ask-bill-dev")
        owner = await _make_user(
            db,
            f"p0_owner_{sfx}",
            project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
        )
        owner_ids.append(int(owner.id))
        await db.commit()
        bill_dev_id = int(bill_dev.id)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            # --- 1) 仅 environment:write 的项目 RUNNER：create 不回显 -----------------
            _, runner = await _login(client, rbac_world["runner"])
            runner_headers = {**runner, "X-Project-Id": str(bill_dev_id)}
            created = await client.post(
                "/telemetry-providers",
                headers=runner_headers,
                json={
                    "code": f"P0-GATE-{sfx}",
                    "name": "P0 Gate Provider",
                    "provider_type": "GENERIC_HTTP",
                    "scope": "STAGE",
                    "base_url": "http://127.0.0.1:9",
                    "auth_config": {
                        "token": _SECRET_TOKEN,
                        "headers": {"X-Env": "qa"},
                        "client_key": _SECRET_KEY,
                    },
                },
            )
            assert created.status_code == 201, created.text
            provider_id = int(created.json()["id"])
            provider_ids.append(provider_id)
            _assert_no_plaintext(created.json()["auth_config"])

            # --- 2) 同一成员 update（body 仅改 name）：仍不能回显 --------------------
            updated = await client.put(
                f"/telemetry-providers/{provider_id}",
                headers=runner_headers,
                json={"name": f"P0-GATE-renamed-{sfx}"},
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["name"] == f"P0-GATE-renamed-{sfx}"
            _assert_no_plaintext(updated.json()["auth_config"])

            # --- 3) 任意 PAT（即便含 environment:write）：PUT 也不得回显 ------------
            tok = await client.post(
                "/auth/tokens",
                headers=runner,
                json={
                    "name": f"p0-patl-{sfx}",
                    "scopes": ["environment:read", "environment:write"],
                    "scope_type": "PROJECT",
                    "project_id": bill_dev_id,
                },
            )
            assert tok.status_code == 201, tok.text
            token_ids.append(int(tok.json()["id"]))
            pat_headers = {
                "Authorization": f"Bearer {tok.json()['token']}",
                "X-Project-Id": str(bill_dev_id),
            }
            pat_updated = await client.put(
                f"/telemetry-providers/{provider_id}",
                headers=pat_headers,
                json={"name": f"P0-GATE-pat-{sfx}"},
            )
            assert pat_updated.status_code == 200, pat_updated.text
            _assert_no_plaintext(pat_updated.json()["auth_config"])

            # --- 4) 具备 environment:secret_read 的 OWNER：仍可看到明文（正向契约） --
            _, owner_headers_raw = await _login(client, f"p0_owner_{sfx}")
            owner_headers = {**owner_headers_raw, "X-Project-Id": str(bill_dev_id)}
            revealed = await client.put(
                f"/telemetry-providers/{provider_id}",
                headers=owner_headers,
                json={"name": f"P0-GATE-owner-{sfx}"},
            )
            assert revealed.status_code == 200, revealed.text
            owner_auth = revealed.json()["auth_config"]
            assert owner_auth.get("token") == _SECRET_TOKEN
            assert "P0-TELEMETRY-SECRET-KEY" in (owner_auth.get("client_key") or "")

            # --- 5) P2-08：无 secret_read 用户通过 *_encrypted 占位键传入新明文可轮换，且支持清空 ---
            rotated = await client.put(
                f"/telemetry-providers/{provider_id}",
                headers=runner_headers,
                json={"auth_config": {"token_encrypted": "ROTATED-TOKEN-77"}},
            )
            assert rotated.status_code == 200, rotated.text
            _assert_no_plaintext(rotated.json()["auth_config"])
            revealed_after_rotate = await client.get(
                f"/telemetry-providers/{provider_id}", headers=owner_headers
            )
            assert revealed_after_rotate.json()["auth_config"]["token"] == "ROTATED-TOKEN-77"

            cleared = await client.put(
                f"/telemetry-providers/{provider_id}",
                headers=runner_headers,
                json={"auth_config": {}},
            )
            assert cleared.status_code == 200
            assert cleared.json()["auth_config"] is None
        finally:
            await _purge(provider_ids, owner_ids, token_ids)

    # 物理清理后确认无残留
    async with open_bypass_session() as db:
        remaining = (
            await db.execute(
                select(TelemetryProvider.id).where(
                    TelemetryProvider.code == f"P0-GATE-{sfx}"
                )
            )
        ).scalars().all()
        assert remaining == []