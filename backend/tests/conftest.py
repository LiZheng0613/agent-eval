"""pytest 公共配置：确保能导入 billing_qa 包。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# 测试内不依赖后台定时轮询：避免多个测试模块的 app lifespan 共用全局
# ScheduleDispatcher 时，后台 tick 与用例手工启动/恢复产生时序干扰。
os.environ.setdefault("SCHEDULE_POLL_INTERVAL_SECONDS", "3600")
os.environ.setdefault("SCHEDULE_DISPATCHER_ENABLED", "false")
# 非 postgres_rls 的存量测试默认绑定到开发项目上下文（R2）。
os.environ.setdefault("DEFAULT_PROJECT_CODE", "ask-bill-dev")
# 测试内允许无 PAT 的 MCP 调用（生产默认关闭）。
os.environ.setdefault("MCP_ALLOW_DEV_BYPASS", "true")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_DEFAULT_PROJECT_ID: int | None = None
_DEFAULT_PROJECT_RESOLVED = False


def _resolve_default_project_id() -> int | None:
    global _DEFAULT_PROJECT_ID, _DEFAULT_PROJECT_RESOLVED
    if _DEFAULT_PROJECT_RESOLVED:
        return _DEFAULT_PROJECT_ID
    _DEFAULT_PROJECT_RESOLVED = True
    try:
        import psycopg
        from sqlalchemy.engine import make_url

        from billing_qa.core.config import settings

        url = make_url(settings.sync_database_url).set(drivername="postgresql")
        with psycopg.connect(
            url.render_as_string(hide_password=False), connect_timeout=2
        ) as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM project WHERE code = %s", (settings.default_project_code,))
            row = cur.fetchone()
            if row:
                _DEFAULT_PROJECT_ID = int(row[0])
    except Exception:
        return None
    return _DEFAULT_PROJECT_ID


@pytest.fixture(autouse=True)
def _bind_tenant_context(request):
    """存量测试绑定默认项目；postgres_rls 用例必须无任何默认上下文。"""
    from billing_qa.core.config import settings as app_settings
    from billing_qa.db.session import set_test_default_project_id

    if request.node.get_closest_marker("postgres_rls"):
        previous_default = app_settings.default_project_code
        app_settings.default_project_code = ""
        set_test_default_project_id(None)
        try:
            yield
        finally:
            app_settings.default_project_code = previous_default
            set_test_default_project_id(_resolve_default_project_id())
        return
    set_test_default_project_id(_resolve_default_project_id())
    yield


@pytest.fixture(autouse=True)
def _isolate_trace_storage(tmp_path, monkeypatch):
    """所有测试把 Trace 冷数据写到临时目录，避免触碰 /data/traces。"""
    from billing_qa.core.config import settings as app_settings

    monkeypatch.setattr(app_settings, "trace_storage_dir", str(tmp_path / "traces"))
    monkeypatch.setattr(app_settings, "trace_inline_fallback", True)
    yield


@pytest.fixture(autouse=True)
def _fresh_model_cache():
    """每个测试前后清空模型注册的执行期快照缓存。

    测试经常直接改库翻转模型启用状态（不走 API，不触发失效钩子），
    短 TTL 缓存会把上一个测试的模型状态泄漏进下一个测试。
    """
    from billing_qa.services.llm import registry

    registry.invalidate_model_cache()
    yield
    registry.invalidate_model_cache()


@pytest.fixture(autouse=True)
async def _reset_scheduler_between_tests():
    """测试间清理全局 scheduler 的 worker 与进程内队列。

    scheduler 是模块级单例，多个测试/多个 app lifespan 共用；不清理时，
    上一测试遗留的 worker/token/重试队列会干扰下一测试的状态断言。
    """
    yield
    from billing_qa.services.engine.scheduler import scheduler

    await scheduler.shutdown()
    scheduler._run_tokens.clear()
    scheduler._retry_mode.clear()
    scheduler._retry_cases.clear()
    scheduler._retry_queues.clear()
    scheduler._retry_origin.clear()
