"""R1-WP04 回归：通知目录默认策略（R1-A37）、显式订阅接管（R1-D08）
与通道脱敏编辑契约（R1-D10）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select
from test_notification_subscriptions import (
    PASSWORD,
    _cleanup,
    _delivery_kinds,
    _make_user,
    _project,
)

from agent_eval.core.crypto import decrypt_value
from agent_eval.db.session import open_bypass_session
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationSubscription,
)
from agent_eval.models.workspace import Project
from agent_eval.services.auth.seed import sync_auth_seed
from agent_eval.services.notifications.catalog import (
    CATEGORY_APPROVAL,
    all_event_defs,
    event_catalog,
)
from agent_eval.services.notifications.emitter import emit_notification_event

pytestmark = pytest.mark.postgres_rls


def test_a37_catalog_event_defaults_and_docs_counts() -> None:
    defs = all_event_defs()
    assert len(defs) == 25
    assert sum(1 for item in defs if item.category == CATEGORY_APPROVAL) == 14
    items = {item["event_type"]: item for item in event_catalog()}
    assert items["quality.pass_rate_drop"]["default_inbox"] is False
    assert items["quality.pass_rate_drop"]["default_websocket"] is False
    for event_type in (
        "task.completed",
        "approval.approved",
        "approval.stale",
        "asset.domain_created",
        "prompt.publish_domain",
    ):
        assert items[event_type]["default_inbox"] is True
        assert items[event_type]["default_websocket"] is True

    repo_root = Path(__file__).resolve().parents[2]
    doc = (
        repo_root
        / "docs"
        / "architecture"
        / "06-notifications-and-mcp-integration.md"
    ).read_text(encoding="utf-8")
    assert "25 个规范事件" in doc
    assert "25 规范事件" in doc
    assert "| **`APPROVAL`** | 14 |" in doc
    assert "approval.stale" in doc
    assert "24 个规范事件" not in doc
    assert "24 规范事件" not in doc
    for rel in ("README.md", "docs/README.md"):
        text = (repo_root / rel).read_text(encoding="utf-8")
        assert "25 规范事件" in text
        assert "24 规范事件" not in text


@pytest.mark.asyncio
async def test_d08_explicit_subscription_takeover_and_event_defaults() -> None:
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        project = await _project(db)
        other_project_id = await db.scalar(
            select(Project.id).where(Project.code != project.code).limit(1)
        )
        assert other_project_id is not None
        user_default = await _make_user(db)
        user_own = await _make_user(db)
        user_proj_other = await _make_user(db)
        user_quality = await _make_user(db)
        # 显式订阅接管：OWN_ONLY 行只覆盖本人可见范围；PROJECT 行仅覆盖指定项目。
        db.add(
            NotificationSubscription(
                user_id=user_own.id,
                target_kind="INBOX",
                event_type="task.failed",
                enabled=True,
                scope_type="OWN_ONLY",
            )
        )
        db.add(
            NotificationSubscription(
                user_id=user_proj_other.id,
                target_kind="INBOX",
                event_type="task.failed",
                enabled=True,
                scope_type="PROJECT",
                project_id=int(other_project_id),
            )
        )
        # 显式阈值订阅：仅通过率低于 85 时告警。
        db.add(
            NotificationSubscription(
                user_id=user_quality.id,
                target_kind="INBOX",
                event_type="quality.pass_rate_drop",
                enabled=True,
                scope_type="ALL_ACCESSIBLE",
                condition_config={"pass_rate_below": 85},
            )
        )
        await db.commit()
        pid = int(project.id)
        uid_default = int(user_default.id)
        uid_own = int(user_own.id)
        uid_proj_other = int(user_proj_other.id)
        uid_quality = int(user_quality.id)
    event_ids: list[int] = []
    try:
        # 1) 无任何显式行：默认 INBOX+WS；OWN_ONLY / 其它项目作用域不匹配时零投递、不回退默认。
        event1 = await emit_notification_event(
            "task.failed",
            project_id=pid,
            owner_user_id=uid_default,
            payload={"pass_rate": 50.0, "failed_count": 3, "total_cases": 6},
        )
        assert event1 is not None
        event_ids.append(event1)
        assert await _delivery_kinds(uid_default, event1) == {"INBOX", "WEBSOCKET"}
        assert await _delivery_kinds(uid_own, event1) == set()
        assert await _delivery_kinds(uid_proj_other, event1) == set()
        # user_quality 的显式行属于其它事件编码，对 task.failed 仍是零显式行 -> 默认开启。
        assert await _delivery_kinds(uid_quality, event1) == {"INBOX", "WEBSOCKET"}

        # 2) OWN_ONLY 命中本人事件：只按显式 INBOX 行投递，未显式配置的 WS 不回退默认。
        event2 = await emit_notification_event(
            "task.failed", project_id=pid, owner_user_id=uid_own
        )
        assert event2 is not None
        event_ids.append(event2)
        assert await _delivery_kinds(uid_own, event2) == {"INBOX"}
        assert await _delivery_kinds(uid_default, event2) == {"INBOX", "WEBSOCKET"}

        # 3) quality.pass_rate_drop 默认全关：无显式订阅行的用户不被打扰。
        event3 = await emit_notification_event(
            "quality.pass_rate_drop",
            project_id=pid,
            owner_user_id=uid_default,
            payload={"pass_rate": 50.0, "failed_count": 3, "total_cases": 6},
        )
        assert event3 is not None
        event_ids.append(event3)
        assert await _delivery_kinds(uid_default, event3) == set()
        assert await _delivery_kinds(uid_own, event3) == set()

        # 4) 显式阈值订阅：95 不投递、80 投递。
        event4 = await emit_notification_event(
            "quality.pass_rate_drop",
            project_id=pid,
            owner_user_id=uid_default,
            payload={"pass_rate": 95.0, "failed_count": 1, "total_cases": 20},
        )
        assert event4 is not None
        event_ids.append(event4)
        assert await _delivery_kinds(uid_quality, event4) == set()
        event5 = await emit_notification_event(
            "quality.pass_rate_drop",
            project_id=pid,
            owner_user_id=uid_default,
            payload={"pass_rate": 80.0, "failed_count": 4, "total_cases": 20},
        )
        assert event5 is not None
        event_ids.append(event5)
        assert await _delivery_kinds(uid_quality, event5) == {"INBOX"}
    finally:
        await _cleanup(
            [uid_default, uid_own, uid_proj_other, uid_quality], event_ids
        )


@pytest.mark.asyncio
async def test_d10_channel_patch_masked_url_and_header_contract(monkeypatch) -> None:
    import agent_eval.api.v1.notifications as notifications_api
    from agent_eval.main import app

    async def _allow_url(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(notifications_api, "assert_url_allowed", _allow_url)

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        user = await _make_user(db)
        await db.commit()
        uid, username = int(user.id), user.username

    channel_id: int | None = None
    original_url = "https://example.com/hook?access_token=URLSECRET&region=cn"
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login", json={"username": username, "password": PASSWORD}
                )
                assert login.status_code == 200, login.text
                headers = {
                    "Authorization": f"Bearer {login.json()['access_token']}"
                }
                created = await client.post(
                    "/notifications/channels",
                    headers=headers,
                    json={
                        "name": "R1D10 通道",
                        "channel_type": "GENERIC_WEBHOOK",
                        "is_active": True,
                        "config": {
                            "url": original_url,
                            "headers": {
                                "Authorization": "Bearer HDRSECRET",
                                "X-Keep": "old-keep",
                                "X-Delete": "to-delete",
                            },
                            "signing_secret": "SIGN-SECRET",
                        },
                    },
                )
                assert created.status_code == 201, created.text
                channel_id = int(created.json()["id"])
                masked = created.json()["config"]
                assert "URLSECRET" not in masked["url"]
                assert "***" in masked["url"]
                assert masked["headers"]["Authorization"] == "***"

                async with open_bypass_session() as db:
                    stored_before = await db.get(NotificationChannel, channel_id)
                    assert stored_before is not None
                    old_url_cipher = stored_before.config_json["url_encrypted"]
                    old_auth_cipher = stored_before.config_json["headers"][
                        "Authorization_encrypted"
                    ]

                updated = await client.patch(
                    f"/notifications/channels/{channel_id}",
                    headers=headers,
                    json={
                        "config": {
                            "url": masked["url"],
                            "headers": {
                                "Authorization": "***",
                                "X-Keep": "new-keep",
                                "X-New": "added",
                            },
                        }
                    },
                )
                assert updated.status_code == 200, updated.text
                new_config = updated.json()["config"]
                assert new_config["headers"]["Authorization"] == "***"
                assert new_config["headers"]["X-Keep"] == "new-keep"
                assert new_config["headers"]["X-New"] == "added"
                assert "X-Delete" not in new_config["headers"]
                assert new_config["signing_secret"] == "***"

                async with open_bypass_session() as db:
                    stored = await db.get(NotificationChannel, channel_id)
                    assert stored is not None
                    cfg = stored.config_json
                    # 与当前脱敏回显完全一致的 URL 保留原存储 URL 与原密文。
                    assert cfg["url_encrypted"] == old_url_cipher
                    assert decrypt_value(cfg["url_encrypted"]) == original_url
                    # 值为 *** 的 header 保留原密文；删除的 key 真实删除。
                    assert cfg["headers"]["Authorization_encrypted"] == old_auth_cipher
                    assert (
                        decrypt_value(cfg["headers"]["Authorization_encrypted"])
                        == "Bearer HDRSECRET"
                    )
                    assert cfg["headers"]["X-Keep"] == "new-keep"
                    assert cfg["headers"]["X-New"] == "added"
                    assert "X-Delete" not in cfg["headers"]
                    assert "X-Delete_encrypted" not in cfg["headers"]
                    assert (
                        decrypt_value(cfg["signing_secret_encrypted"])
                        == "SIGN-SECRET"
                    )

                bad_url = masked["url"].replace("example.com", "evil.example.com")
                rejected = await client.patch(
                    f"/notifications/channels/{channel_id}",
                    headers=headers,
                    json={"config": {"url": bad_url}},
                )
                assert rejected.status_code == 422, rejected.text
                assert rejected.json()["detail"] == (
                    "含脱敏占位符的 URL 不支持局部修改，请重新输入完整 URL 或保持原值不变"
                )
                async with open_bypass_session() as db:
                    stored = await db.get(NotificationChannel, channel_id)
                    assert stored is not None
                    assert decrypt_value(stored.config_json["url_encrypted"]) == original_url

                new_url = "https://example.com/v2?access_token=NEWSECRET&region=cn"
                replaced = await client.patch(
                    f"/notifications/channels/{channel_id}",
                    headers=headers,
                    json={"config": {"url": new_url}},
                )
                assert replaced.status_code == 200, replaced.text
                async with open_bypass_session() as db:
                    stored = await db.get(NotificationChannel, channel_id)
                    assert stored is not None
                    assert decrypt_value(stored.config_json["url_encrypted"]) == new_url
                    assert "NEWSECRET" not in str(stored.config_json)
                    # 字典配置删除语义持续生效，未提交的 headers 保持不变。
                    assert "X-Delete" not in stored.config_json["headers"]
                    assert stored.config_json["headers"]["X-New"] == "added"
    finally:
        if channel_id is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(NotificationChannel).where(
                        NotificationChannel.id == channel_id
                    )
                )
                await db.commit()
        await _cleanup([uid], [])
