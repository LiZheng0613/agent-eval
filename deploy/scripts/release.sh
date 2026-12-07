#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# 零停机发布 / 升级 / 回滚脚本（Phase 3）
#
# 发布流程（目标 < 20s 返回，不阻塞等待旧长耗时用例）：
#   1. 前置检查 + 秒级备份 PG 元数据库（Trace 已外置，不需要备份大字段）
#   2. db-init 执行前向兼容迁移
#   3. API 蓝绿：拉起 ae-api-${TAG} → 探活 → 原子改写 upstream_api.inc →
#      nginx -s reload → 停止旧 API 容器
#   4. Worker 并存软排空：拉起 ae-worker-qa/dev-${TAG} → 等待心跳注册 →
#      ops_cli drain-old 写 DRAINING → 脚本立即返回，旧 Worker 在后台把在途
#      用例跑完自然退出（绝不 cancel）
#   5. 更新 cron 与 frontend
#
# 用法：
#   ./deploy/scripts/release.sh deploy --version v1.3.0
#   ./deploy/scripts/release.sh deploy --version v1.3.0 --build
#   ./deploy/scripts/release.sh rollback --version v1.2.0
#   ./deploy/scripts/release.sh status
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${ENV_FILE:-${ROOT_DIR}/.env.docker}"
HISTORY_FILE="${ROOT_DIR}/deploy/.release-history"
UPSTREAM_FILE="${ROOT_DIR}/deploy/nginx/upstream_api.inc"

ACTION="${1:-deploy}"
shift || true

TARGET_VERSION=""
OFFLINE_BUNDLE=""
EXTERNAL_DB="false"
DEMO_MODE="false"
SKIP_BACKUP="false"
PULL_IMAGES="false"
BUILD_LOCAL="false"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-20}"
API_HEALTH_TIMEOUT="${API_HEALTH_TIMEOUT:-20}"
WORKER_READY_TIMEOUT="${WORKER_READY_TIMEOUT:-10}"

usage() {
    cat <<'EOF'
用法: deploy/scripts/release.sh <deploy|rollback|status> [选项]

选项:
  --env-file <path>          环境变量文件路径（默认: ./.env.docker）
  --version <tag>            目标发布或回滚的版本号
  --offline-bundle <tar.gz>  从离线镜像包加载镜像（自动校验同名 .sha256）
  --pull                     从镜像仓库拉取目标版本镜像
  --build                    本机直接构建镜像（开发 / 单机源码发布）
  --external-db              使用外部托管 PostgreSQL / Redis
  --demo                     启用内置 Mock 演示模式
  --skip-backup              跳过发版前数据库备份
  -h, --help                 显示帮助

环境变量（预检覆盖开关）:
  POOL_BUDGET_OVERRIDE=true        连接池预算超过 PG max_connections 时仅告警不拦截（R2 FINAL-06）
  CONFIRM_SCHEMA_DOWNGRADE=true    回滚时数据库 schema 领先于目标版本仍继续（R2 FINAL-34，expand-only 迁移）
  POSTGRES_MAX_CONNECTIONS         PostgreSQL max_connections（默认 300，与 compose postgres command 一致）
EOF
}

