"""FastAPI 应用入口。"""

from __future__ import annotations

import asyncio
import re
import signal
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response

from agent_eval.api.v1.router import api_router
from agent_eval.core.asset_scope import bump_l2_cache_epochs, invalidate_current_l2_cache
from agent_eval.core.audit import audit_mutation_middleware, strip_channel_header
from agent_eval.core.cache import read_cache
from agent_eval.core.config import settings
from agent_eval.core.context import (
    can_write_domain_var,
    current_domain_code_var,
    current_domain_id_var,
    current_permissions_var,
    current_project_id_var,
    current_project_stage_var,
    current_project_var,
    current_user_id_var,
    log_context,
    project_context,
    request_id_var,
    rls_bypass_var,
)
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.exceptions import AppError
from agent_eval.core.logging import get_logger, setup_logging
from agent_eval.core.metrics import record_http_request, render_metrics
from agent_eval.db.rls import verify_rls_runtime_role
from agent_eval.db.session import SessionLocal, dispose_engine, engine
from agent_eval.mcp import mcp_lifespan, mount_mcp
from agent_eval.services.engine.schedule import schedule_dispatcher
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.maintenance.dispatcher import cleanup_dispatcher
from agent_eval.services.storage.trace_store import shutdown_write_executor

logger = get_logger(__name__)

#: ARCH-005 §6.2.1：收到 SIGTERM 后立即置位，Readiness 返回 503 完成优雅摘流，
#: 在途请求仍由 Uvicorn 排空；Liveness 完全不受影响（零外部 IO）。
_shutting_down = False

#: 只接受安全字符，避免请求头被用作日志注入载体（CRLF / 引号 / 超长串）。
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def mark_shutting_down() -> None:
    global _shutting_down
    _shutting_down = True


def is_shutting_down() -> bool:
    return _shutting_down


