"""全局配置：基于 pydantic-settings，从环境变量 / .env 读取。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 后端根目录（agent_eval/core/config.py 向上两级），用于定位 .env，
# 避免从仓库根目录或其它工作目录启动时读不到 backend/.env。
_BACKEND_DIR = Path(__file__).resolve().parents[2]
# 先读 backend/.env，再用当前工作目录的 .env 覆盖；真实环境变量始终优先。
_ENV_FILES = (str(_BACKEND_DIR / ".env"), ".env")


def _normalize_ssl_query(url: str, driver: str) -> str:
    """在 asyncpg (ssl=) 与 psycopg/libpq (sslmode=) 之间自动转换 TLS 查询参数。"""
    parts = urlsplit(url)
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    keys = {k.lower() for k, _ in pairs}
    changed = False
    new_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        kl = k.lower()
        if driver == "asyncpg" and kl == "sslmode":
            changed = True
            if "ssl" not in keys:
                new_pairs.append(("ssl", v))
                keys.add("ssl")
        elif driver in {"psycopg", "psycopg2"} and kl == "ssl":
            changed = True
            if "sslmode" not in keys:
                new_pairs.append(("sslmode", v))
                keys.add("sslmode")
        else:
            new_pairs.append((k, v))
    if not changed:
        return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(new_pairs), parts.fragment))


def _with_driver(url: str, driver: str) -> str:
    """把 PostgreSQL 连接串统一成指定驱动的形式，并兼容 SSL 参数差异。"""
    target = f"postgresql+{driver}://"
    rewritten = url
    if url.startswith(target):
        rewritten = url
    elif url.startswith("postgresql://"):
        rewritten = target + url[len("postgresql://") :]
    else:
        for current in ("asyncpg", "psycopg", "psycopg2"):
            prefix = f"postgresql+{current}://"
            if url.startswith(prefix):
                rewritten = target + url[len(prefix) :]
                break
    return _normalize_ssl_query(rewritten, driver)


class Settings(BaseSettings):
    """应用配置。所有字段均可通过同名（大小写不敏感）环境变量覆盖。"""

    model_config = SettingsConfigDict(
        env_file=_ENV_FILES,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- 应用 ----------
    app_name: str = "企业级 AI Agent 自动化评测平台"
    app_env: str = "dev"
    debug: bool = True
    host: str = "0.0.0.0"
    port: int = 8000
    api_prefix: str = "/api/v1"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    # 生产环境是否开放 /api/v1/docs（默认关闭，P3-07）；非生产环境始终开放
    api_docs_enabled: bool = False
    # ARCH-005 §6.2.3：容器可观测性开关（JSON 结构化日志 / Prometheus 文本指标）。
    log_format: str = "text"
    metrics_enabled: bool = False

    # ---------- 统一日志输出与定时清理 ----------
    # 日志根目录；容器部署统一注入 /data/logs；设为空字符串 "" 时仅输出 stdout。
    log_dir: str = str(_BACKEND_DIR / "logs")
    # 基础日志级别（DEBUG / INFO / WARNING / ERROR）；debug=True 时至少 DEBUG。
    log_level: str = "INFO"
    # 显式服务目录/文件前缀（api / worker-qa / worker-dev / cron / init-db）；
    # 未设置时由 app_role + worker_stage_filter 自动推导。
    log_service_name: str = ""
    # 单日志分片文件大小上限（默认 100MB）。
    log_file_max_bytes: int = 100 * 1024 * 1024
    # 是否同步拆分一份 WARNING 及以上级别的 *-error-*.log。
    log_error_split_enabled: bool = True
    # 是否开启 cron 定时日志清理。
    log_cleanup_enabled: bool = True
    # 历史日志保留天数（默认 14 天）。
    log_retention_days: int = 14
    # 次日自动 gzip 压缩天数阈值（>=1 启用，0 关闭）。
    log_compress_after_days: int = 1
    # 统一日志目录磁盘总占用软上限（默认 2048MB，0 表示不限制）。
    log_max_total_mb: int = 2048
    # 日志清理巡检周期（默认每小时执行一次）。
    log_cleanup_interval_seconds: float = 3600.0

    # ---------- PostgreSQL ----------
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_user: str = "postgres"
    postgres_password: str = "postgres"
    postgres_db: str = "agent_eval"
    postgres_maintenance_db: str = "postgres"
    # ---------- 连接池预算（R2 FINAL-06 对账）----------
    # 单进程峰值 = POOL_SIZE + MAX_OVERFLOW。容器默认 8 + 8 = 16；
    # 进程数 = api×API_WORKERS(2) + worker-qa + worker-dev + cron + db-init = 6 → 常驻峰值 96，
    # 蓝绿双倍发布期 192，均低于 compose 显式配置的 PG max_connections=300（PG 默认 100 已不够！）。
    # 本地开发默认 20 + 10 = 30。
    postgres_pool_size: int = 20
    # 溢出连接数；-1 表示自动取 min(pool_size, 10)
    postgres_max_overflow: int = -1
    postgres_pool_recycle: int = 1800
    database_url: str | None = None
    # ARCH-005 §6.2.2：asyncpg prepared statement 缓存大小。
    # 默认 100；接入 PgBouncer 事务池时设 0（避免跨事务 prepared statement 冲突）。
    postgres_statement_cache_size: int = 100
    # AUDIT-006：运行时事务级 ``lock_timeout``（毫秒，0 = 不限制）。行锁等待超过该时长
    # 的语句以 55P03 失败而不是无限挂起，避免单条慢 I/O 拖死整个 Worker 的续租 / 硬超时收口。
    # 仅作用于运行时异步引擎（随 RLS GUC 一并 ``set_config``，零额外往返），
    # 不影响 ``MIGRATION_DATABASE_URL`` 的 DDL 迁移连接。
    postgres_lock_timeout_ms: int = 5000
    # 迁移专用连接（agenteval_migrator / postgres）；为空时回退 DATABASE_URL。
    migration_database_url: str = ""
    # 运行时低权限业务账号（NOSUPERUSER NOBYPASSRLS），由 db-init 幂等创建并授权。
    db_app_user: str = "agenteval_app"
    db_app_password: str = ""
    # AUDIT-025：独立 Worker（INLINE_WORKER_ENABLED=false）默认要求 Redis 控制面可达，
    # 不可达时启动期 fail-closed（非零退出交由编排器重启）、认领期拒绝认领，严禁静默
    # 降级为进程内槽位造成多 Worker 超卖。仅单元测试 / 内存测试基座显式放行。
    worker_allow_local_control_store: bool = False
    # 启动期强制校验运行时账号不得为 superuser / BYPASSRLS。
    enforce_rls_runtime_check: bool = True
    # 仅本地开发/测试允许无 X-Project-Id 的回退项目（生产必须为空）。
    default_project_code: str = ""

    # ---------- Redis ----------
    redis_url: str = "redis://127.0.0.1:6379/1"
    redis_key_prefix: str = "agenteval:"

    # ---------- 精准只读缓存（ARCH-005 §4 / §7.1）----------
    # 是否开启 ReadCache（无 Valkey/Redis 时自动直穿 PG）。
    cache_enabled: bool = True
    cache_authz_ttl_seconds: int = 60
    cache_asset_ttl_seconds: int = 120
    cache_stats_ttl_seconds: int = 30
    # Worker 进程内 BatchTask.qps_limit 微缓存 TTL（秒）。
    worker_micro_cache_ttl_seconds: float = 5.0

    # ---------- 安全 ----------
    secret_key: str = "change-me-to-a-long-random-secret"
    # 历史旧密钥（逗号分隔的 Fernet 密钥），用于不停机轮换：解密按 主密钥→旧密钥 顺序尝试，
    # 加密永远使用主密钥。为空表示未轮换。注意：本字段的值是 URL-safe base64 的 32 字节密钥，
    # 与 SECRET_KEY（任意长度字符串，内部 sha256 派生）格式不同。
    secret_key_previous: str = ""
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 720
    admin_username: str = "admin"
    admin_password: str = "admin123"
    # 演示账号（qa_viewer 等）统一口令覆盖：为空时使用 seed_demo 内置固定口令。
    # 演示账号只在非生产环境且执行 init_db --demo 时创建，严禁生产启用。
    demo_accounts_password: str = ""

    # ---------- 引擎 ----------
    default_concurrency: int = 3
    default_qps_limit: float = 5.0
    pass_threshold: float = 60.0
    http_timeout_seconds: float = 60.0
    max_turns_hard_limit: int = 20
    repetition_similarity_threshold: float = 0.9
    # ---------- 数据保留与清理 ----------
    # 调用链原始重字段（请求/响应/SSE/工具调用/取数证据）保留天数。
    # 到期只清空重字段，保留每轮 query/final_answer 对话文本。
    trace_retention_days: int = 14
    # 执行记录 + 轻量对话 + 裁判/事实的保留天数。
    execution_retention_days: int = 30
    # 历史批量任务保留天数；仍在启用的周期计划/未来定时任务不受此限制。
    task_retention_days: int = 30
    cleanup_enabled: bool = True
    cleanup_dry_run: bool = True
    # 每日自动清理时刻（服务器本地时间，HH:MM）；默认凌晨低峰。
    cleanup_run_at: str = "03:00"
    cleanup_batch_size: int = 500
    cleanup_max_batches_per_cycle: int = 200
    cleanup_sleep_ms: int = 50
    cleanup_lock_ttl_seconds: float = 3600.0
    # ---------- Trace 冷热剥离（Zstd 落盘） ----------
    # 单执行一个 .json.zst 文件；容器内由命名卷 trace_data 挂载并保持只读根文件系统。
    trace_storage_dir: str = "/data/traces"
    trace_zstd_level: int = 3
    # ARCH-008：Trace 写盘独立线程池并发（2 vCPU 默认 4；4+ vCPU 建议 8~16）。
    trace_write_concurrency: int = 4
    # 落盘不可用时是否回退到 PostgreSQL 内联列（本地开发/测试容错，生产建议 true）。
    trace_inline_fallback: bool = True
    # R2 FINAL-25：读取解压硬上限（字节），超过即中止并抛 TraceStorageError，防止解压炸弹打爆内存
    trace_max_decompressed_bytes: int = 64 * 1024 * 1024
    # 批量导出（任务结果 JSONL / XLSX、多轮报表）按冷盘解压体积切 hydrate 子批的单批预算（字节，
    # 按 JSON 字节数计；驻留内存的 Python 对象通常再膨胀 3~4 倍）。固定 500 条一批在单条 Trace
    # 十几 MB 时会把数 GB 解压结果同时留在内存导致 OOM；估算只读 zstd 帧头，超过预算即切到
    # 下一子批，内存峰值由该值而非条数决定。实测单条 12MB × 200 条：32MB 预算峰值约 360MB。
    export_hydrate_budget_bytes: int = 32 * 1024 * 1024
    # 进程内同时处于「解压回填 → 建行」阶段的导出流上限：多用户并发下载时峰值按并发数叠加，
    # 超出的导出在子批之间排队。json.loads 持有 GIL，并发解压几乎不提速，默认 1 即可；
    # 注意 API 多 worker（--workers N）时实际上限为该值 × N。
    export_hydrate_concurrency: int = 1
    # ARCH-006 P1-3：遥测补丁允许占用的解压预算比例（其余留给主 Trace 重型字段）。
    trace_telemetry_budget_ratio: float = 0.5
    # ARCH-006 P1-3：单轨 raw_payload 序列化体积上限（超出替换为截断摘要）。
    trace_telemetry_track_raw_bytes: int = 1_000_000
    # ARCH-006 P1-3：单次查询 rows 落盘上限（保留完整 row_count 并标注截断）。
    trace_telemetry_max_rows: int = 200
    # ---------- ARCH-006 外部调用链异步回填 ----------
    # 阶段 B 扫描间隔：默认 8s；测试可调大避免后台任务干扰。
    telemetry_backfill_interval_seconds: float = 8.0
    telemetry_backfill_batch_size: int = 50
    # 单条异步回填的硬超时（插件/底座异常不得拖垮 cron）。
    telemetry_async_timeout_seconds: float = 30.0
    # ARCH-008：单次遥测客户端内部最大连接数（仅约束单次插件调用内的子请求并发）。
    telemetry_client_max_connections: int = 20
    # ARCH-008：阶段 B 异步回填并发度（受 provider_slot 与锁截止时间双重保护）。
    # 真正的底座保护是各 Provider 自身的 max_concurrency（默认 20）；这里是跨底座的
    # 进程级上限。批量重拉一个上千条的批次时 4 会把回填拖到十几分钟，默认放宽到 8。
    telemetry_backfill_concurrency: int = 8
    # 默认同步阶段超时（provider 未显式配置时兜底）。
    telemetry_default_sync_timeout_seconds: float = 3.0
    # 手工重拉冷却秒数（同一执行防刷）。
    telemetry_refresh_cooldown_seconds: float = 10.0
    # DEV 项目 PERSONAL 环境超过该天数未使用则自动归档。
    dev_env_archive_days: int = 14
    # 统计接口（/stats/facts、/stats/overview）默认时间窗（天）：不传时间参数时
    # 只统计近 N 天，避免全库无界聚合随执行量线性变慢；显式传 since/until
    # 或 all_time=true 可覆盖（前端提供「全部」选项）。
    stats_default_window_days: int = 30
    schedule_poll_interval_seconds: float = 15.0
    # 是否启动后台定时派发循环。测试环境可关闭，避免跨测试 app 生命周期的
    # 全局调度器 tick 干扰手工启动/恢复断言。
    schedule_dispatcher_enabled: bool = True
    # 运行中任务刷新并发/QPS/重试配置的间隔（秒）
    task_runtime_refresh_seconds: float = 5.0
    # 任务运行锁 TTL：多实例下实例崩溃后锁自然过期，允许其他实例接管续做
    task_run_lock_ttl_seconds: float = 60.0

    # ---------- Phase 3：进程角色、用例级抢占与软排空 ----------
    # 同一镜像四角色：api / worker / cron / init-db（由 docker-entrypoint.sh 映射）
    app_role: str = "api"
    app_version: str = "dev"
    api_workers: int = 2
    # 仅开发/测试/单机演示允许 API 进程内联消费 QUEUED；生产 compose 显式关闭。
    inline_worker_enabled: bool = True
    # Worker 身份与池类型：QA / DEV / ALL
    worker_id: str = ""
    worker_stage_filter: str = "ALL"
    # ---- ARCH-008：Worker 容量自动推导（硬上限 + 无 cgroup 安全回退 + 一次性回滚）----
    # auto：按 cgroup v2/v1 内存与 nofile 推导；fixed：直接使用硬上限，便于应急回滚。
    worker_capacity_mode: str = "auto"
    # 绝对硬上限（auto / fixed / fallback 均不可超过）
    worker_max_concurrency: int = 500
    # 读不到有效 cgroup 内存上限时的安全默认值（避免无限流误跑 500）
    worker_fallback_concurrency: int = 20
    # auto 推导下限（仍受 WORKER_MAX_CONCURRENCY 封顶）
    worker_min_concurrency: int = 10
    # 给 Python 运行时/依赖/碎片预留的内存余量（MB）
    worker_memory_headroom_mb: int = 512
    # 单用例内存预算（MB），需按压测 RSS 峰值校准
    worker_per_case_memory_mb: int = 8
    # 单用例占用的 Socket 数估算（对端 + LLM/遥测）
    worker_sockets_per_case: int = 2
    worker_heartbeat_ttl_seconds: float = 45.0
    worker_heartbeat_interval_seconds: float = 10.0
    # 用例级租约：抢占后 60s 到期，后台每 15s 续租一次。
    case_lease_seconds: int = 60
    case_lease_renew_seconds: float = 15.0
    # 单用例硬超时：超时落 ERROR(HARD_TIMEOUT)，保留已完成轮次 Trace。
    case_hard_timeout_seconds: int = 1200
    # 孤儿租约回收：最多重排 2 次，超过收口 ERROR(WORKER_LOST)。
    case_max_reclaims: int = 2
    # 空闲 Worker 轮询 QUEUED 的间隔（Redis 唤醒缺失时的兜底）。
    worker_poll_interval_seconds: float = 2.0
    # 环境级并发上限（deprecated）：仅作旧配置兼容与兜底，实际抢占已下沉至
    # environment.max_concurrency（ARCH-008）。新部署应保持默认值，不再依赖该字段。
    environment_concurrency_limit: int = 10
    # 调试入口（单条用例调试 / 调试发送消息 / 同域代理调试）借用项目 + 环境槽位时的
    # 最长等待秒数；超时返回 429。0 表示不等待、满额立即拒绝。
    debug_slot_wait_seconds: float = 5.0
    # Redis 并发槽位 TTL：Worker 每 15s 同步续期；进程崩溃后最多 90s 自动释放。
    concurrency_slot_ttl_seconds: int = 90
    # ARCH-005 Fix-4：Valkey 可达但连续 >=3 次槽位丢失时的分级策略。
    # WARN（默认）：继续完成当前长耗时用例；YIELD：取消在途协程并安全让出重排。
    slot_loss_policy: str = "WARN"

    # ---------- SSRF 防护（P0-04）----------
    # 总开关：false（默认）= 完全关闭 loopback / private / link-local / reserved 网段拦截
    # （仍保留 http/https 与嵌入凭据等 URL 语法校验）；true = 按策略拦截。
    # 关闭后平台可访问 7.x / 10.x 等内网地址；生产环境应按需显式设置为 true。
    ssrf_guard_enabled: bool = False
    # 显式放行的内网网段 / 主机名（逗号分隔）。生产默认空 = 禁止一切 loopback/private/
    # link-local 目标；开发/测试环境用于放行本地 mock server 或合法内网被测环境。
    ssrf_allowlist_cidrs: str = ""
    ssrf_allowlist_hosts: str = ""

    # ---------- 登录防爆破（P2-14）----------
    # 同一 IP 在窗口内的最大登录尝试次数（0 = 不限制）；超出返回 429
    login_ip_rate_limit: int = 20
    login_ip_window_seconds: int = 60
    # 同一 IP+username 在窗口内的最大失败次数（0 = 不限制）
    login_ip_user_failures: int = 5
    login_ip_user_window_seconds: int = 600
    # 仅当直连对端地址属于这些网段（逗号分隔 CIDR）时才信任 X-Forwarded-For / X-Real-IP；
    # 为空表示不经过可信反代，一律使用直连地址作为客户端 IP。
    trusted_proxy_cidrs: str = ""

    # ---------- 自助注册防刷（ARCH-001 §6.1）----------
    # 注册模式：OPEN / APPROVAL / INVITE_ONLY / DISABLED
    registration_mode: str = "OPEN"
    # 同一 IP 在窗口内的最大注册次数（0 = 不限制）；超出返回 429
    register_ip_rate_limit: int = 10
    register_ip_window_seconds: int = 3600
    # 同一 IP 在窗口内的最大邀请码兑换次数（0 = 不限制）
    invite_redeem_ip_rate_limit: int = 20
    invite_redeem_ip_window_seconds: int = 600
    # 超管全局令牌最长有效期（天）
    global_token_max_days: int = 365
    global_token_default_days: int = 30

    # ---------- ARCH-009 统一审批 ----------
    # 审批单默认有效期（天）；CASE_* / USER_REGISTRATION 默认不过期
    approval_ttl_days: int = 14
    # Cron 过期扫描间隔（秒）
    approval_expiry_interval_seconds: float = 300.0

    # ---------- LLM JSON 输出修复重试 ----------
    # 模型返回 200 但内容不是约定的标准化 JSON（Markdown 代码块 / 噪声 / 缺字段）时，
    # 额外携带纠错反馈重试的次数；总调用次数 = 1 + llm_json_retry_attempts。
    llm_json_retry_attempts: int = 2
    # 每次重试前的基准退避秒数（指数递增并带随机抖动，上限 8s）
    llm_json_retry_backoff_seconds: float = 1.0
    # ---------- LLM 熔断与调用上限（R2 FINAL-16）----------
    # 按 (base_url, model_name) 维度的进程级熔断器：连续 N 次传输/5xx 失败后熔断，快速失败
    llm_circuit_failure_threshold: int = 5
    # 熔断冷却秒数，到期后半开探测恢复
    llm_circuit_cooldown_seconds: float = 60.0
    # 单次 LLM 调用传输层重试上限（模型配置 max_retries 超过该值按该值截断），消除三层重试雪崩
    llm_max_retries_cap: int = 3
    # ARCH-008：单 Worker 裁判 LLM 最大并发（0 表示不限制），削峰防止集中返回击穿网关。
    llm_judge_max_concurrency: int = 16
    # 发往模型的历史总字符上限：超长对话按「保留 system + 最近消息」裁剪
    llm_max_prompt_chars: int = 120_000
    # OpenCode Serve 允许访问的工作目录白名单（逗号分隔绝对路径）；为空表示不限制目录范围（仍校验规范化）
    opencode_allowed_directories: str = ""

    # ---------- MCP（Streamable HTTP；生产强制用户绑定令牌）----------
    # 是否启用并挂载 /mcp 端点
    mcp_enabled: bool = True
    # Streamable HTTP 端点路径（无尾斜杠，避免 POST /mcp 被 307 重定向）
    mcp_path: str = "/mcp"
    # 可选静态鉴权令牌（非空时 /mcp 强制校验 Authorization: Bearer <token>）
    mcp_auth_token: str = ""
    # 本地开发兼容：允许无 PAT 的受控内网调用（生产必须 false）
    mcp_allow_dev_bypass: bool = False
    # 内部调用 /api/v1 的账号；留空回退 admin_username（严禁日志打印密码）
    mcp_username: str = ""
    mcp_password: str = ""
    # 内部调用超时（兼容沙盒试跑、判分自检、数据清理与 AI 草稿）
    mcp_internal_timeout_seconds: float = 120.0
    # 原始报文与 JSONL 导出片段单次返回上限（字节）
    mcp_raw_max_bytes: int = 16384
    # xlsx 下载链接基址（可选）：留空回退 report_base_url。
    # 无 Nginx 反代时建议填后端可达地址（如 http://<服务器内网IP>:8000），
    # 否则纯静态前端地址下的 /api/v1/... 链接可能无法落到后端。
    mcp_download_base_url: str = ""

    # ---------- Mock ----------
    mock_llm_base_url: str = "http://127.0.0.1:8001/v1"
    mock_target_base_url: str = "http://127.0.0.1:8002"
    # 取数执行器 Mock（示范数据源 MOCK-CYPHER-TOOL 指向的地址）
    mock_capability_base_url: str = "http://127.0.0.1:8003"

    # ---------- 报表导出 ----------
    # Excel 报表中「执行号 / Trace UID」超链接的平台基址（前端站点根地址）。
    # 链接形如 {report_base_url}/trace?execution={id}；留空则不生成超链接。
    report_base_url: str = "http://localhost:5173"
    # 压线通过阈值：判分通过但总分低于该值的用例进入问题清单（风险类型=压线通过）。
    report_borderline_score: float = 70.0
    # 「近 N 次通过率(全库)」窗口：该用例在所有任务中的最近 N 次执行。
    report_near_history_count: int = 10

    # ---------- 派生属性 ----------
    DEFAULT_SECRET_KEY: ClassVar[str] = "change-me-to-a-long-random-secret"
    DEFAULT_ADMIN_PASSWORD: ClassVar[str] = "admin123"
    _WEAK_PASSWORDS: ClassVar[frozenset[str]] = frozenset(
        {"admin123", "password", "123456", "12345678", "admin", "qwerty"}
    )

    @model_validator(mode="after")
    def _validate_production_guardrails(self) -> Settings:
        """P2-10：生产环境启动前阻断默认密钥 / 弱口令 / DEBUG，任何进程角色（api / worker / cron）一致生效。"""
        if not self.is_production:
            return self
        problems: list[str] = []
        secret = (self.secret_key or "").strip()
        if secret == self.DEFAULT_SECRET_KEY or len(secret) < 32:
            problems.append("SECRET_KEY 不能使用默认值且长度不得少于 32 字符")
        password = (self.admin_password or "").strip()
        if password == self.DEFAULT_ADMIN_PASSWORD or len(password) < 8 or password.lower() in self._WEAK_PASSWORDS:
            problems.append("ADMIN_PASSWORD 不能使用默认值或少于 8 位的弱口令")
        if self.debug:
            problems.append("生产环境禁止开启 DEBUG")
        if problems:
            raise ValueError("生产环境配置校验失败: " + "; ".join(problems))
        return self

    @model_validator(mode="after")
    def _validate_logging_settings(self) -> Settings:
        """日志保留/压缩/磁盘上限的边界校验，避免误配置导致日志被立即清空或无限膨胀。"""
        if self.log_retention_days < 1:
            raise ValueError("LOG_RETENTION_DAYS 必须 >= 1")
        if self.log_compress_after_days < 0:
            raise ValueError("LOG_COMPRESS_AFTER_DAYS 必须 >= 0")
        if self.log_max_total_mb < 0:
            raise ValueError("LOG_MAX_TOTAL_MB 必须 >= 0")
        if self.log_file_max_bytes < 1024:
            raise ValueError("LOG_FILE_MAX_BYTES 必须 >= 1024")
        if self.log_cleanup_interval_seconds < 1.0:
            raise ValueError("LOG_CLEANUP_INTERVAL_SECONDS 必须 >= 1.0")
        return self

    @model_validator(mode="after")
    def _validate_concurrency_settings(self) -> Settings:
        """ARCH-008：并发与容量参数边界校验，避免误配置突破安全下限。"""
        if self.worker_max_concurrency < 1:
            raise ValueError("WORKER_MAX_CONCURRENCY 必须 >= 1")
        if self.worker_fallback_concurrency < 1:
            raise ValueError("WORKER_FALLBACK_CONCURRENCY 必须 >= 1")
        if self.worker_min_concurrency < 1:
            raise ValueError("WORKER_MIN_CONCURRENCY 必须 >= 1")
        if self.worker_memory_headroom_mb < 0:
            raise ValueError("WORKER_MEMORY_HEADROOM_MB 必须 >= 0")
        if self.worker_per_case_memory_mb < 1:
            raise ValueError("WORKER_PER_CASE_MEMORY_MB 必须 >= 1")
        if self.worker_sockets_per_case < 1:
            raise ValueError("WORKER_SOCKETS_PER_CASE 必须 >= 1")
        if self.trace_write_concurrency < 1:
            raise ValueError("TRACE_WRITE_CONCURRENCY 必须 >= 1")
        if self.telemetry_client_max_connections < 1:
            raise ValueError("TELEMETRY_CLIENT_MAX_CONNECTIONS 必须 >= 1")
        if self.telemetry_backfill_concurrency < 1:
            raise ValueError("TELEMETRY_BACKFILL_CONCURRENCY 必须 >= 1")
        if self.llm_judge_max_concurrency < 0:
            raise ValueError("LLM_JUDGE_MAX_CONCURRENCY 必须 >= 0")
        if self.environment_concurrency_limit < 1:
            raise ValueError("ENVIRONMENT_CONCURRENCY_LIMIT 必须 >= 1")
        if self.debug_slot_wait_seconds < 0:
            raise ValueError("DEBUG_SLOT_WAIT_SECONDS 必须 >= 0")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"prod", "production"}

    @property
    def resolved_postgres_max_overflow(self) -> int:
        """实际生效的溢出连接数：``POSTGRES_MAX_OVERFLOW=-1`` 时取 min(pool_size, 10)。"""
        if self.postgres_max_overflow < 0:
            return min(self.postgres_pool_size, 10)
        return self.postgres_max_overflow

    @property
    def normalized_stage_filter(self) -> str:
        value = (self.worker_stage_filter or "ALL").strip().upper()
        return value if value in {"QA", "DEV", "ALL"} else "ALL"

    @property
    def normalized_slot_loss_policy(self) -> str:
        """槽位丢失策略：仅 WARN / YIELD，非法值 Fail-Safe 回退 WARN。"""
        value = (self.slot_loss_policy or "WARN").strip().upper()
        return value if value in {"WARN", "YIELD"} else "WARN"

    @property
    def normalized_worker_capacity_mode(self) -> str:
        """Worker 容量模式：仅 auto / fixed，非法值 Fail-Safe 回退 auto。"""
        value = (self.worker_capacity_mode or "auto").strip().lower()
        return value if value in {"auto", "fixed"} else "auto"

    @property
    def is_api_role(self) -> bool:
        return (self.app_role or "api").strip().lower() == "api"

    @property
    def is_worker_role(self) -> bool:
        return (self.app_role or "").strip().lower() == "worker"

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def async_database_url(self) -> str:
        """应用运行时使用的异步 URL（asyncpg）。"""
        if self.database_url:
            return _with_driver(self.database_url, "asyncpg")
        password = quote_plus(self.postgres_password)
        user = quote_plus(self.postgres_user)
        return (
            f"postgresql+asyncpg://{user}:{password}@{self.postgres_host}:{self.postgres_port}"
            f"/{self.postgres_db}"
        )

    @property
    def sync_database_url(self) -> str:
        """Alembic / 建库脚本使用的同步 URL（psycopg 3）。"""
        if self.database_url:
            return _with_driver(self.database_url, "psycopg")
        password = quote_plus(self.postgres_password)
        user = quote_plus(self.postgres_user)
        return (
            f"postgresql+psycopg://{user}:{password}@{self.postgres_host}:{self.postgres_port}"
            f"/{self.postgres_db}"
        )

    @property
    def sync_migration_database_url(self) -> str:
        """迁移专用同步 URL：优先 MIGRATION_DATABASE_URL，未配置回退运行时 URL。"""
        if self.migration_database_url.strip():
            return _with_driver(self.migration_database_url.strip(), "psycopg")
        return self.sync_database_url

@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
