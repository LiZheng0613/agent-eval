#!/bin/sh
set -eu

MODE="${1:-api}"

validate_prod_security() {
    env_lower="$(printf '%s' "${APP_ENV:-dev}" | tr '[:upper:]' '[:lower:]')"
    if [ "${env_lower}" = "prod" ] || [ "${env_lower}" = "production" ]; then
        if [ -z "${SECRET_KEY:-}" ] || [ "${SECRET_KEY}" = "change-me-to-a-long-random-secret" ]; then
            echo "[ERROR] APP_ENV=${APP_ENV} 下必须配置强随机 SECRET_KEY，拒绝使用默认密钥启动。" >&2
            exit 1
        fi
        if [ "${ADMIN_PASSWORD:-}" = "admin123" ]; then
            echo "[WARN] 检测到生产环境仍配置了默认 ADMIN_PASSWORD，请尽快修改管理员密码。" >&2
        fi
        if [ "${INLINE_WORKER_ENABLED:-false}" = "true" ] && [ "${API_WORKERS:-1}" -gt 1 ] 2>/dev/null; then
            echo "[ERROR] 生产环境 API_WORKERS>1 时禁止 INLINE_WORKER_ENABLED=true：会绕过 Worker 池配额与软排空。" >&2
            exit 1
        fi
        if [ -n "${DEFAULT_PROJECT_CODE:-}" ]; then
            echo "[ERROR] 生产环境禁止配置 DEFAULT_PROJECT_CODE：会导致缺 Header 请求回退到默认项目。" >&2
            exit 1
        fi
        if [ "${MCP_ALLOW_DEV_BYPASS:-false}" = "true" ]; then
            echo "[ERROR] 生产环境禁止开启 MCP_ALLOW_DEV_BYPASS：MCP 必须使用项目级 PAT。" >&2
            exit 1
        fi
    fi
}

wait_for_db() {
    if [ "${WAIT_FOR_DB:-true}" != "true" ]; then
        return 0
    fi
    timeout_sec="${WAIT_FOR_DB_TIMEOUT:-60}"
    probe_mode="${1:-target}"
    echo "[INFO] 等待 PostgreSQL 就绪（mode=${probe_mode}, 最长 ${timeout_sec}s）..."
    python - "${timeout_sec}" "${probe_mode}" <<'PY'
import sys, time
import psycopg
from sqlalchemy.engine import make_url
from agent_eval.core.config import settings

timeout = int(sys.argv[1])
probe_mode = sys.argv[2]
raw_url = (
    settings.sync_migration_database_url
    if probe_mode == "init"
    else settings.sync_database_url
)
target = make_url(raw_url).set(drivername="postgresql")
candidates = [target.render_as_string(hide_password=False)]
if probe_mode == "init":
    # init-db / init-demo 阶段目标库可能尚未创建，允许回退探测维护库
    maint = target.set(database=settings.postgres_maintenance_db)
    maint_str = maint.render_as_string(hide_password=False)
    if maint_str not in candidates:
        candidates.append(maint_str)

deadline = time.monotonic() + timeout
last_err = None
while time.monotonic() < deadline:
    for conn_str in candidates:
        try:
            with psycopg.connect(conn_str, connect_timeout=3) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
            print("[INFO] PostgreSQL 已就绪")
            sys.exit(0)
        except Exception as exc:
            last_err = exc
    time.sleep(2)

print(f"[ERROR] 等待 PostgreSQL 超时 ({timeout}s): {last_err}", file=sys.stderr)
sys.exit(1)
PY
}

case "${MODE}" in
    api)
        validate_prod_security
        if [ "${AUTO_INIT_DB:-false}" = "true" ]; then
            wait_for_db init
            echo "[INFO] AUTO_INIT_DB=true，执行数据库初始化与迁移..."
            if [ "${INIT_DEMO_DATA:-false}" = "true" ]; then
                python -m agent_eval.db.init_db --demo
            else
                python -m agent_eval.db.init_db
            fi
        else
            wait_for_db target
            if [ "${AUTO_MIGRATE:-false}" = "true" ]; then
                echo "[INFO] AUTO_MIGRATE=true，执行 Alembic 迁移..."
                alembic upgrade head
            fi
        fi
        # Phase 3：API 进程只承载 HTTP/MCP，多 worker 并发；执行由 worker-qa/dev 消费 QUEUED。
        # R2 FINAL-32：优雅停机等待在途请求完成（默认 45s，需小于 compose stop_grace_period=60s）。
        exec python -m uvicorn agent_eval.main:app \
            --host "${HOST:-0.0.0.0}" \
            --port "${PORT:-8000}" \
            --workers "${API_WORKERS:-2}" \
            --proxy-headers \
            --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}" \
            --timeout-graceful-shutdown "${UVICORN_GRACEFUL_SHUTDOWN:-45}"
        ;;
    worker)
        validate_prod_security
        wait_for_db target
        exec python -m agent_eval.worker_main
        ;;
    cron)
        validate_prod_security
        wait_for_db target
        exec python -m agent_eval.cron_main
        ;;
    init-db)
        validate_prod_security
        wait_for_db init
        exec python -m agent_eval.db.init_db
        ;;
    init-demo)
        wait_for_db init
        exec python -m agent_eval.db.init_db --demo
        ;;
    migrate)
        validate_prod_security
        wait_for_db target
        exec alembic upgrade head
        ;;
    mock-llm)
        exec python -m uvicorn mock_servers.llm_api:app --host 0.0.0.0 --port "${PORT:-8001}"
        ;;
    mock-target)
        exec python -m uvicorn mock_servers.target_api:app --host 0.0.0.0 --port "${PORT:-8002}"
        ;;
    mock-capability)
        exec python -m uvicorn mock_servers.capability_api:app --host 0.0.0.0 --port "${PORT:-8003}"
        ;;
    *)
        exec "$@"
        ;;
esac
