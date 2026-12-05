"""ARCH-005 WP-03：多租户只读缓存、Epoch 失效与安全红线验收。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, text

from billing_qa.api.v1 import workspaces as workspaces_module
from billing_qa.core import asset_scope
from billing_qa.core.cache import read_cache
from billing_qa.core.config import settings
from billing_qa.core.context import CurrentUser
from billing_qa.core.control_store import control_store
from billing_qa.core.crypto import encrypt_value
from billing_qa.core.project_scope import resolve_project_for_user
from billing_qa.db.session import SessionLocal, open_bypass_session, set_test_default_project_id
from billing_qa.models.model_config import ModelConfig
from billing_qa.models.prompt_template import PromptTemplate
from billing_qa.models.user import SysRole, SysUser
from billing_qa.models.workspace import Project, ProjectMember

pytestmark = pytest.mark.asyncio

_SECRET_PLAINTEXT = "SUPER_SECRET_PLAINTEXT_ARCH005"


async def _clear_cache_keys() -> None:
    client = control_store._redis
    if client is None:
        return
    prefix = f"{settings.redis_key_prefix}cache:"
    try:
        async for key in client.scan_iter(match=f"{prefix}*", count=200):
            await client.delete(key)
    except Exception:
        # 故障注入测试的假客户端可能没有 scan_iter；忽略清理即可。
        return


@pytest.fixture(autouse=True)
async def _redis_cache_backend():
    await control_store.connect()
    if not control_store.using_redis:
        pytest.skip("本机 Redis/Valkey 不可用")
    read_cache.reset_stats()
    await _clear_cache_keys()
    try:
        yield
    finally:
        try:
            await _clear_cache_keys()
            await control_store.close()
        except Exception:
            pass


@pytest.fixture
async def projects() -> tuple[int, int, int]:
    """返回 (项目 A id, 项目 B id, 项目 A 所属域 id)。"""
    async with open_bypass_session() as db:
        project_a = (
            await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
        ).scalar_one()
        project_b = (
            await db.execute(select(Project).where(Project.code == "ask-cause-dev"))
        ).scalar_one()
        return int(project_a.id), int(project_b.id), int(project_a.domain_id)


@pytest.fixture
async def authz_users(projects: tuple[int, int, int]):
    project_a, project_b, _domain_id = projects
    token = uuid.uuid4().hex[:8]
    created_users: list[int] = []
    async with open_bypass_session() as db:
        role = (
            await db.execute(select(SysRole).where(SysRole.code == "PROJECT_VIEWER"))
        ).scalar_one()
        users: list[SysUser] = []
        for index, project_id in enumerate((project_a, project_b)):
            user = SysUser(
                username=f"cacheuser-{token}-{index}",
                username_lower=f"cacheuser-{token}-{index}",
                display_name=f"缓存用户 {index}",
                password_hash="x",
                status="ACTIVE",
            )
            db.add(user)
            await db.flush()
            db.add(
                ProjectMember(
                    project_id=project_id, user_id=int(user.id), role_id=int(role.id)
                )
            )
            users.append(user)
            created_users.append(int(user.id))
        await db.commit()
        result = [(int(user.id), user.username) for user in users]
    try:
        yield result
    finally:
        async with open_bypass_session() as db:
            if created_users:
                await db.execute(
                    delete(ProjectMember).where(
                        ProjectMember.user_id.in_(created_users)
                    )
                )
                await db.execute(
                    delete(SysUser).where(SysUser.id.in_(created_users))
                )
                await db.commit()


def _current_user(user_id: int, username: str) -> CurrentUser:
    return CurrentUser(
        id=user_id,
        username=username,
        display_name=username,
        roles=frozenset({"PROJECT_VIEWER"}),
        permissions=frozenset(),
        is_admin=False,
    )


async def test_read_cache_hit_epoch_invalidation_and_stats() -> None:
    calls = {"count": 0}

    async def loader() -> dict[str, int]:
        calls["count"] += 1
        return {"value": calls["count"]}

    epoch = await read_cache.get_epoch("stats_p", 424242)
    key = f"cache:test:p424242:v{epoch}:payload"
    assert await read_cache.get_or_load(key, loader, ttl=60) == {"value": 1}
    assert await read_cache.get_or_load(key, loader, ttl=60) == {"value": 1}
    assert calls["count"] == 1
    stats = read_cache.stats_snapshot()
    assert stats["hits"] >= 1 and stats["misses"] >= 1

    new_epoch = await read_cache.bump_epoch("stats_p", 424242)
    assert new_epoch == epoch + 1
    new_key = f"cache:test:p424242:v{new_epoch}:payload"
    assert await read_cache.get_or_load(new_key, loader, ttl=60) == {"value": 2}
    assert calls["count"] == 2


async def test_read_cache_fail_open_when_redis_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenRedis:
        async def get(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis down")

        async def set(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis down")

        async def incr(self, *_args: Any, **_kwargs: Any) -> int:
            raise ConnectionError("redis down")

    monkeypatch.setattr(control_store, "_redis", _BrokenRedis())
    monkeypatch.setattr(control_store, "_connected", True)
    calls = {"count": 0}

    async def loader() -> str:
        calls["count"] += 1
        return "pg-source"

    assert await read_cache.get_or_load("cache:test:p1:failopen", loader, ttl=60) == "pg-source"
    assert calls["count"] == 1
    assert read_cache.stats_snapshot()["errors"] >= 1


async def test_authz_cache_is_tenant_isolated_and_epoch_invalidated(
    monkeypatch: pytest.MonkeyPatch,
    projects: tuple[int, int, int],
    authz_users: list[tuple[int, str]],
) -> None:
    project_a, project_b, _domain_id = projects
    user_a_id, user_a_name = authz_users[0]
    user_a = _current_user(user_a_id, user_a_name)

    import billing_qa.core.project_scope as project_scope

    original = project_scope.compute_project_permissions
    calls = {"count": 0}

    async def counting(*args: Any, **kwargs: Any):
        calls["count"] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(project_scope, "compute_project_permissions", counting)

    try:
        set_test_default_project_id(project_a)
        async with SessionLocal() as db:
            first = await resolve_project_for_user(
                db, user_a, project_id_header=str(project_a)
            )
        assert first.project.id == project_a
        assert calls["count"] == 1
        # 第二次命中权限快照：不再穿透 PG 计算角色权限。
        async with SessionLocal() as db:
            second = await resolve_project_for_user(
                db, user_a, project_id_header=str(project_a)
            )
        assert second.permissions == first.permissions
        assert calls["count"] == 1

        # 命中缓存仍必须执行 apply_rls_context 写入 PG 事务级 4-GUC。
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
            current_pid = await db.scalar(
                text("SELECT current_setting('app.current_project_id', true)")
            )
        assert str(current_pid) == str(project_a)

        # 用户/成员关系变更 → Epoch INCR → 0ms 失效。
        await read_cache.bump_epoch("u", user_a_id)
        async with SessionLocal() as db:
            third = await resolve_project_for_user(
                db, user_a, project_id_header=str(project_a)
            )
        assert third.project.id == project_a
        assert calls["count"] == 2

        # 跨租户：user A 不是项目 B 成员，禁止借缓存串数据。
        set_test_default_project_id(project_b)
        with pytest.raises(HTTPException):
            async with SessionLocal() as db:
                await resolve_project_for_user(
                    db, user_a, project_id_header=str(project_b)
                )
    finally:
        set_test_default_project_id(None)


async def _seed_l2_assets(project_a: int, project_b: int) -> dict[str, Any]:
    token = uuid.uuid4().hex[:8]
    code = f"CACHE-ASSET-{token}"
    async with open_bypass_session() as db:
        db.add(
            PromptTemplate(
                project_id=project_a,
                code=code,
                name=f"项目A模板-{token}",
                template_type="JUDGE",
                current_version=1,
                is_active=True,
            )
        )
        db.add(
            PromptTemplate(
                project_id=project_b,
                code=code,
                name=f"项目B模板-{token}",
                template_type="JUDGE",
                current_version=1,
                is_active=True,
            )
        )
        secret_model = ModelConfig(
            project_id=project_a,
            code=f"CACHE-MODEL-{token}",
            name=f"缓存模型-{token}",
            role="JUDGE",
            connection_type="OPENAI_COMPATIBLE",
            base_url="http://127.0.0.1:8001/v1",
            model_name="mock-judge",
            api_key_encrypted=encrypt_value(_SECRET_PLAINTEXT),
        )
        db.add(secret_model)
        await db.commit()
        model_id = int(secret_model.id)
    return {"code": code, "token": token, "model_id": model_id}


async def test_l2_asset_cache_isolated_and_zero_plaintext_secret(
    projects: tuple[int, int, int],
) -> None:
    project_a, project_b, _domain_id = projects
    seeded = await _seed_l2_assets(project_a, project_b)
    code = seeded["code"]
    try:
        async with open_bypass_session() as db:
            asset_a = await asset_scope.resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                code,
                project_id=project_a,
                domain_id=None,
            )
            asset_b = await asset_scope.resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                code,
                project_id=project_b,
                domain_id=None,
            )
        assert isinstance(asset_a, PromptTemplate)
        assert isinstance(asset_b, PromptTemplate)
        assert asset_a.name.startswith("项目A模板")
        assert asset_b.name.startswith("项目B模板")
        assert asset_a.id != asset_b.id

        # 第二次读取命中缓存但保持 ORM 类型契约。
        misses_before = read_cache.stats_snapshot()["misses"]
        hits_before = read_cache.stats_snapshot()["hits"]
        async with open_bypass_session() as db:
            cached_a = await asset_scope.resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                code,
                project_id=project_a,
                domain_id=None,
            )
        assert isinstance(cached_a, PromptTemplate)
        assert cached_a.name == asset_a.name
        stats = read_cache.stats_snapshot()
        assert stats["hits"] > hits_before
        assert stats["misses"] == misses_before

        # 资产更新（Epoch INCR）后立即回源。
        await asset_scope.bump_l2_cache_epochs(project_id=project_a, platform=False)
        async with open_bypass_session() as db:
            refreshed = await asset_scope.resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                code,
                project_id=project_a,
                domain_id=None,
            )
        assert refreshed is not None and refreshed.name == asset_a.name
        assert read_cache.stats_snapshot()["misses"] > misses_before

        # 缓存 ModelConfig：Valkey 全量 Key/Value 严禁出现明文 API Key。
        async with open_bypass_session() as db:
            model = await asset_scope.resolve_l2_by_code(
                db,
                ModelConfig,
                ModelConfig.code,
                f"CACHE-MODEL-{seeded['token']}",
                project_id=project_a,
                domain_id=None,
            )
        assert model is not None
        assert model.api_key_encrypted and model.api_key_encrypted != _SECRET_PLAINTEXT

        client = control_store._redis
        assert client is not None
        prefix = f"{settings.redis_key_prefix}cache:"
        async for key in client.scan_iter(match=f"{prefix}*", count=200):
            value = await client.get(key)
            assert _SECRET_PLAINTEXT not in str(value), f"明文密钥泄漏到缓存 key={key}"
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(PromptTemplate).where(PromptTemplate.code == code)
            )
            await db.execute(
                delete(ModelConfig).where(
                    ModelConfig.code == f"CACHE-MODEL-{seeded['token']}"
                )
            )
            await db.commit()


async def test_l2_platform_asset_is_cached_under_tenant_key(
    projects: tuple[int, int, int],
) -> None:
    """PLATFORM 共享资产允许在租户 Key 下缓存，且重构后仍保持只读 ORM 类型。"""
    project_a, _project_b, _domain_id = projects
    code = f"PLATFORM-ASSET-{uuid.uuid4().hex[:8]}"
    async with open_bypass_session() as db:
        db.add(
            PromptTemplate(
                project_id=None,
                domain_id=None,
                code=code,
                name="平台共享模板",
                template_type="JUDGE",
                current_version=1,
                is_active=True,
            )
        )
        await db.commit()
    try:
        async with open_bypass_session() as db:
            first = await asset_scope.resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                code,
                project_id=project_a,
                domain_id=None,
            )
        assert isinstance(first, PromptTemplate)
        assert first.name == "平台共享模板"
        hits_before = read_cache.stats_snapshot()["hits"]
        async with open_bypass_session() as db:
            second = await asset_scope.resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                code,
                project_id=project_a,
                domain_id=None,
            )
        assert isinstance(second, PromptTemplate)
        assert second.name == "平台共享模板"
        assert read_cache.stats_snapshot()["hits"] > hits_before
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(PromptTemplate).where(PromptTemplate.code == code))
            await db.commit()


async def test_l2_asset_cache_fail_open_when_redis_errors(
    monkeypatch: pytest.MonkeyPatch,
    projects: tuple[int, int, int],
) -> None:
    project_a, project_b, _domain_id = projects
    seeded = await _seed_l2_assets(project_a, project_b)

    class _BrokenRedis:
        async def get(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis down")

        async def set(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("redis down")

        async def incr(self, *_args: Any, **_kwargs: Any) -> int:
            raise ConnectionError("redis down")

    monkeypatch.setattr(control_store, "_redis", _BrokenRedis())
    monkeypatch.setattr(control_store, "_connected", True)
    try:
        async with open_bypass_session() as db:
            asset = await asset_scope.resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                seeded["code"],
                project_id=project_a,
                domain_id=None,
            )
        assert asset is not None and asset.name.startswith("项目A模板")
        assert read_cache.stats_snapshot()["errors"] >= 1
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(PromptTemplate).where(PromptTemplate.code == seeded["code"])
            )
            await db.execute(
                delete(ModelConfig).where(
                    ModelConfig.code == f"CACHE-MODEL-{seeded['token']}"
                )
            )
            await db.commit()


async def test_domains_overview_cache_is_per_user_and_epoch_invalidated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"count": 0}

    async def fake_compute(_db: Any, user: CurrentUser) -> dict:
        calls["count"] += 1
        return {"domains": [], "totals": {"user": user.id}}

    monkeypatch.setattr(workspaces_module, "_compute_domains_overview", fake_compute)
    user_a = _current_user(900001, "overview-a")
    user_b = _current_user(900002, "overview-b")

    first = await workspaces_module.domains_overview(db=None, user=user_a)  # type: ignore[arg-type]
    second = await workspaces_module.domains_overview(db=None, user=user_a)  # type: ignore[arg-type]
    assert first == second == {"domains": [], "totals": {"user": user_a.id}}
    assert calls["count"] == 1

    other = await workspaces_module.domains_overview(db=None, user=user_b)  # type: ignore[arg-type]
    assert other["totals"]["user"] == user_b.id
    assert calls["count"] == 2

    await read_cache.bump_epoch("overview", "global")
    third = await workspaces_module.domains_overview(db=None, user=user_a)  # type: ignore[arg-type]
    assert third["totals"]["user"] == user_a.id
    assert calls["count"] == 3


async def test_worker_micro_cache_bounds_qps_limit_reads(
    monkeypatch: pytest.MonkeyPatch,
    projects: tuple[int, int, int],
) -> None:
    from billing_qa.models.task import BatchTask
    from billing_qa.services.engine import queue as queue_module

    project_a, _project_b, _domain_id = projects
    token = uuid.uuid4().hex[:8]
    async with open_bypass_session() as db:
        task = BatchTask(
            project_id=project_a,
            code=f"MICRO-{token}",
            name="微缓存任务",
            status="RUNNING",
            control_state="RUNNING",
            case_ids=[],
            total_cases=0,
            concurrency=1,
            qps_limit=7,
        )
        db.add(task)
        await db.commit()
        task_id = int(task.id)
    queue_module._QPS_MICRO_CACHE.pop(task_id, None)
    try:
        assert await queue_module._cached_task_qps_limit(task_id) == 7.0
        async with open_bypass_session() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            task.qps_limit = 3
            await db.commit()
        # TTL 内仍返回缓存值；过期后才感知运行态变更。
        assert await queue_module._cached_task_qps_limit(task_id) == 7.0
        cached = queue_module._QPS_MICRO_CACHE[task_id]
        queue_module._QPS_MICRO_CACHE[task_id] = (cached[0], 0.0)
        assert await queue_module._cached_task_qps_limit(task_id) == 3.0
        assert len(queue_module._QPS_MICRO_CACHE) <= queue_module._QPS_MICRO_MAX_ENTRIES
    finally:
        queue_module._QPS_MICRO_CACHE.pop(task_id, None)
        async with open_bypass_session() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()


async def test_data_sources_mutation_middleware_invalidates_l2_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：/api/v1/data-sources 无 /capabilities 前缀，写操作也必须触发 L2 缓存失效。"""
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    import billing_qa.main as main_module

    invalidated = {"count": 0}

    async def fake_invalidate() -> None:
        invalidated["count"] += 1

    monkeypatch.setattr(main_module, "invalidate_current_l2_cache", fake_invalidate)

    scope = {
        "type": "http",
        "method": "PUT",
        "path": "/api/v1/data-sources/42",
        "headers": [],
        "query_string": b"",
    }
    request = Request(scope)

    async def call_next(_req: Request) -> JSONResponse:
        return JSONResponse({"ok": True}, status_code=200)

    response = await main_module.l2_asset_cache_invalidation_middleware(request, call_next)
    assert response.status_code == 200
    assert invalidated["count"] == 1


async def test_consume_ws_ticket_avoids_getdel_and_uses_lua(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归：consume_ws_ticket 与 take_transient 一致改用单 Key Lua，兼容无 GETDEL 的代理。"""
    ticket = await control_store.issue_ws_ticket("jwt-ws-test-token", ttl_seconds=30)
    real_redis = control_store._redis
    assert real_redis is not None

    async def forbid_getdel(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("禁止直接调用 Redis GETDEL，需兼容不支持 GETDEL 的代理")

    monkeypatch.setattr(real_redis, "getdel", forbid_getdel, raising=False)
    consumed = await control_store.consume_ws_ticket(ticket)
    assert consumed == "jwt-ws-test-token"
    assert await control_store.consume_ws_ticket(ticket) is None