def _install_shutdown_signal_probe() -> None:
    """在 Uvicorn 既有信号处理器前追加摘流置位（链式保留原处理器）。

    Uvicorn 在 lifespan 启动期间已安装 SIGTERM/SIGINT 处理器；这里读取并包装
    原处理器，确保既能把 Readiness 置为 503，又不阻断 Uvicorn 正常优雅退出。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            handlers: dict[Any, Any] = getattr(loop, "_signal_handlers", {}) or {}
            previous = handlers.get(sig)
            if previous is None:
                # 无既有处理器（非 Uvicorn 运行或 Windows）：不抢占默认行为。
                continue

            def _handler(prev=previous) -> None:
                mark_shutting_down()
                prev()

            loop.add_signal_handler(sig, _handler)
        except (NotImplementedError, RuntimeError, ValueError):
            # Windows / 非主线程不支持 add_signal_handler：由 lifespan finally 兜底。
            continue


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _shutting_down
    _shutting_down = False
    setup_logging()
    _install_shutdown_signal_probe()
    logger.info("%s 启动中 (env=%s)", settings.app_name, settings.app_env)
    # 生产防呆硬拦截：任何“无项目上下文回退 / MCP 无 PAT 放行”的开关都必须为空。
    if settings.is_production:
        if settings.default_project_code.strip():
            raise RuntimeError(
                "生产环境禁止配置 DEFAULT_PROJECT_CODE：会导致缺 Header 请求回退到默认项目"
            )
        if settings.mcp_allow_dev_bypass:
            raise RuntimeError(
                "生产环境禁止开启 MCP_ALLOW_DEV_BYPASS：MCP 必须使用项目级 PAT"
            )
        if settings.api_workers > 1 and settings.inline_worker_enabled:
            raise RuntimeError(
                "生产环境 API_WORKERS>1 时禁止 INLINE_WORKER_ENABLED=true："
                "多进程内联消费会绕过 Worker 池配额与软排空"
            )
    try:
        await verify_rls_runtime_role(engine)
        await control_store.connect()
        await event_bus.start()
        # Phase 3：生产 API 角色不再承载任何后台调度/清理/进程内执行；
        # 本地开发与测试（inline_worker_enabled=true）保留既有恢复扫描，
        # 保证单机即可运行且存量测试基座不变。
        run_in_process_background = not (
            settings.is_api_role and not settings.inline_worker_enabled
        )
        if run_in_process_background:
            try:
                # 恢复扫描：先恢复持久化的单用例重试队列，再处理普通中断任务
                with project_context(None, None, True):
                    await scheduler.resume_case_retries()
                    recovered = await scheduler.recover_interrupted_tasks()
                    if recovered:
                        logger.warning(
                            "检测到 %d 个中断任务：执行中的已自动续做，终止中的已收口为已终止",
                            recovered,
                        )
                    # 兜底：进程被强杀时可能留下「任务已结束、执行仍 RUNNING」的孤儿记录
                    await scheduler.close_orphaned_executions()
            except Exception:
                # 启动恢复失败不能阻塞服务启动：后台轮询会继续接管中断任务。
                logger.exception("启动恢复扫描失败，服务继续启动；后台轮询稍后重试")
        if run_in_process_background and settings.schedule_dispatcher_enabled:
            await schedule_dispatcher.start()
        if run_in_process_background:
            await cleanup_dispatcher.start()
        logger.info(
            "服务已就绪: http://%s:%s%s/docs",
            settings.host,
            settings.port,
            settings.api_prefix,
        )
        async with mcp_lifespan():
            yield
    finally:
        mark_shutting_down()
        await cleanup_dispatcher.stop()
        await schedule_dispatcher.stop()
        await scheduler.shutdown()
        await event_bus.stop()
        await control_store.close()
        shutdown_write_executor()
        await dispose_engine()
        logger.info("服务已关闭")


def docs_urls_enabled() -> bool:
    """P3-07：生产默认关闭匿名文档，可用 API_DOCS_ENABLED=true 显式开启；非生产始终开放。"""
    return (not settings.is_production) or settings.api_docs_enabled


_docs_enabled = docs_urls_enabled()
app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="企业级 AI Agent 自动化评测平台：批量回归、多轮对话模拟、白盒链路追踪与混合裁决。",
    lifespan=lifespan,
    # P3-07：生产默认关闭匿名文档（可用 API_DOCS_ENABLED=true 显式开启）
    docs_url=f"{settings.api_prefix}/docs" if _docs_enabled else None,
    redoc_url=f"{settings.api_prefix}/redoc" if _docs_enabled else None,
    openapi_url=f"{settings.api_prefix}/openapi.json" if _docs_enabled else None,
)

_cors_origins = settings.cors_origin_list
_cors_wildcard = "*" in _cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    # RFC / 浏览器规范禁止 allow_origins="*" 与 allow_credentials=True 同时启用
    allow_credentials=not _cors_wildcard,
    allow_methods=["*"],
    allow_headers=["*"],
)
# P2-15：任务 / 环境 / 工作空间的关键写接口声明式审计（响应后独立事务落 audit_log）
app.middleware("http")(audit_mutation_middleware)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    """ARCH-005 §6.2.3：采集 HTTP 请求耗时（仅 METRICS_ENABLED=true 时累计）。"""
    started = time.perf_counter()
    response = await call_next(request)
    if settings.metrics_enabled:
        route = request.scope.get("route")
        path = getattr(route, "path", None) or request.url.path
        record_http_request(
            request.method, str(path), response.status_code, time.perf_counter() - started
        )
    return response


@app.middleware("http")
async def l2_asset_cache_invalidation_middleware(request: Request, call_next):
    """资产写接口提交后 O(1) 失效 L2 解析缓存（ARCH-005 §4.3 域 2）。

    放在 tenant_context_middleware 内层，确保失效时项目/域上下文仍然有效；
    仅对成功的非只读请求生效。
    """
    response = await call_next(request)
    path = request.url.path
    if (
        request.method not in {"GET", "HEAD", "OPTIONS"}
        and response.status_code < 400
        and path.startswith(
            (
                "/api/v1/models",
                "/api/v1/telemetry-providers",
                "/api/v1/prompts",
                "/api/v1/calibers",
                "/api/v1/capabilities",
                "/api/v1/data-sources",
                "/api/v1/asset-collaboration",
            )
        )
        # A2-05 / P2-06：Prompt 回滚与版本发布均已在事务内按资产作用域精确失效
        # 项目/域/平台缓存，中间件不得再无条件 bump 全部层级。
        and not (
            request.method == "POST"
            and re.fullmatch(
                r"/api/v1/prompts/\d+/(?:rollback|versions)", path
            )
            is not None
        )
    ):
        try:
            # B-07：BaseHTTPMiddleware 子任务会隔离 ContextVar，优先读鉴权依赖写入的
            # Request.state，并以当前上下文兜底，确保 l2_p / l2_d / platform 三层都失效。
            pid = getattr(request.state, "project_id", None)
            did = getattr(request.state, "domain_id", None)
            info = current_project_var.get()
            if info is not None:
                if pid is None:
                    pid = int(info.id)
                if did is None and info.domain_id is not None:
                    did = int(info.domain_id)
            if pid is None:
                pid = current_project_id_var.get()
            if did is None:
                did = current_domain_id_var.get()
            if pid is not None or did is not None:
                await bump_l2_cache_epochs(
                    project_id=int(pid) if pid is not None else None,
                    domain_id=int(did) if did is not None else None,
                    platform=True,
                )
            else:
                await invalidate_current_l2_cache()
        except Exception:
            logger.exception("L2 资产缓存失效失败 path=%s", path)
    elif (
        request.method not in {"GET", "HEAD", "OPTIONS"}
        and response.status_code < 400
        and path.startswith(("/api/v1/cases", "/api/v1/case-flow"))
    ):
        try:
            # B-07：BaseHTTPMiddleware 的 ContextVar 在子任务间隔离，优先读取 Request.state；
            # 兼容旧调用方再回退 ContextVar / current_project_id_var。
            pid = getattr(request.state, "project_id", None)
            if pid is None:
                info = current_project_var.get()
                pid = info.id if info is not None else None
            if pid is None:
                pid = current_project_id_var.get()
            if pid is not None:
                await read_cache.bump_epoch("stats_p", int(pid))
            await read_cache.bump_epoch("overview", "global")
        except Exception:
            logger.exception("用例/晋升统计缓存失效失败 path=%s", path)
    return response


@app.middleware("http")
async def tenant_context_middleware(request: Request, call_next):
    """每个 HTTP 请求独立租户上下文，响应后严格复位，防止连接复用串项目。"""
    tokens = (
        current_project_id_var.set(None),
        current_project_stage_var.set(None),
        current_domain_id_var.set(None),
        current_domain_code_var.set(None),
        current_project_var.set(None),
        current_permissions_var.set(None),
        rls_bypass_var.set(False),
        can_write_domain_var.set(False),
        current_user_id_var.set(None),
    )
    try:
        return await call_next(request)
    finally:
        current_user_id_var.reset(tokens[8])
        can_write_domain_var.reset(tokens[7])
        rls_bypass_var.reset(tokens[6])
        current_permissions_var.reset(tokens[5])
        current_project_var.reset(tokens[4])
        current_domain_code_var.reset(tokens[3])
        current_domain_id_var.reset(tokens[2])
        current_project_stage_var.reset(tokens[1])
        current_project_id_var.reset(tokens[0])


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """为每个请求绑定全链路 request_id，并在响应头回写（最外层中间件）。"""
    incoming = (request.headers.get("X-Request-ID") or "").strip()
    request_id = incoming if _REQUEST_ID_PATTERN.match(incoming) else uuid.uuid4().hex[:16]
    # ServerErrorMiddleware 位于用户中间件外层；异常穿透本中间件后 ContextVar
    # 已被复位，因此必须把已校验的 request_id 固定到 request.state 供 500 使用。
    request.state.request_id = request_id
    started = time.perf_counter()
    with log_context(request_id=request_id):
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        elapsed = time.perf_counter() - started
        if response.status_code >= 500:
            logger.warning(
                "HTTP 请求失败 method=%s path=%s status=%d elapsed=%.3fs",
                request.method,
                request.url.path,
                response.status_code,
                elapsed,
            )
        elif elapsed >= 5.0:
            logger.info(
                "HTTP 慢请求 method=%s path=%s status=%d elapsed=%.3fs",
                request.method,
                request.url.path,
                response.status_code,
                elapsed,
            )
        return response


@app.middleware("http")
async def strip_internal_headers_middleware(request: Request, call_next):
    """MCP-07：无条件剥离外部请求携带的内部调用通道头。

    审计中的调用通道（mcp / rest）只信任服务端进程内设置的 ContextVar；
    该请求头在此被剥离，外部客户端无法把自己伪装成 MCP 调用。
    """
    strip_channel_header(request)
    return await call_next(request)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.code, "message": exc.message, "path": request.url.path},
    )


def _json_safe(value: Any) -> Any:
    """把校验错误里的异常对象转成字符串，避免 JSONResponse 序列化失败。

    pydantic v2 的 ``ctx`` 会携带原始 ``ValueError`` 实例，直接放进响应会触发
    ``TypeError: Object of type ValueError is not JSON serializable``，最终被
    兜底处理器改写成 500，掩盖真正的 422 语义。
    """
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "code": "VALIDATION_ERROR",
            "message": "参数校验失败",
            "detail": _json_safe(exc.errors()),
            "path": request.url.path,
        },
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = getattr(request.state, "request_id", None)
    if not isinstance(request_id, str) or not _REQUEST_ID_PATTERN.match(request_id):
        request_id = request_id_var.get()
    if not isinstance(request_id, str) or not _REQUEST_ID_PATTERN.match(request_id):
        incoming = (request.headers.get("X-Request-ID") or "").strip()
        request_id = (
            incoming
            if _REQUEST_ID_PATTERN.match(incoming)
            else uuid.uuid4().hex[:16]
        )
    logger.exception(
        "未处理异常: %s %s request_id=%s", request.method, request.url.path, request_id
    )
    message = f"{type(exc).__name__}: {exc}" if settings.debug else "服务器内部错误"
    content: dict[str, Any] = {
        "code": "INTERNAL_ERROR",
        "message": message,
        "request_id": request_id,
    }
    return JSONResponse(
        status_code=500, content=content, headers={"X-Request-ID": request_id}
    )


app.include_router(api_router, prefix=settings.api_prefix)


@app.get("/docs", include_in_schema=False)
async def docs_redirect() -> Response:
    """兼容旧链接：Swagger 文档已迁移到 /api/v1/docs（生产默认关闭）。"""
    if not _docs_enabled:
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "Not Found"})
    return RedirectResponse(url=f"{settings.api_prefix}/docs")


@app.get("/redoc", include_in_schema=False)
async def redoc_redirect() -> Response:
    """兼容旧链接：ReDoc 文档已迁移到 /api/v1/redoc（生产默认关闭）。"""
    if not _docs_enabled:
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "Not Found"})
    return RedirectResponse(url=f"{settings.api_prefix}/redoc")


@app.get("/health", tags=["系统"], summary="健康检查")
async def health() -> dict:
    """公开存活探针：仅返回 status，不暴露内部组件细节（详情见需鉴权的 /api/v1/ops/health）。

    R2 FINAL-11：附带 ``redis_mode``（redis / fallback）观测字段，便于发现控制面
    长期处于进程内降级；``status`` 仍只反映数据库健康语义，不影响探针。
    """
    from sqlalchemy import text

    db_ok = True
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "redis_mode": control_store.redis_mode}


@app.get("/health/live", tags=["系统"], summary="存活探针（零外部 IO）")
async def health_live() -> dict:
    """K8s Liveness：仅校验进程事件循环存活，绝不查 DB/Valkey。"""
    return {"status": "ok"}


@app.get("/health/ready", tags=["系统"], summary="就绪探针（PG + Valkey + 摘流态）")
async def health_ready() -> Response:
    """K8s Readiness：依赖不可用或 SIGTERM 摘流时返回 503（不暴露内部细节）。"""
    from sqlalchemy import text

    if is_shutting_down():
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    db_ok = True
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    redis_ok = await control_store.ping()
    if db_ok and redis_ok and not is_shutting_down():
        return JSONResponse(status_code=200, content={"status": "ready"})
    return JSONResponse(status_code=503, content={"status": "not_ready"})


@app.get("/metrics", include_in_schema=False)
async def metrics_endpoint() -> Response:
    """ARCH-005 §6.2.3：Prometheus 文本指标（Nginx 默认阻断公网访问）。"""
    if not settings.metrics_enabled:
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "Not Found"})
    return Response(
        content=await render_metrics(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


# MCP Streamable HTTP 端点（/mcp）。必须放在其余路由之后，内部子应用挂在
# 根路径以避免 Mount 尾斜杠导致的 307 重定向。
mount_mcp(app)
