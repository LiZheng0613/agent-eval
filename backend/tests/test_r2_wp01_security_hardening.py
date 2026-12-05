"""R2-WP-01：登录锁定审计解耦、GoldQuery 脱敏、草稿覆盖 IDOR、init_db 防护与密钥轮换。

覆盖 FINAL-10 / FINAL-14 / FINAL-15 / FINAL-35 / FINAL-13（残余）。
依赖本机 PostgreSQL 的用例在不可用时自动跳过（与存量集成测试口径一致）。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select

from billing_qa.core import crypto as crypto_module
from billing_qa.core.audit import AUDIT_COLUMN_LIMITS, fit_audit_value, write_audit
from billing_qa.core.config import settings
from billing_qa.core.context import CurrentUser
from billing_qa.core.crypto import (
    CIPHERTEXT_PREFIX,
    DecryptionError,
    decrypt_value,
    encrypt_value,
    is_encrypted_by_primary_key,
    rotate_encrypted_value,
)
from billing_qa.core.exceptions import AppError, ForbiddenError, NotFoundError, ValidationError
from billing_qa.models.user import SysAuditLog, SysRole, SysUser
from billing_qa.services.auth import service as auth_service
from billing_qa.services.auth.service import MAX_FAILED_LOGINS, add_audit, authenticate, create_user

pytestmark = pytest.mark.asyncio

_LONG_UA = "Mozilla/5.0 " + "A" * 2000
_LONG_PATH = "/api/v1/auth/login" + "/p" * 600


async def _db_ready() -> bool:
    from sqlalchemy import text

    from billing_qa.db.session import SessionLocal

    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _require_db() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过需要落库的验收测试")


# ---------------------------------------------------------------------- #
# FINAL-10：审计定长列截断
# ---------------------------------------------------------------------- #
class _CapturingSession:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def test_audit_column_limits_match_model_widths() -> None:
    assert AUDIT_COLUMN_LIMITS == {
        "actor_username": 64,
        "action": 64,
        "resource": 64,
        "resource_id": 64,
        "method": 8,
        "path": 512,
        "ip": 64,
        "user_agent": 512,
        "request_id": 64,
    }
    assert fit_audit_value("user_agent", "x" * 600) == "x" * 512
    assert fit_audit_value("user_agent", None) is None
    assert fit_audit_value("unknown", "x" * 600) == "x" * 600


def test_add_audit_truncates_every_fixed_length_column() -> None:
    db = _CapturingSession()
    add_audit(
        db,
        actor=None,
        actor_username="u" * 100,
        action="a" * 100,
        resource="r" * 100,
        resource_id="9" * 100,
        detail={},
        ip="1.2.3.4" * 30,
        user_agent=_LONG_UA,
        method="POST" * 10,
        path=_LONG_PATH,
        status_code=401,
    )
    row = db.added[0]
    assert len(row.user_agent) == 512
    assert len(row.path) == 512
    assert len(row.ip) == 64
    assert len(row.actor_username) == 64
    assert len(row.action) == 64
    assert len(row.resource) == 64
    assert len(row.resource_id) == 64
    assert row.method == "POSTPOST"


def test_write_audit_truncates_fixed_length_columns() -> None:
    db = _CapturingSession()
    row = write_audit(
        db,
        project_id=1,
        user=None,
        actor_username="alice" * 30,
        action="task." + "x" * 100,
        resource="task" * 30,
        resource_id="7" * 80,
        method="DELETE" * 3,
        path=_LONG_PATH,
    )
    assert len(row.actor_username) == 64
    assert len(row.action) == 64
    assert len(row.resource) == 64
    assert len(row.resource_id) == 64
    assert row.method == "DELETEDE"
    assert len(row.path) == 512


# ---------------------------------------------------------------------- #
# FINAL-10：失败计数 / 锁定与审计落库解耦
# ---------------------------------------------------------------------- #
async def _create_user(username: str, password: str, role_code: str = "PLATFORM_MEMBER") -> int:
    from billing_qa.db.session import SessionLocal

    async with SessionLocal() as db:
        role = (await db.execute(select(SysRole).where(SysRole.code == role_code))).scalar_one_or_none()
        assert role is not None, f"内置角色 {role_code} 未初始化"
        user, _ = await create_user(
            db,
            username=username,
            display_name=username,
            email=None,
            phone=None,
            password=password,
            role_ids=[int(role.id)],
            actor=None,
        )
        await db.commit()
        return int(user.id)


async def _cleanup_user(user_id: int) -> None:
    from billing_qa.db.session import SessionLocal
    from billing_qa.models.workspace import ProjectMember

    async with SessionLocal() as db:
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == user_id))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
        await db.execute(delete(SysUser).where(SysUser.id == user_id))
        await db.commit()


async def test_lockout_survives_audit_write_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """审计落库抛异常时，失败计数与锁定仍必须提交生效。"""
    await _require_db()
    from billing_qa.db.session import SessionLocal

    username = f"r2lock_{uuid.uuid4().hex[:6]}"
    password = "Str0ng-Passw0rd!"
    user_id = await _create_user(username, password)

    def _broken_session() -> Any:
        raise RuntimeError("audit table unavailable")

    monkeypatch.setattr(auth_service, "open_bypass_session", _broken_session)
    try:
        for _ in range(MAX_FAILED_LOGINS):
            async with SessionLocal() as db:
                with pytest.raises(AppError) as captured:
                    await authenticate(db, username, "wrong-password", user_agent=_LONG_UA)
                assert captured.value.code == "AUTH_FAILED"
        async with SessionLocal() as db:
            user = await db.get(SysUser, user_id)
            assert user is not None
            assert user.failed_login_count == MAX_FAILED_LOGINS
            assert user.locked_until is not None
        # 达到阈值后：即使审计仍不可写，也必须准确返回锁定
        async with SessionLocal() as db:
            with pytest.raises(AppError) as captured:
                await authenticate(db, username, password, user_agent=_LONG_UA)
            assert captured.value.code == "ACCOUNT_LOCKED"
    finally:
        await _cleanup_user(user_id)


async def test_login_failure_commits_before_audit_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """顺序保证：先 commit 失败计数，再以独立事务写审计。"""
    await _require_db()
    from billing_qa.db.session import SessionLocal

    username = f"r2order_{uuid.uuid4().hex[:6]}"
    user_id = await _create_user(username, "Str0ng-Passw0rd!")
    events: list[str] = []

    original_safe = auth_service.add_login_audit_safe

    async def _spy(**fields: Any) -> None:
        events.append("audit")
        await original_safe(**fields)

    monkeypatch.setattr(auth_service, "add_login_audit_safe", _spy)

    class _CommitSpy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        async def commit(self) -> None:
            events.append("commit")
            await self._inner.commit()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    try:
        async with SessionLocal() as db:
            with pytest.raises(AppError):
                await authenticate(_CommitSpy(db), username, "wrong-password", user_agent="ua")
        assert events == ["commit", "audit"]
    finally:
        await _cleanup_user(user_id)


async def test_long_user_agent_login_is_audited_truncated_and_never_500() -> None:
    await _require_db()
    from billing_qa.db.session import SessionLocal

    username = f"r2ua_{uuid.uuid4().hex[:6]}"
    password = "Str0ng-Passw0rd!"
    user_id = await _create_user(username, password)
    try:
        for _ in range(MAX_FAILED_LOGINS):
            async with SessionLocal() as db:
                with pytest.raises(AppError) as captured:
                    await authenticate(
                        db, username, "wrong-password", ip="10.0.0.9", user_agent=_LONG_UA, path=_LONG_PATH
                    )
                assert captured.value.status_code == 401
        async with SessionLocal() as db:
            rows = (
                (
                    await db.execute(
                        select(SysAuditLog)
                        .where(SysAuditLog.actor_id == user_id, SysAuditLog.action == "auth.login_failed")
                        .order_by(SysAuditLog.id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == MAX_FAILED_LOGINS
            assert all(len(row.user_agent or "") == 512 for row in rows)
            assert all(len(row.path or "") == 512 for row in rows)
            assert all(row.success is False for row in rows)
            # 最后一次失败的 detail 记录了达到阈值的计数
            assert rows[-1].detail == {"failed_count": MAX_FAILED_LOGINS}
            user = await db.get(SysUser, user_id)
            assert user is not None and user.locked_until is not None
    finally:
        await _cleanup_user(user_id)


# ---------------------------------------------------------------------- #
# FINAL-14：GoldQuery.query_text 脱敏
# ---------------------------------------------------------------------- #
class _FakeResult:
    columns: ClassVar[list[str]] = ["amount"]
    rows: ClassVar[list[dict[str, Any]]] = [{"amount": "12.5"}]
    row_count = 1
    truncated = False
    executor_version = "mock-v1"

    def to_dict(self) -> dict[str, Any]:
        return {"ok": True}


class _FakeExecutor:
    async def execute(self, query: str, params: dict[str, Any], **kwargs: Any) -> _FakeResult:
        self.query = query
        return _FakeResult()


class _FakeCapabilityDb:
    def __init__(self, source: Any) -> None:
        self._source = source
        self.added: list[Any] = []
        self.rolled_back = False

    async def get(self, model: Any, key: Any) -> Any:
        return self._source

    async def rollback(self) -> None:
        self.rolled_back = True

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None


async def test_execute_capability_redacts_query_text_and_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.models.capability import Capability, DataSource
    from billing_qa.services.capability import service as capability_service

    secret = "sk-live-1234567890"
    source = DataSource(id=1, code="DS", name="ds", is_active=True, max_rows=10, timeout_seconds=5.0, tool_version="v1")
    capability = Capability(
        id=3, key="cap", source_id=1, is_active=True, version=2, query_text="SELECT {{API_KEY}} AS token"
    )
    executor = _FakeExecutor()
    monkeypatch.setattr(capability_service, "build_executor", lambda *args, **kwargs: executor)
    db = _FakeCapabilityDb(source)

    _, gold = await capability_service.execute_capability(
        db,
        capability,
        case_id=99,
        env_vars={"API_KEY": secret},
        secret_values={secret},
    )

    # 真正发往数据源的查询仍携带真实密钥（业务需要），但落库的 query_text 必须脱敏
    assert secret in executor.query
    assert gold.query_text == "SELECT ***REDACTED*** AS token"
    assert db.rolled_back is True


async def test_portable_gold_queries_redacts_legacy_plaintext_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.services.case_flow import service as case_flow_service

    legacy_secret = "legacy-secret-token-42"

    class _Scalars:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def all(self) -> list[Any]:
            return self._rows

    class _Result:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def scalars(self) -> _Scalars:
            return _Scalars(self._rows)

    gold_rows = [
        SimpleNamespace(
            id=1,
            capability_id=None,
            capability_version=1,
            origin="CAPABILITY",
            fact_ids=["f1"],
            template_params={"token": legacy_secret},
            query_text=f"Authorization: Bearer {legacy_secret}",
            columns=["amount"],
            rows=[{"amount": "1", "note": legacy_secret}],
            row_count=1,
            truncated=False,
            executor_version="v1",
            executed_at=None,
        )
    ]

    class _Db:
        async def execute(self, stmt: Any) -> _Result:
            return _Result(gold_rows)

    async def _secrets(db: Any) -> set[str]:
        return {legacy_secret}

    monkeypatch.setattr(case_flow_service, "_collect_env_secret_values", _secrets)
    portable = await case_flow_service._portable_gold_queries(_Db(), 1, secret_values={legacy_secret})
    assert len(portable) == 1
    assert legacy_secret not in portable[0]["query_text"]
    assert legacy_secret not in str(portable[0]["rows"])
    assert legacy_secret not in str(portable[0]["template_params"])
    assert "***REDACTED***" in portable[0]["query_text"]

    # 不传 secret_values 时保持原值（向后兼容）
    raw = await case_flow_service._portable_gold_queries(_Db(), 1)
    assert legacy_secret in raw[0]["query_text"]


# ---------------------------------------------------------------------- #
# FINAL-15：草稿覆盖不得绕过环境归属校验
# ---------------------------------------------------------------------- #
def test_sanitize_snapshot_override_extracts_env_and_drops_identity_fields() -> None:
    from billing_qa.api.v1.cases import sanitize_snapshot_override

    cleaned, env_id = sanitize_snapshot_override(
        {
            "environment_id": "12",
            "query": "草稿问题",
            "id": 999,
            "code": "HACK",
            "created_by": 7,
            "updated_at": "2020-01-01",
            "judge_model_ids": [3],
        }
    )
    assert env_id == 12
    assert "environment_id" not in cleaned
    assert "id" not in cleaned and "code" not in cleaned
    assert "created_by" not in cleaned and "updated_at" not in cleaned
    # 裁判模型 / 模板等草稿表单字段仍允许（由 resolve_contexts / resolve_template 校验存在性与角色）
    assert cleaned["query"] == "草稿问题"
    assert cleaned["judge_model_ids"] == [3]


def test_sanitize_snapshot_override_handles_empty_and_invalid_env() -> None:
    from billing_qa.api.v1.cases import sanitize_snapshot_override

    assert sanitize_snapshot_override(None) == ({}, None)
    assert sanitize_snapshot_override({}) == ({}, None)
    assert sanitize_snapshot_override({"environment_id": None, "query": "q"}) == ({"query": "q"}, None)
    with pytest.raises(ValidationError):
        sanitize_snapshot_override({"environment_id": "not-an-int"})


async def test_debug_override_cannot_use_other_users_personal_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """用户 B 通过 case_snapshot_override 注入用户 A 的 PERSONAL 环境 → 403，且不发起执行。"""
    await _require_db()
    from billing_qa.api.v1 import cases as cases_api
    from billing_qa.db.session import SessionLocal
    from billing_qa.models.environment import Environment
    from billing_qa.models.test_case import TestCase
    from billing_qa.schemas.case import CaseDebugRequest

    stamp = uuid.uuid4().hex[:6]
    owner_id = await _create_user(f"r2own_{stamp}", "Str0ng-Passw0rd!")
    intruder_id = await _create_user(f"r2bad_{stamp}", "Str0ng-Passw0rd!")
    try:
        async with SessionLocal() as db:
            env = Environment(
                code=f"R2-PERSONAL-{stamp}",
                name="用户 A 的私人环境",
                base_url="http://127.0.0.1:9",
                visibility="PERSONAL",
                owner_user_id=owner_id,
                is_active=True,
            )
            db.add(env)
            await db.flush()
            case = TestCase(
                code=f"R2-NOENV-{stamp}",
                name="未绑定环境的用例",
                case_type="SINGLE",
                priority="P2",
                status="ACTIVE",
                query="q",
                expected_answer="a",
                environment_id=None,
            )
            db.add(case)
            await db.commit()
            env_id, case_id = int(env.id), int(case.id)

        executed: list[dict[str, Any]] = []

        class _TripwireExecutor:
            """记录执行器收到的参数；不发起任何出网请求，返回不存在的记录 ID。"""

            async def execute(self, **kwargs: Any) -> int:
                executed.append(kwargs)
                return -1

        monkeypatch.setattr(cases_api, "CaseExecutor", _TripwireExecutor)
        intruder = CurrentUser(
            id=intruder_id,
            username="intruder",
            display_name="intruder",
            roles=frozenset({"PLATFORM_MEMBER"}),
            permissions=frozenset({"case:debug"}),
            is_admin=False,
        )
        async with SessionLocal() as db:
            with pytest.raises(ForbiddenError):
                await cases_api.debug_case(
                    case_id,
                    CaseDebugRequest(case_snapshot_override={"environment_id": env_id, "query": "x"}),
                    request=SimpleNamespace(is_disconnected=_never),
                    db=db,
                    user=intruder,
                )
        assert executed == [], "越权环境不得进入执行器"

        # 同一环境通过 payload.environment_id 显式指定同样被拒（口径一致）
        async with SessionLocal() as db:
            with pytest.raises(ForbiddenError):
                await cases_api.debug_case(
                    case_id,
                    CaseDebugRequest(environment_id=env_id),
                    request=SimpleNamespace(is_disconnected=_never),
                    db=db,
                    user=intruder,
                )
        assert executed == []

        # 环境归属人本人仍可正常通过校验并进入执行器，且草稿覆盖的其余字段生效
        owner = CurrentUser(
            id=owner_id,
            username="owner",
            display_name="owner",
            roles=frozenset({"PLATFORM_MEMBER"}),
            permissions=frozenset({"case:debug"}),
            is_admin=False,
        )
        async with SessionLocal() as db:
            with pytest.raises(NotFoundError):  # 执行器桩返回 -1 → 找不到执行记录
                await cases_api.debug_case(
                    case_id,
                    CaseDebugRequest(case_snapshot_override={"environment_id": env_id, "query": "x"}),
                    request=SimpleNamespace(is_disconnected=_never),
                    db=db,
                    user=owner,
                )
        assert len(executed) == 1
        assert executed[0]["environment_id"] == env_id
        assert executed[0]["snapshot"]["query"] == "x"
        assert "environment_id" not in executed[0]["snapshot"] or executed[0]["snapshot"].get(
            "environment_id"
        ) in (None, env_id)
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(TestCase).where(TestCase.code == f"R2-NOENV-{stamp}"))
            await db.execute(delete(Environment).where(Environment.code == f"R2-PERSONAL-{stamp}"))
            await db.commit()
        await _cleanup_user(owner_id)
        await _cleanup_user(intruder_id)


async def _never() -> bool:
    import asyncio

    await asyncio.sleep(3600)
    return True  # pragma: no cover


# ---------------------------------------------------------------------- #
# FINAL-35：init_db --demo --reset 生产防护
# ---------------------------------------------------------------------- #
async def test_production_rejects_reset_and_demo_before_touching_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from billing_qa.db import init_db

    monkeypatch.setattr(settings, "app_env", "production")
    touched: list[str] = []
    monkeypatch.setattr(init_db, "ensure_database", lambda: touched.append("ensure_database"))
    with pytest.raises(init_db.InitGuardError, match="生产环境禁止执行 --reset"):
        init_db.guard_destructive_init(with_demo=True, reset=True, force_reset=True)
    with pytest.raises(init_db.InitGuardError, match="生产环境禁止执行 --demo"):
        init_db.guard_destructive_init(with_demo=True, reset=False)
    # init_database 同样在任何建库/升级动作之前拦截：数据表零删除
    with pytest.raises(init_db.InitGuardError):
        await init_db.init_database(with_demo=True, reset=True, force_reset=True)
    with pytest.raises(init_db.InitGuardError):
        await init_db.init_database(with_demo=False, reset=True)
    assert touched == []


def test_production_allows_plain_schema_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.db import init_db

    monkeypatch.setattr(settings, "app_env", "prod")
    init_db.guard_destructive_init(with_demo=False, reset=False)  # 不抛错


def test_non_interactive_reset_requires_force_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.db import init_db

    monkeypatch.setattr(settings, "app_env", "dev")
    with pytest.raises(init_db.InitGuardError, match="--force-reset"):
        init_db.guard_destructive_init(with_demo=True, reset=True, is_interactive=False)
    init_db.guard_destructive_init(with_demo=True, reset=True, force_reset=True, is_interactive=False)


def test_interactive_reset_requires_explicit_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.db import init_db

    monkeypatch.setattr(settings, "app_env", "dev")
    with pytest.raises(init_db.InitGuardError, match="已取消"):
        init_db.guard_destructive_init(
            with_demo=True, reset=True, is_interactive=True, confirm=lambda prompt: "n"
        )
    with pytest.raises(init_db.InitGuardError):
        init_db.guard_destructive_init(
            with_demo=True, reset=True, is_interactive=True, confirm=lambda prompt: ""
        )
    init_db.guard_destructive_init(
        with_demo=True, reset=True, is_interactive=True, confirm=lambda prompt: "y"
    )


async def test_demo_accounts_are_never_created_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    from billing_qa.db import seed_demo

    monkeypatch.setattr(settings, "app_env", "production")

    class _NoQuerySession:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"生产环境不应触碰数据库，却访问了 {name}")

    await seed_demo._seed_demo_users(_NoQuerySession())  # type: ignore[arg-type]


# ---------------------------------------------------------------------- #
# FINAL-13：MultiFernet 不停机密钥轮换
# ---------------------------------------------------------------------- #
@pytest.fixture
def key_ring(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """临时把 SECRET_KEY_PREVIOUS 指向一把旧密钥，结束后恢复进程默认密钥环。"""
    previous = settings.secret_key_previous
    try:
        yield
    finally:
        monkeypatch.setattr(settings, "secret_key_previous", previous)
        crypto_module._reload_fernets()


def test_previous_key_decrypts_while_encryption_uses_primary(
    monkeypatch: pytest.MonkeyPatch, key_ring: None
) -> None:
    old_key = Fernet.generate_key()
    old_cipher = CIPHERTEXT_PREFIX + Fernet(old_key).encrypt(b"legacy-payload").decode()
    monkeypatch.setattr(settings, "secret_key_previous", f" {old_key.decode()}, not-a-valid-key ")
    crypto_module._reload_fernets()

    assert decrypt_value(old_cipher) == "legacy-payload"
    fresh = encrypt_value("fresh-payload")
    assert fresh is not None and fresh.startswith(CIPHERTEXT_PREFIX)
    # 新密文必须由主密钥加密：仅主密钥即可解密
    assert crypto_module._fernet.decrypt(fresh[len(CIPHERTEXT_PREFIX) :].encode()).decode() == "fresh-payload"
    assert is_encrypted_by_primary_key(fresh) is True
    assert is_encrypted_by_primary_key(old_cipher) is False


def test_wrong_key_still_raises_decryption_error(
    monkeypatch: pytest.MonkeyPatch, key_ring: None
) -> None:
    stranger = CIPHERTEXT_PREFIX + Fernet(Fernet.generate_key()).encrypt(b"x").decode()
    monkeypatch.setattr(settings, "secret_key_previous", Fernet.generate_key().decode())
    crypto_module._reload_fernets()
    with pytest.raises(DecryptionError):
        decrypt_value(stranger)


def test_rotate_encrypted_value_reencrypts_with_primary_key(
    monkeypatch: pytest.MonkeyPatch, key_ring: None
) -> None:
    old_key = Fernet.generate_key()
    old_fernet = Fernet(old_key)
    prefixed_old = CIPHERTEXT_PREFIX + old_fernet.encrypt(b"rotate-me").decode()
    legacy_unprefixed = old_fernet.encrypt(b"legacy-unprefixed").decode()
    monkeypatch.setattr(settings, "secret_key_previous", old_key.decode())
    crypto_module._reload_fernets()

    rotated = rotate_encrypted_value(prefixed_old)
    assert rotated is not None and rotated != prefixed_old
    assert is_encrypted_by_primary_key(rotated) is True
    assert decrypt_value(rotated) == "rotate-me"
    # 幂等：主密钥密文原样返回
    assert rotate_encrypted_value(rotated) == rotated
    assert rotate_encrypted_value(None) is None and rotate_encrypted_value("") == ""

    # 无前缀历史 Fernet 密文：按 decrypt_value 语义解密后用主密钥重新加密
    legacy_rotated = rotate_encrypted_value(legacy_unprefixed)
    assert legacy_rotated is not None and legacy_rotated.startswith(CIPHERTEXT_PREFIX)
    assert decrypt_value(legacy_rotated) == "legacy-unprefixed"

    # 带前缀却无法解密：拒绝轮换，绝不把密文当明文
    stranger = CIPHERTEXT_PREFIX + Fernet(Fernet.generate_key()).encrypt(b"x").decode()
    with pytest.raises(DecryptionError):
        rotate_encrypted_value(stranger)