# 读取 KEY=VALUE 形式的环境文件：支持未加引号的空格、成对引号、注释与 CRLF，
# 且不执行 $()/反引号内容（比 source 更安全）。
load_env_file() {
    local file="$1" line key value
    [[ -f "${file}" ]] || return 0
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        if [[ -z "${line}" || "${line}" == \#* ]]; then
            continue
        fi
        line="${line#export }"
        if [[ "${line}" != *=* ]]; then
            continue
        fi
        key="${line%%=*}"
        value="${line#*=}"
        key="${key%"${key##*[![:space:]]}"}"
        if [[ ! "${key}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            continue
        fi
        if [[ "${value}" == \"*\" && "${value}" == *\" ]]; then
            value="${value:1:${#value}-2}"
        elif [[ "${value}" == \'*\' && "${value}" == *\' ]]; then
            value="${value:1:${#value}-2}"
        fi
        export "${key}=${value}"
    done < "${file}"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --env-file) ENV_FILE="$2"; shift 2 ;;
        --version) TARGET_VERSION="$2"; shift 2 ;;
        --offline-bundle) OFFLINE_BUNDLE="$2"; shift 2 ;;
        --pull) PULL_IMAGES="true"; shift ;;
        --build) BUILD_LOCAL="true"; shift ;;
        --external-db) EXTERNAL_DB="true"; shift ;;
        --demo) DEMO_MODE="true"; shift ;;
        --skip-backup) SKIP_BACKUP="true"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "[ERROR] 未知参数: $1" >&2; usage >&2; exit 1 ;;
    esac
done

if [[ ! -f "${ENV_FILE}" ]]; then
    echo "[ERROR] 未找到环境变量文件: ${ENV_FILE}" >&2
    echo "请先执行: cp deploy/.env.docker.example .env.docker && chmod 600 .env.docker" >&2
    exit 1
fi

load_env_file "${ENV_FILE}"

# Demo 叠加层显式使用 APP_ENV=dev；蓝绿容器由 docker run 独立启动，不经过
# compose 的 environment 合并，必须与叠加层保持一致，否则演示环境会误触发
# 生产环境的弱口令/密钥校验而启动失败。
RUNTIME_APP_ENV="${APP_ENV:-prod}"
if [[ "${DEMO_MODE}" == "true" ]]; then
    RUNTIME_APP_ENV="dev"
fi

if [[ -n "${TARGET_VERSION}" ]]; then
    export APP_VERSION="${TARGET_VERSION}"
fi
CURRENT_VERSION="${APP_VERSION:-latest}"
RELEASE_SUFFIX="${RELEASE_SUFFIX:-$(date +%Y%m%d%H%M%S)}"
NEW_API_CONTAINER="ae-api-${CURRENT_VERSION}-${RELEASE_SUFFIX}"
NEW_WORKER_QA_CONTAINER="ae-worker-qa-${CURRENT_VERSION}-${RELEASE_SUFFIX}"
NEW_WORKER_DEV_CONTAINER="ae-worker-dev-${CURRENT_VERSION}-${RELEASE_SUFFIX}"
COMPOSE_PROJECT="${COMPOSE_PROJECT_NAME:-agent-eval}"
TRACE_VOLUME="${COMPOSE_PROJECT}_trace_data"
IMAGE_PREFIX="${IMAGE_REGISTRY:-agent-eval}"
# 蓝绿容器由 docker run 独立启动，不经过 compose 的 environment 合并，
# 必须显式补齐运行时低权限库/Redis 连接串，避免回退成超管或 localhost。
RUNTIME_DATABASE_URL="${DATABASE_URL:-postgresql+asyncpg://${DB_APP_USER:-agenteval_app}:${DB_APP_PASSWORD:-}@postgres:5432/${POSTGRES_DB:-agent_eval}}"
RUNTIME_REDIS_URL="${REDIS_URL:-redis://:${REDIS_PASSWORD:-}@redis:6379/1}"

# 统一日志宿主机目录：支持相对路径（相对仓库根目录）转绝对路径，避免 docker run -v 报错。
if [[ "${LOG_HOST_DIR:-./logs}" == /* ]]; then
    LOG_HOST_PATH="${LOG_HOST_DIR:-./logs}"
else
    LOG_HOST_RELATIVE="${LOG_HOST_DIR:-./logs}"
    LOG_HOST_RELATIVE="${LOG_HOST_RELATIVE#./}"
    LOG_HOST_PATH="${ROOT_DIR}/${LOG_HOST_RELATIVE}"
fi

ensure_log_dirs() {
    local dir
    mkdir -p "${LOG_HOST_PATH}"
    # 父目录需允许容器内后端用户（UID 10001）创建日志清理锁文件，同时保持可遍历。
    chown 10001:10001 "${LOG_HOST_PATH}" 2>/dev/null || true
    chmod 0775 "${LOG_HOST_PATH}" 2>/dev/null || true
    touch "${LOG_HOST_PATH}/.log_cleanup.lock" 2>/dev/null || true
    chown 10001:10001 "${LOG_HOST_PATH}/.log_cleanup.lock" 2>/dev/null || true
    chmod 0664 "${LOG_HOST_PATH}/.log_cleanup.lock" 2>/dev/null || true
    for dir in api worker-qa worker-dev cron init-db; do
        mkdir -p "${LOG_HOST_PATH}/${dir}"
        # 后端容器以 UID/GID 10001 运行；非 root 执行时退化为可写权限，避免启动失败。
        if ! chown 10001:10001 "${LOG_HOST_PATH}/${dir}" 2>/dev/null; then
            chmod 0777 "${LOG_HOST_PATH}/${dir}" 2>/dev/null || true
        fi
    done
    # 前端 Nginx 以 UID 101 运行，cron（10001）需要跨 UID 归档并原地截断 error.log：
    # 目录 0777（不能加 sticky bit），error.log 文件 0666。
    mkdir -p "${LOG_HOST_PATH}/frontend"
    chmod 0777 "${LOG_HOST_PATH}/frontend" 2>/dev/null || true
    touch "${LOG_HOST_PATH}/frontend/error.log" 2>/dev/null || true
    chmod 0666 "${LOG_HOST_PATH}/frontend/error.log" 2>/dev/null || true
    echo "[INFO] 统一日志目录已就绪: ${LOG_HOST_PATH}"
}

COMPOSE_FILES=(-f "${ROOT_DIR}/docker-compose.yml")
if [[ "${DEMO_MODE}" == "true" ]]; then
    COMPOSE_FILES+=(-f "${ROOT_DIR}/deploy/compose/docker-compose.demo.yml")
elif [[ "${BUILD_LOCAL}" != "true" ]]; then
    COMPOSE_FILES+=(-f "${ROOT_DIR}/deploy/compose/docker-compose.prod.yml")
fi
if [[ "${EXTERNAL_DB}" == "true" ]]; then
    COMPOSE_FILES+=(-f "${ROOT_DIR}/deploy/compose/docker-compose.external-db.yml")
fi
COMPOSE=(docker compose --env-file "${ENV_FILE}" "${COMPOSE_FILES[@]}")

preflight_check() {
    local env_lower
    env_lower="$(printf '%s' "${APP_ENV:-prod}" | tr '[:upper:]' '[:lower:]')"
    if [[ "${DEMO_MODE}" != "true" && ( "${env_lower}" == "prod" || "${env_lower}" == "production" ) ]]; then
        if [[ -z "${SECRET_KEY:-}" || "${SECRET_KEY}" == "change-me-to-a-long-random-secret" ]]; then
            echo "[ERROR] 生产环境拒绝使用默认 SECRET_KEY。" >&2
            exit 1
        fi
        if [[ "${ADMIN_PASSWORD:-}" == CHANGE_ME* ]]; then
            echo "[ERROR] ADMIN_PASSWORD 仍为占位值，请替换后再发布。" >&2
            exit 1
        fi
        if [[ -n "${DEFAULT_PROJECT_CODE:-}" ]]; then
            echo "[ERROR] 生产环境禁止配置 DEFAULT_PROJECT_CODE。" >&2
            exit 1
        fi
        if [[ "${MCP_ALLOW_DEV_BYPASS:-false}" == "true" ]]; then
            echo "[ERROR] 生产环境禁止开启 MCP_ALLOW_DEV_BYPASS。" >&2
            exit 1
        fi
        if [[ "${EXTERNAL_DB}" == "true" ]]; then
            if [[ -z "${DATABASE_URL:-}" || -z "${MIGRATION_DATABASE_URL:-}" || -z "${REDIS_URL:-}" ]]; then
                echo "[ERROR] --external-db 模式必须配置 DATABASE_URL、MIGRATION_DATABASE_URL 与 REDIS_URL。" >&2
                exit 1
            fi
        else
            if [[ -z "${POSTGRES_PASSWORD:-}" || "${POSTGRES_PASSWORD}" == CHANGE_ME* || -z "${DB_APP_PASSWORD:-}" || "${DB_APP_PASSWORD}" == CHANGE_ME* || -z "${REDIS_PASSWORD:-}" || "${REDIS_PASSWORD}" == CHANGE_ME* ]]; then
                echo "[ERROR] 内置数据库模式必须设置非占位的 POSTGRES_PASSWORD、DB_APP_PASSWORD 与 REDIS_PASSWORD。" >&2
                exit 1
            fi
        fi
    fi
    pool_budget_check
    "${COMPOSE[@]}" config --quiet
}

# R2 FINAL-06：连接池预算对账 —— 进程数 × 单进程峰值（pool + overflow）× 蓝绿双倍 必须 < PG max_connections。
pool_budget_check() {
    local default_pool api_pool worker_pool cron_pool max_overflow api_workers
    local api_peak worker_peak cron_peak init_peak peak blue_green pg_max
    default_pool="${POSTGRES_POOL_SIZE:-8}"
    max_overflow="${POSTGRES_MAX_OVERFLOW:--1}"
    if ! [[ "${max_overflow}" =~ ^-?[0-9]+$ ]] || [[ "${max_overflow}" -lt 0 ]]; then
        max_overflow=$(( default_pool < 10 ? default_pool : 10 ))
    fi
    # m-11：按角色独立池大小计算，只有未显式配置时才回退统一 POSTGRES_POOL_SIZE。
    api_pool="${API_POSTGRES_POOL_SIZE:-${default_pool}}"
    worker_pool="${WORKER_POSTGRES_POOL_SIZE:-${default_pool}}"
    cron_pool="${CRON_POSTGRES_POOL_SIZE:-${default_pool}}"
    api_workers="${API_WORKERS:-2}"
    # api×API_WORKERS + worker-qa + worker-dev + cron + db-init，按各自 (pool + overflow) 加权
    api_peak=$(( api_workers * (api_pool + max_overflow) ))
    worker_peak=$(( 2 * (worker_pool + max_overflow) ))
    cron_peak=$(( cron_pool + max_overflow ))
    init_peak=$(( default_pool + max_overflow ))
    peak=$(( api_peak + worker_peak + cron_peak + init_peak ))
    blue_green=$(( peak * 2 ))
    pg_max="${POSTGRES_MAX_CONNECTIONS:-300}"
    echo "[INFO] 连接池预算: api ${api_workers}×(${api_pool}+${max_overflow}) + worker 2×(${worker_pool}+${max_overflow}) + cron (${cron_pool}+${max_overflow}) + db-init (${default_pool}+${max_overflow}) = ${peak} 常驻峰值；蓝绿双倍期 ${blue_green}；PG max_connections=${pg_max}"
    if [[ "${blue_green}" -gt "${pg_max}" ]]; then
        if [[ "${POOL_BUDGET_OVERRIDE:-false}" == "true" ]]; then
            echo "[WARN] 连接池预算 ${blue_green} 超过 PG max_connections=${pg_max}，已通过 POOL_BUDGET_OVERRIDE=true 显式放行。" >&2
        else
            echo "[ERROR] 连接池预算超限：蓝绿双倍期 ${blue_green} > PG max_connections=${pg_max}。" >&2
            echo "        请降低 API/WORKER/CRON_POSTGRES_POOL_SIZE、POSTGRES_MAX_OVERFLOW / API_WORKERS，或提高 POSTGRES_MAX_CONNECTIONS（需重建 postgres 容器）。" >&2
            exit 1
        fi
    fi
}

# R2 FINAL-34：回滚前校验数据库 alembic_version 是否领先于目标镜像的迁移 head。
# 数据库领先（目标版本不认识当前 revision）时，旧代码可能因契约/列变更在线上崩溃，必须显式确认。
rollback_schema_preflight() {
    [[ "${ACTION}" == "rollback" ]] || return 0
    local current_rev target_head known
    if [[ "${EXTERNAL_DB}" == "true" ]]; then
        # 外部托管数据库没有内置 postgres 容器，必须用临时 backend 镜像按
        # MIGRATION_DATABASE_URL 直连读取，不能以“库不可用”为由直接跳过预检。
        if [[ -z "${MIGRATION_DATABASE_URL:-}" ]]; then
            echo "[ERROR] --external-db 回滚预检必须配置 MIGRATION_DATABASE_URL。" >&2
            exit 1
        fi
        if ! docker image inspect "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" >/dev/null 2>&1; then
            echo "[WARN] 目标镜像 ${IMAGE_PREFIX}/backend:${CURRENT_VERSION} 本地不存在，无法查询外部库 alembic_version，跳过回滚 schema 兼容预检。" >&2
            return 0
        fi
        current_rev="$(docker run --rm --entrypoint sh \
            -e MIGRATION_DATABASE_URL="${MIGRATION_DATABASE_URL}" \
            "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" \
            -c "cd /app && alembic current 2>/dev/null" 2>/dev/null | awk 'NR==1 {print $1}' || true)"
    else
        current_rev="$("${COMPOSE[@]}" exec -T postgres psql -U "${POSTGRES_USER:-agenteval}" -d "${POSTGRES_DB:-agent_eval}" \
            -tAc "SELECT version_num FROM alembic_version" 2>/dev/null | tr -d '[:space:]' || true)"
    fi
    if [[ -z "${current_rev}" ]]; then
        echo "[INFO] 未读取到 alembic_version（首次初始化或库不可用），跳过回滚 schema 兼容预检。"
        return 0
    fi
    if ! docker image inspect "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" >/dev/null 2>&1; then
        echo "[WARN] 目标镜像 ${IMAGE_PREFIX}/backend:${CURRENT_VERSION} 本地不存在，无法预检迁移 head；将直接执行 db-init。"
        return 0
    fi
    target_head="$(docker run --rm --entrypoint sh \
        -e MIGRATION_DATABASE_URL="${MIGRATION_DATABASE_URL:-}" \
        "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" \
        -c "cd /app && alembic heads 2>/dev/null" 2>/dev/null | awk '{print $1}' || true)"
    if [[ -z "${target_head}" ]]; then
        echo "[WARN] 无法从目标镜像读取迁移 head，跳过 schema 兼容预检。"
        return 0
    fi
    if [[ "${current_rev}" == "${target_head}" ]]; then
        echo "[INFO] 回滚 schema 预检通过：数据库 revision 与目标镜像 head 一致（${current_rev}）。"
        return 0
    fi
    # 目标镜像的迁移历史是否包含当前库 revision：包含=目标不落后于库（安全），不包含=库领先（危险）
    known="$(docker run --rm --entrypoint sh \
        -e MIGRATION_DATABASE_URL="${MIGRATION_DATABASE_URL:-}" \
        "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" \
        -c "cd /app && alembic history 2>/dev/null" 2>/dev/null | grep -c "${current_rev}" || true)"
    if [[ "${known:-0}" -gt 0 ]]; then
        echo "[INFO] 回滚 schema 预检通过：数据库 revision ${current_rev} 在目标镜像迁移历史内（目标 head ${target_head}）。"
        return 0
    fi
    echo "[WARN] ============================================================" >&2
    echo "[WARN] 数据库 revision ${current_rev} 领先于目标镜像 head ${target_head}：" >&2
    echo "[WARN] 目标版本不认识当前库结构（含 contract/列变更），回滚后旧代码可能在线上崩溃。" >&2
    echo "[WARN] 建议优先前向修复；如确需回滚请显式设置 CONFIRM_SCHEMA_DOWNGRADE=true。" >&2
    echo "[WARN] ============================================================" >&2
    if [[ "${CONFIRM_SCHEMA_DOWNGRADE:-false}" != "true" ]]; then
        echo "[ERROR] 已阻止回滚：数据库 schema 领先于目标版本。" >&2
        exit 1
    fi
    echo "[WARN] 已确认 CONFIRM_SCHEMA_DOWNGRADE=true，继续回滚（expand-only 迁移下旧代码通常可兼容）。"
}

load_offline_bundle() {
    [[ -z "${OFFLINE_BUNDLE}" ]] && return 0
    if [[ ! -f "${OFFLINE_BUNDLE}" ]]; then
        echo "[ERROR] 离线镜像包不存在: ${OFFLINE_BUNDLE}" >&2
        exit 1
    fi
    if [[ -f "${OFFLINE_BUNDLE}.sha256" ]]; then
        local bundle_dir bundle_name
        bundle_dir="$(cd "$(dirname "${OFFLINE_BUNDLE}")" && pwd)"
        bundle_name="$(basename "${OFFLINE_BUNDLE}")"
        if command -v sha256sum >/dev/null 2>&1; then
            (cd "${bundle_dir}" && sha256sum -c "${bundle_name}.sha256")
        elif command -v shasum >/dev/null 2>&1; then
            (cd "${bundle_dir}" && shasum -a 256 -c "${bundle_name}.sha256")
        fi
    fi
    echo "[INFO] 导入离线镜像包: ${OFFLINE_BUNDLE}"
    gzip -dc "${OFFLINE_BUNDLE}" | docker load
}

network_name() {
    local name
    name="$(docker network ls --filter "name=${COMPOSE_PROJECT}_internal" --format '{{.Name}}' | head -n1)"
    if [[ -z "${name}" ]]; then
        name="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}' "$(docker compose -p "${COMPOSE_PROJECT}" ps -q frontend | head -n1)" 2>/dev/null | head -n1)"
    fi
    if [[ -z "${name}" ]]; then
        echo "[ERROR] 未找到 compose 内部网络 ${COMPOSE_PROJECT}_internal" >&2
        return 1
    fi
    printf '%s' "${name}"
}

wait_api_health() {
    local container="$1" deadline
    deadline=$(( $(date +%s) + API_HEALTH_TIMEOUT ))
    while [[ $(date +%s) -lt ${deadline} ]]; do
        if docker exec "${container}" python -c \
            "import json,sys,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3); d=json.loads(r.read()); sys.exit(0 if r.status==200 and d.get('status')=='ok' else 1)" \
            >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    echo "[ERROR] 新 API 容器 ${container} 健康检查超时" >&2
    docker logs --tail=100 "${container}" >&2 || true
    return 1
}

write_upstream() {
    local container="$1"
    mkdir -p "$(dirname "${UPSTREAM_FILE}")"
    # 原地覆写保持 bind mount inode，避免 mv 后容器仍读旧文件。
    printf 'upstream api_upstream {\n    server %s:8000;\n    keepalive 64;\n}\n' \
        "${container}" > "${UPSTREAM_FILE}"
}

reload_frontend() {
    local frontend_id
    frontend_id="$("${COMPOSE[@]}" ps -q frontend | head -n1)"
    if [[ -z "${frontend_id}" ]]; then
        echo "[WARN] 未找到运行中的 frontend 容器，跳过 nginx reload" >&2
        return 0
    fi
    docker exec "${frontend_id}" nginx -t
    docker exec "${frontend_id}" nginx -s reload
}

run_api_container() {
    local tag="$1" network="$2" container="$3"
    docker run -d \
        --name "${container}" \
        --restart unless-stopped \
        --network "${network}" \
        --env-file "${ENV_FILE}" \
        -e APP_ENV="${RUNTIME_APP_ENV}" \
        -e APP_ROLE=api \
        -e INLINE_WORKER_ENABLED=false \
        -e APP_VERSION="${tag}" \
        -e DATABASE_URL="${RUNTIME_DATABASE_URL}" \
        -e REDIS_URL="${RUNTIME_REDIS_URL}" \
        -e LOG_DIR=/data/logs \
        -e LOG_SERVICE_NAME=api \
        -e POSTGRES_POOL_SIZE="${API_POSTGRES_POOL_SIZE:-${POSTGRES_POOL_SIZE:-8}}" \
        -e POSTGRES_MAX_OVERFLOW="${POSTGRES_MAX_OVERFLOW:--1}" \
        --read-only \
        --tmpfs /tmp:rw,size=512m,mode=1777 \
        --security-opt no-new-privileges:true \
        --cap-drop ALL \
        --cpus "${BACKEND_CPU_LIMIT:-2.0}" \
        --memory "${BACKEND_MEM_LIMIT:-2G}" \
        --log-driver json-file \
        --log-opt max-size=20m \
        --log-opt max-file=5 \
        --ulimit nofile=65535:65535 \
        -v "${TRACE_VOLUME}:/data/traces" \
        -v "${LOG_HOST_PATH}:/data/logs" \
        "${IMAGE_PREFIX}/backend:${tag}" api
    wait_api_health "${container}"
}

run_worker_container() {
    local stage="$1" tag="$2" network="$3" container="$4"
    local service_name="worker-$(printf '%s' "${stage}" | tr '[:upper:]' '[:lower:]')"
    docker run -d \
        --name "${container}" \
        --restart on-failure \
        --network "${network}" \
        --env-file "${ENV_FILE}" \
        -e APP_ENV="${RUNTIME_APP_ENV}" \
        -e APP_ROLE=worker \
        -e WORKER_ID="${container}" \
        -e WORKER_STAGE_FILTER="${stage}" \
        -e INLINE_WORKER_ENABLED=false \
        -e APP_VERSION="${tag}" \
        -e DATABASE_URL="${RUNTIME_DATABASE_URL}" \
        -e REDIS_URL="${RUNTIME_REDIS_URL}" \
        -e LOG_DIR=/data/logs \
        -e LOG_SERVICE_NAME="${service_name}" \
        -e POSTGRES_POOL_SIZE="${WORKER_POSTGRES_POOL_SIZE:-${POSTGRES_POOL_SIZE:-6}}" \
        -e POSTGRES_MAX_OVERFLOW="${POSTGRES_MAX_OVERFLOW:--1}" \
        --read-only \
        --tmpfs /tmp:rw,size=512m,mode=1777 \
        --security-opt no-new-privileges:true \
        --cap-drop ALL \
        --cpus "${WORKER_CPU_LIMIT:-2.0}" \
        --memory "${WORKER_MEM_LIMIT:-2G}" \
        --log-driver json-file \
        --log-opt max-size=20m \
        --log-opt max-file=5 \
        --ulimit nofile=65535:65535 \
        --health-cmd "python -c 'import os; os.kill(1, 0)'" \
        --health-interval 15s \
        --health-timeout 5s \
        --health-retries 3 \
        --health-start-period 20s \
        -v "${TRACE_VOLUME}:/data/traces" \
        -v "${LOG_HOST_PATH}:/data/logs" \
        "${IMAGE_PREFIX}/backend:${tag}" worker
}

wait_workers_registered() {
    local api_container="$1" qa_id="$2" dev_id="$3" deadline
    deadline=$(( $(date +%s) + WORKER_READY_TIMEOUT ))
    while [[ $(date +%s) -lt ${deadline} ]]; do
        if docker exec "${api_container}" python -m agent_eval.ops_cli list 2>/dev/null \
            | awk -v qa="${qa_id}" -v dev="${dev_id}" '{ base=$1; sub(/#.*/, "", base); if (base == qa || base == dev) found++ } END { exit(found >= 2 ? 0 : 1) }'; then
            return 0
        fi
        sleep 1
    done
    echo "[WARN] 新 Worker 心跳未在 ${WORKER_READY_TIMEOUT}s 内全部注册，继续发布" >&2
    return 0
}

wait_healthy() {
    local host port url deadline
    host="${WEB_BIND_HOST:-127.0.0.1}"
    if [[ "${host}" == "0.0.0.0" || "${host}" == "::" ]]; then
        host="127.0.0.1"
    fi
    port="${WEB_PORT:-8080}"
    url="http://${host}:${port}/health"
    echo "[INFO] 等待服务健康检查就绪: ${url}（最长 ${HEALTH_TIMEOUT}s）..."
    deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
    while [[ $(date +%s) -lt ${deadline} ]]; do
        if body="$(curl -fsS --max-time 3 "${url}" 2>/dev/null)" && printf '%s' "${body}" | grep -q '"status":"ok"'; then
            echo "[INFO] 健康检查通过: ${body}"
            return 0
        fi
        sleep 2
    done
    echo "[ERROR] 健康检查超时，请检查日志: ${COMPOSE[*]} logs --tail=100 api frontend" >&2
    return 1
}

record_history() {
    local op="$1"
    mkdir -p "$(dirname "${HISTORY_FILE}")"
    printf '%s\t%s\t%s\n' "$(date -Iseconds)" "${op}" "${CURRENT_VERSION}" >> "${HISTORY_FILE}"
}

deploy_api_blue_green() {
    local network="$1"
    echo "[INFO] API 蓝绿切换: ${NEW_API_CONTAINER}"
    run_api_container "${CURRENT_VERSION}" "${network}" "${NEW_API_CONTAINER}"
    write_upstream "${NEW_API_CONTAINER}"
    # 源码包解包可能替换 upstream_api.inc 的 inode，导致运行中的 frontend
    # bind mount 仍指向旧文件；强制重建 frontend，确保读取最新 upstream。
    "${COMPOSE[@]}" up -d --no-deps --force-recreate frontend
    reload_frontend
    # 旧 API 容器现在没有流量，优雅停止。
    local old
    for old in $(docker ps --filter 'name=ae-api-' --format '{{.Names}}'); do
        if [[ "${old}" != "${NEW_API_CONTAINER}" ]]; then
            echo "[INFO] 停止旧 API 容器 ${old}（优雅停机 60s）"
            # m-10：显式 -t 60，与 compose stop_grace_period: 60s 对齐，
            # 避免 Docker 默认 10s 强杀导致在途请求/连接池回收不完整。
            docker stop -t 60 "${old}" >/dev/null || true
        fi
    done
    # 清理历史上已退出的旧 API 容器，避免残留堆积。
    local stale_api
    for stale_api in $(docker ps -a --filter 'name=ae-api-' --filter 'status=exited' --format '{{.Names}}'); do
        docker rm "${stale_api}" >/dev/null 2>&1 || true
    done
}

deploy_workers_soft_drain() {
    local network="$1" api_container="${NEW_API_CONTAINER}"
    echo "[INFO] 启动新版 Worker: ${NEW_WORKER_QA_CONTAINER} / ${NEW_WORKER_DEV_CONTAINER}"
    run_worker_container QA "${CURRENT_VERSION}" "${network}" "${NEW_WORKER_QA_CONTAINER}"
    run_worker_container DEV "${CURRENT_VERSION}" "${network}" "${NEW_WORKER_DEV_CONTAINER}"
    wait_workers_registered "${api_container}" "${NEW_WORKER_QA_CONTAINER}" "${NEW_WORKER_DEV_CONTAINER}"
    # 旧 Worker 排空后以 75（on-failure 语义）退出，会被 --restart on-failure 自动拉起，
    # 导致旧版本继续注册为 ACTIVE、与新版本混跑。发版时先关闭旧 Worker 的重启策略，
    # 使其在途用例跑完后真正下线；新 Worker 仍保留 on-failure 以应对异常退出。
    local old_worker
    for old_worker in $(docker ps --filter 'name=ae-worker-' --format '{{.Names}}'); do
        if [[ "${old_worker}" != "${NEW_WORKER_QA_CONTAINER}" && "${old_worker}" != "${NEW_WORKER_DEV_CONTAINER}" ]]; then
            echo "[INFO] 关闭旧 Worker 重启策略 ${old_worker}"
            docker update --restart=no "${old_worker}" >/dev/null || true
        fi
    done
    echo "[INFO] 向旧 Worker 写 DRAINING（支持同 TAG 重发软排空，绝不强杀在途长用例）"
    docker exec "${api_container}" python -m agent_eval.ops_cli drain-old \
        --keep-version "${CURRENT_VERSION}" \
        --keep-worker-id "${NEW_WORKER_QA_CONTAINER}" \
        --keep-worker-id "${NEW_WORKER_DEV_CONTAINER}"
    # 清理历史上已经自然退出（Exited 0）的残余容器，不影响在途旧 Worker。
    local stale
    for stale in $(docker ps -a --filter 'name=ae-worker-' --filter 'status=exited' --format '{{.Names}}'); do
        docker rm "${stale}" >/dev/null 2>&1 || true
    done
}

status_action() {
    "${COMPOSE[@]}" ps
    echo ""
    echo "独立蓝绿容器:"
    docker ps --filter 'name=ae-api-' --format 'table {{.Names}}\t{{.Status}}'
    docker ps --filter 'name=ae-worker-' --format 'table {{.Names}}\t{{.Status}}'
    if [[ -f "${HISTORY_FILE}" ]]; then
        echo ""
        echo "最近发布记录:"
        tail -n 10 "${HISTORY_FILE}"
    fi
}

case "${ACTION}" in
    status)
        status_action
        ;;
    deploy|rollback)
        if [[ "${ACTION}" == "rollback" && -z "${TARGET_VERSION}" ]]; then
            echo "[ERROR] 回滚必须通过 --version <tag> 显式指定目标版本。" >&2
            exit 1
        fi
        echo "[INFO] ===== ${ACTION} 版本 ${CURRENT_VERSION} ====="
        preflight_check
        ensure_log_dirs
        load_offline_bundle

        if [[ "${BUILD_LOCAL}" == "true" ]]; then
            echo "[INFO] 本机构建镜像..."
            "${COMPOSE[@]}" build
        elif [[ "${PULL_IMAGES}" == "true" ]]; then
            echo "[INFO] 从镜像仓库拉取镜像..."
            "${COMPOSE[@]}" pull
        fi

        if [[ "${EXTERNAL_DB}" != "true" ]]; then
            echo "[INFO] 确保内置 postgres 与 redis 就绪..."
            "${COMPOSE[@]}" up -d --wait postgres redis
            if [[ "${SKIP_BACKUP}" != "true" ]]; then
                if "${COMPOSE[@]}" exec -T postgres psql -U "${POSTGRES_USER:-agenteval}" -d "${POSTGRES_DB:-agent_eval}" \
                    -tAc "SELECT to_regclass('public.alembic_version')" 2>/dev/null | grep -q "alembic_version"; then
                    ENV_FILE="${ENV_FILE}" "${ROOT_DIR}/deploy/scripts/backup-db.sh" backup
                else
                    echo "[INFO] 首次初始化库，跳过升级前备份。"
                fi
            fi
        fi

        if [[ "${DEMO_MODE}" == "true" ]]; then
            # 演示 Mock 仅补齐缺失实例：发版重建会瞬时打断旧 Worker 的在途请求，
            # 造成 ERROR / 提前退出，破坏零停机软排空验收。
            "${COMPOSE[@]}" up -d --no-recreate mock-llm mock-target mock-capability
        fi

        echo "[INFO] 执行前向兼容迁移 (db-init)..."
        rollback_schema_preflight
        "${COMPOSE[@]}" run --rm db-init

        NETWORK="$(network_name)"
        deploy_api_blue_green "${NETWORK}"
        deploy_workers_soft_drain "${NETWORK}"

        echo "[INFO] 更新 cron 与 frontend..."
        "${COMPOSE[@]}" up -d --no-deps cron frontend
        # 无论 demo 还是生产，都必须等前端/Nginx 真正就绪再返回，
        # 否则发布会刚返回就出现短暂 502。
        wait_healthy
        record_history "${ACTION}"
        echo "[INFO] ===== 版本 ${CURRENT_VERSION} ${ACTION} 成功（脚本返回 < 20s，旧 Worker 后台软排空）====="
        ;;
    *)
        usage >&2
        exit 1
        ;;
esac
