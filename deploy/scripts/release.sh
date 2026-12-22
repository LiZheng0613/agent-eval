#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# 标准化零停机发布 / 升级 / 回滚脚本（Phase 3+）
#
# 核心保障：
#   - 并发互斥锁（flock / 目录锁兜底），防止多端并发发版竞态
#   - 发布前预检（命令依赖、密钥/口令、连接池预算、Compose 校验、回滚 Schema 预检）
#   - 数据安全次序（元数据库备份 → 前向兼容迁移 db-init → 新版业务上线）
#   - 事务型蓝绿切换（先探活新 API + 端到端健康检查，全部就绪后再软排空旧 Worker 与停旧 API；
#     中途失败通过 EXIT trap 自动恢复 upstream_api.inc、重载 Nginx 并清理新起容器）
#   - 多项目容器标签隔离（com.docker.compose.project + agent-eval.role，平滑兼容历史无标签容器）
#   - 预演模式（--dry-run）、一键回滚上一版本（rollback --previous）与带时间戳审计日志
#
# 用法：
#   ./deploy/scripts/release.sh deploy --version v1.3.0
#   ./deploy/scripts/release.sh deploy --version v1.3.0 --build
#   ./deploy/scripts/release.sh deploy --version v1.3.0 --dry-run
#   ./deploy/scripts/release.sh rollback --version v1.2.0
#   ./deploy/scripts/release.sh rollback --previous
#   ./deploy/scripts/release.sh status
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${ENV_FILE:-${ROOT_DIR}/.env.docker}"
HISTORY_FILE="${RELEASE_HISTORY_FILE:-${ROOT_DIR}/deploy/.release-history}"
LOCK_FILE="${RELEASE_LOCK_FILE:-${ROOT_DIR}/deploy/.release.lock}"
UPSTREAM_FILE="${RELEASE_UPSTREAM_FILE:-${ROOT_DIR}/deploy/nginx/upstream_api.inc}"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    ACTION="help"
else
    ACTION="${1:-deploy}"
    shift || true
fi

TARGET_VERSION=""
ROLLBACK_PREVIOUS="false"
OFFLINE_BUNDLE=""
EXTERNAL_DB="false"
DEMO_MODE="false"
SKIP_BACKUP="false"
PULL_IMAGES="false"
BUILD_LOCAL="false"
DRY_RUN="false"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-20}"
API_HEALTH_TIMEOUT="${API_HEALTH_TIMEOUT:-20}"
WORKER_READY_TIMEOUT="${WORKER_READY_TIMEOUT:-10}"
LOCK_TIMEOUT="${LOCK_TIMEOUT:-0}"

# 审计日志文件（仅在 deploy/rollback 非 dry-run 且目录可写时落盘）
RELEASE_LOG_FILE=""

# 事务状态（供 EXIT trap 失败自动回滚与清理使用）
TX_ACTIVE="false"
RELEASE_COMMITTED="false"
UPSTREAM_SWITCHED="false"
PREV_UPSTREAM_EXISTED="false"
PREV_UPSTREAM_CONTENT=""
STARTED_API_CONTAINER=""
STARTED_WORKER_CONTAINERS=()
LOCK_HELD="false"
LOCK_MODE=""

usage() {
    cat <<'EOF'
用法: deploy/scripts/release.sh <deploy|rollback|status> [选项]

选项:
  --env-file <path>          环境变量文件路径（默认: ./.env.docker）
  --version <tag>            目标发布或回滚的版本号
  --previous                 回滚到最近一次成功发布的上一版本（仅 rollback 有效）
  --offline-bundle <tar.gz>  从离线镜像包加载镜像（自动校验同名 .sha256）
  --pull                     从镜像仓库拉取目标版本镜像
  --build                    本机直接构建镜像（开发 / 单机源码发布）
  --external-db              使用外部托管 PostgreSQL / Redis
  --demo                     启用内置 Mock 演示模式
  --skip-backup              跳过发版前数据库备份
  --dry-run                  预演模式：仅执行预检并打印发布计划，不做任何变更
  -h, --help                 显示帮助

环境变量（预检与运行开关）:
  POOL_BUDGET_OVERRIDE=true        连接池预算超过 PG max_connections 时仅告警不拦截（R2 FINAL-06）
  CONFIRM_SCHEMA_DOWNGRADE=true    回滚时数据库 schema 领先于目标版本仍继续（R2 FINAL-34，expand-only 迁移）
  POSTGRES_MAX_CONNECTIONS         PostgreSQL max_connections（默认 300，与 compose postgres command 一致）
  LOCK_TIMEOUT                     发布互斥锁等待秒数（默认 0，立即失败防并发竞态）
  RELEASE_LOCK_FILE                发布互斥锁文件路径（默认: ./deploy/.release.lock）
EOF
}

if [[ "${ACTION}" == "help" ]]; then
    usage
    exit 0
fi

_log_emit() {
    local level="$1" stream="$2"
    shift 2
    local ts line
    ts="$(date '+%Y-%m-%dT%H:%M:%S%z' 2>/dev/null || date)"
    line="[${ts}] [${level}] $*"
    if [[ "${stream}" == "stderr" ]]; then
        printf '%s\n' "${line}" >&2
    else
        printf '%s\n' "${line}"
    fi
    if [[ -n "${RELEASE_LOG_FILE}" && -w "$(dirname "${RELEASE_LOG_FILE}")" ]]; then
        printf '%s\n' "${line}" >> "${RELEASE_LOG_FILE}" 2>/dev/null || true
    fi
}

log_info()  { _log_emit "INFO"  "stdout" "$*"; }
log_warn()  { _log_emit "WARN"  "stderr" "$*"; }
log_error() { _log_emit "ERROR" "stderr" "$*"; }

require_opt_arg() {
    local opt="$1" val="${2:-}"
    if [[ -z "${val}" || "${val}" == -* ]]; then
        log_error "选项 ${opt} 缺少参数值"
        usage >&2
        exit 1
    fi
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

# 读取宿主机物理内存（MB）；失败返回非 0，由调用方回退默认值。
detect_host_memory_mb() {
    local total_kb
    total_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || true)"
    if [[ "${total_kb}" =~ ^[0-9]+$ ]] && (( total_kb > 0 )); then
        printf '%s' $(( total_kb / 1024 ))
        return 0
    fi
    return 1
}

# 动态解析容器内存上限：显式值优先；未配置或 auto 时按宿主机内存百分比计算，
# 结果按 256MB 向下取整且不低于最低保障（API/Worker 最低 2G）。
resolve_memory_limit() {
    local name="$1" raw="$2" ratio="$3" min_mb="$4" fallback_mb="$5"
    local lowered="${raw,,}"
    if [[ -n "${raw}" && "${lowered}" != "auto" ]]; then
        printf '%s' "${raw}"
        return 0
    fi
    local host_mb computed
    if host_mb="$(detect_host_memory_mb)"; then
        computed=$(( host_mb * ratio / 100 ))
        computed=$(( computed / 256 * 256 ))
        if (( computed < min_mb )); then
            computed="${min_mb}"
        fi
        log_info "内存限制动态计算: ${name}=${computed}M（宿主机 ${host_mb}M × ${ratio}%，最低 ${min_mb}M）" >&2
        printf '%s' "${computed}M"
    else
        log_warn "无法读取 /proc/meminfo，${name} 使用默认 ${fallback_mb}M" >&2
        printf '%s' "${fallback_mb}M"
    fi
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --env-file) require_opt_arg "$1" "${2:-}"; ENV_FILE="$2"; shift 2 ;;
        --version) require_opt_arg "$1" "${2:-}"; TARGET_VERSION="$2"; shift 2 ;;
        --previous) ROLLBACK_PREVIOUS="true"; shift ;;
        --offline-bundle) require_opt_arg "$1" "${2:-}"; OFFLINE_BUNDLE="$2"; shift 2 ;;
        --pull) PULL_IMAGES="true"; shift ;;
        --build) BUILD_LOCAL="true"; shift ;;
        --external-db) EXTERNAL_DB="true"; shift ;;
        --demo) DEMO_MODE="true"; shift ;;
        --skip-backup) SKIP_BACKUP="true"; shift ;;
        --dry-run) DRY_RUN="true"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) log_error "未知参数: $1"; usage >&2; exit 1 ;;
    esac
done

if [[ ! -f "${ENV_FILE}" ]]; then
    log_error "未找到环境变量文件: ${ENV_FILE}"
    echo "请先执行: cp deploy/.env.docker.example .env.docker && chmod 600 .env.docker" >&2
    exit 1
fi

load_env_file "${ENV_FILE}"

# 资源上限：显式配置优先；未配置或设为 auto 时按宿主机内存动态计算，
# API/Worker 最低 2G，避免固定 2G 在小内存/大内存宿主机上都不合适。
BACKEND_MEM_LIMIT="$(resolve_memory_limit "API" "${BACKEND_MEM_LIMIT:-}" 25 2048 2048)"
FRONTEND_MEM_LIMIT="$(resolve_memory_limit "FRONTEND" "${FRONTEND_MEM_LIMIT:-}" 2 256 256)"
WORKER_MEM_RESOLVED="$(resolve_memory_limit "WORKER" "${WORKER_MEM_LIMIT:-${WORKER_MEMORY_LIMIT:-}}" 15 2048 2048)"
WORKER_MEM_LIMIT="${WORKER_MEM_RESOLVED}"
WORKER_MEMORY_LIMIT="${WORKER_MEM_RESOLVED}"
CRON_MEM_LIMIT="$(resolve_memory_limit "CRON" "${CRON_MEM_LIMIT:-}" 5 1024 1024)"
REDIS_MEM_LIMIT="$(resolve_memory_limit "REDIS" "${REDIS_MEM_LIMIT:-}" 8 512 512)"
export BACKEND_MEM_LIMIT FRONTEND_MEM_LIMIT WORKER_MEM_LIMIT WORKER_MEMORY_LIMIT
export CRON_MEM_LIMIT REDIS_MEM_LIMIT

# 从发布历史中解析最近一次成功发布的上一版本（兼容旧 3 列与新 4 列格式）。
resolve_previous_version() {
    if [[ ! -f "${HISTORY_FILE}" ]]; then
        log_error "未找到发布历史文件 ${HISTORY_FILE}，无法使用 --previous 自动解析上一版本。"
        exit 1
    fi
    local latest_ver="" prev_ver="" ts op ver status
    while IFS=$'\t' read -r ts op ver status || [[ -n "${ts}" ]]; do
        ver="${ver%$'\r'}"
        status="${status%$'\r'}"
        [[ -z "${ver:-}" ]] && continue
        # 旧格式仅有 3 列（视为 success）；新格式仅采纳 status=success 的记录
        if [[ -n "${status:-}" && "${status}" != "success" ]]; then
            continue
        fi
        if [[ -z "${latest_ver}" ]]; then
            latest_ver="${ver}"
        elif [[ "${ver}" != "${latest_ver}" ]]; then
            prev_ver="${ver}"
            break
        fi
    done < <(awk '{ sub(/\r$/, ""); lines[NR] = $0 } END { for (i = NR; i >= 1; i--) print lines[i] }' "${HISTORY_FILE}")

    if [[ -z "${prev_ver}" ]]; then
        log_error "发布历史中未找到与当前版本（${latest_ver:-无}）不同的可回滚版本，请显式指定 --version <tag>。"
        exit 1
    fi
    printf '%s' "${prev_ver}"
}

if [[ "${ROLLBACK_PREVIOUS}" == "true" ]]; then
    if [[ "${ACTION}" != "rollback" ]]; then
        log_error "--previous 仅支持与 rollback 子命令搭配使用。"
        exit 1
    fi
    if [[ -n "${TARGET_VERSION}" ]]; then
        log_error "--previous 与 --version 不能同时指定。"
        exit 1
    fi
    TARGET_VERSION="$(resolve_previous_version)"
    log_info "已从发布历史自动解析上一可回滚版本: ${TARGET_VERSION}"
fi

# Demo 叠加层显式使用 APP_ENV=dev；蓝绿容器由 docker run 独立启动，不经过
# compose 的 environment 合并，必须与叠加层保持一致，否则演示环境会误触发
# 生产环境的弱口令/密钥校验而启动失败。
RUNTIME_APP_ENV="${APP_ENV:-prod}"
RUNTIME_DEBUG="${DEBUG:-false}"
if [[ "${DEMO_MODE}" == "true" ]]; then
    RUNTIME_APP_ENV="dev"
    RUNTIME_DEBUG="false"
fi

if [[ -n "${TARGET_VERSION}" ]]; then
    if [[ ! "${TARGET_VERSION}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
        log_error "非法版本号 '${TARGET_VERSION}'：仅允许字母、数字、点、下划线与连字符。"
        exit 1
    fi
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
    RELEASE_LOG_FILE="${LOG_HOST_PATH}/release.log"
    log_info "统一日志目录已就绪: ${LOG_HOST_PATH}"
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

# 并发互斥锁：优先使用 flock；环境无 flock 时回退原子 mkdir 锁 + 进程存活检测。
acquire_release_lock() {
    mkdir -p "$(dirname "${LOCK_FILE}")"
    if command -v flock >/dev/null 2>&1; then
        exec 9>>"${LOCK_FILE}"
        if [[ "${LOCK_TIMEOUT}" -gt 0 ]]; then
            if ! flock -w "${LOCK_TIMEOUT}" 9; then
                log_error "等待 ${LOCK_TIMEOUT}s 仍未获取到发布互斥锁（${LOCK_FILE}），可能有其他发布正在执行。"
                exit 1
            fi
        else
            if ! flock -n 9; then
                log_error "无法获取发布互斥锁（${LOCK_FILE}），当前已有其他发布进程正在执行。"
                exit 1
            fi
        fi
        printf '%s %s %s\n' "$$" "$(date -Iseconds)" "${ACTION}:${CURRENT_VERSION}" > "${LOCK_FILE}" 2>/dev/null || true
        LOCK_HELD="true"
        LOCK_MODE="flock"
    else
        local lock_dir="${LOCK_FILE}.d"
        if ! mkdir "${lock_dir}" 2>/dev/null; then
            local holder_pid=""
            holder_pid="$(cat "${lock_dir}/pid" 2>/dev/null || true)"
            if [[ -n "${holder_pid}" ]] && ! kill -0 "${holder_pid}" 2>/dev/null; then
                log_warn "检测到已退出进程（PID ${holder_pid}）残留的发布锁，自动清理后重新加锁。"
                rm -rf "${lock_dir}"
                mkdir "${lock_dir}" 2>/dev/null || {
                    log_error "无法获取发布互斥锁（${lock_dir}），当前已有其他发布进程正在执行。"
                    exit 1
                }
            else
                log_error "无法获取发布互斥锁（${lock_dir}，持有 PID=${holder_pid:-unknown}），当前已有其他发布进程正在执行。"
                exit 1
            fi
        fi
        printf '%s\n' "$$" > "${lock_dir}/pid"
        LOCK_HELD="true"
        LOCK_MODE="mkdir"
    fi
}

release_lock() {
    [[ "${LOCK_HELD}" == "true" ]] || return 0
    if [[ "${LOCK_MODE}" == "flock" ]]; then
        flock -u 9 2>/dev/null || true
        exec 9>&- 2>/dev/null || true
    elif [[ "${LOCK_MODE}" == "mkdir" ]]; then
        rm -rf "${LOCK_FILE}.d" 2>/dev/null || true
    fi
    LOCK_HELD="false"
}

check_required_commands() {
    local cmd
    for cmd in docker curl awk; do
        if ! command -v "${cmd}" >/dev/null 2>&1; then
            log_error "缺少必要宿主机命令: ${cmd}"
            exit 1
        fi
    done
    if ! docker compose version >/dev/null 2>&1; then
        log_error "当前 Docker 未启用 compose 插件（docker compose version 失败）。"
        exit 1
    fi
}

preflight_check() {
    check_required_commands
    local env_lower
    env_lower="$(printf '%s' "${APP_ENV:-prod}" | tr '[:upper:]' '[:lower:]')"
    if [[ "${DEMO_MODE}" != "true" && ( "${env_lower}" == "prod" || "${env_lower}" == "production" ) ]]; then
        if [[ -z "${SECRET_KEY:-}" || "${SECRET_KEY}" == "change-me-to-a-long-random-secret" ]]; then
            log_error "生产环境拒绝使用默认 SECRET_KEY。"
            exit 1
        fi
        if [[ "${ADMIN_PASSWORD:-}" == CHANGE_ME* ]]; then
            log_error "ADMIN_PASSWORD 仍为占位值，请替换后再发布。"
            exit 1
        fi
        if [[ -n "${DEFAULT_PROJECT_CODE:-}" ]]; then
            log_error "生产环境禁止配置 DEFAULT_PROJECT_CODE。"
            exit 1
        fi
        if [[ "${MCP_ALLOW_DEV_BYPASS:-false}" == "true" ]]; then
            log_error "生产环境禁止开启 MCP_ALLOW_DEV_BYPASS。"
            exit 1
        fi
        if [[ "${EXTERNAL_DB}" == "true" ]]; then
            if [[ -z "${DATABASE_URL:-}" || -z "${MIGRATION_DATABASE_URL:-}" || -z "${REDIS_URL:-}" ]]; then
                log_error "--external-db 模式必须配置 DATABASE_URL、MIGRATION_DATABASE_URL 与 REDIS_URL。"
                exit 1
            fi
        else
            if [[ -z "${POSTGRES_PASSWORD:-}" || "${POSTGRES_PASSWORD}" == CHANGE_ME* || -z "${DB_APP_PASSWORD:-}" || "${DB_APP_PASSWORD}" == CHANGE_ME* || -z "${REDIS_PASSWORD:-}" || "${REDIS_PASSWORD}" == CHANGE_ME* ]]; then
                log_error "内置数据库模式必须设置非占位的 POSTGRES_PASSWORD、DB_APP_PASSWORD 与 REDIS_PASSWORD。"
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
    log_info "连接池预算: api ${api_workers}×(${api_pool}+${max_overflow}) + worker 2×(${worker_pool}+${max_overflow}) + cron (${cron_pool}+${max_overflow}) + db-init (${default_pool}+${max_overflow}) = ${peak} 常驻峰值；蓝绿双倍期 ${blue_green}；PG max_connections=${pg_max}"
    if [[ "${blue_green}" -gt "${pg_max}" ]]; then
        if [[ "${POOL_BUDGET_OVERRIDE:-false}" == "true" ]]; then
            log_warn "连接池预算 ${blue_green} 超过 PG max_connections=${pg_max}，已通过 POOL_BUDGET_OVERRIDE=true 显式放行。"
        else
            log_error "连接池预算超限：蓝绿双倍期 ${blue_green} > PG max_connections=${pg_max}。"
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
            log_error "--external-db 回滚预检必须配置 MIGRATION_DATABASE_URL。"
            exit 1
        fi
        if ! docker image inspect "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" >/dev/null 2>&1; then
            log_warn "目标镜像 ${IMAGE_PREFIX}/backend:${CURRENT_VERSION} 本地不存在，无法查询外部库 alembic_version，跳过回滚 schema 兼容预检。"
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
        log_info "未读取到 alembic_version（首次初始化或库不可用），跳过回滚 schema 兼容预检。"
        return 0
    fi
    if ! docker image inspect "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" >/dev/null 2>&1; then
        log_warn "目标镜像 ${IMAGE_PREFIX}/backend:${CURRENT_VERSION} 本地不存在，无法预检迁移 head；将直接执行 db-init。"
        return 0
    fi
    target_head="$(docker run --rm --entrypoint sh \
        -e MIGRATION_DATABASE_URL="${MIGRATION_DATABASE_URL:-}" \
        "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" \
        -c "cd /app && alembic heads 2>/dev/null" 2>/dev/null | awk '{print $1}' || true)"
    if [[ -z "${target_head}" ]]; then
        log_warn "无法从目标镜像读取迁移 head，跳过 schema 兼容预检。"
        return 0
    fi
    if [[ "${current_rev}" == "${target_head}" ]]; then
        log_info "回滚 schema 预检通过：数据库 revision 与目标镜像 head 一致（${current_rev}）。"
        return 0
    fi
    # 目标镜像的迁移历史是否包含当前库 revision：包含=目标不落后于库（安全），不包含=库领先（危险）
    known="$(docker run --rm --entrypoint sh \
        -e MIGRATION_DATABASE_URL="${MIGRATION_DATABASE_URL:-}" \
        "${IMAGE_PREFIX}/backend:${CURRENT_VERSION}" \
        -c "cd /app && alembic history 2>/dev/null" 2>/dev/null | grep -c "${current_rev}" || true)"
    if [[ "${known:-0}" -gt 0 ]]; then
        log_info "回滚 schema 预检通过：数据库 revision ${current_rev} 在目标镜像迁移历史内（目标 head ${target_head}）。"
        return 0
    fi
    log_warn "============================================================"
    log_warn "数据库 revision ${current_rev} 领先于目标镜像 head ${target_head}："
    log_warn "目标版本不认识当前库结构（含 contract/列变更），回滚后旧代码可能在线上崩溃。"
    log_warn "建议优先前向修复；如确需回滚请显式设置 CONFIRM_SCHEMA_DOWNGRADE=true。"
    log_warn "============================================================"
    if [[ "${CONFIRM_SCHEMA_DOWNGRADE:-false}" != "true" ]]; then
        log_error "已阻止回滚：数据库 schema 领先于目标版本。"
        exit 1
    fi
    log_warn "已确认 CONFIRM_SCHEMA_DOWNGRADE=true，继续回滚（expand-only 迁移下旧代码通常可兼容）。"
}

load_offline_bundle() {
    [[ -z "${OFFLINE_BUNDLE}" ]] && return 0
    if [[ ! -f "${OFFLINE_BUNDLE}" ]]; then
        log_error "离线镜像包不存在: ${OFFLINE_BUNDLE}"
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
    log_info "导入离线镜像包: ${OFFLINE_BUNDLE}"
    gzip -dc "${OFFLINE_BUNDLE}" | docker load
}

network_name() {
    local name
    name="$(docker network ls --filter "name=^${COMPOSE_PROJECT}_internal$" --format '{{.Name}}' | head -n1)"
    if [[ -z "${name}" ]]; then
        name="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}' "$(docker compose -p "${COMPOSE_PROJECT}" ps -q frontend | head -n1)" 2>/dev/null | head -n1)"
    fi
    if [[ -z "${name}" ]]; then
        log_error "未找到 compose 内部网络 ${COMPOSE_PROJECT}_internal"
        return 1
    fi
    printf '%s' "${name}"
}

# 按项目标签列出受管蓝绿容器（同时平滑识别升级前未打标签但位于同网络的旧容器，避免跨项目误伤）。
# 用法: list_managed_containers <api|worker> <running|exited> [network]
list_managed_containers() {
    local role="$1" state="$2" target_net="${3:-}"
    local prefix="ae-${role}-"
    local ps_args=(docker ps)
    if [[ "${state}" == "exited" ]]; then
        ps_args+=(-a --filter "status=exited")
    fi
    ps_args+=(--filter "name=^${prefix}" --format '{{.Names}}\t{{.Label "com.docker.compose.project"}}')

    local cname proj nets
    while IFS=$'\t' read -r cname proj || [[ -n "${cname}" ]]; do
        [[ -z "${cname}" ]] && continue
        if [[ "${proj}" == "${COMPOSE_PROJECT}" ]]; then
            printf '%s\n' "${cname}"
        elif [[ -z "${proj}" ]]; then
            # 历史旧版 release.sh 启动的无标签容器：若指定了网络则按同网络校验归属，防止误伤同机其他项目。
            if [[ -z "${target_net}" ]]; then
                printf '%s\n' "${cname}"
            else
                nets="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "${cname}" 2>/dev/null || true)"
                if [[ " ${nets} " == *" ${target_net} "* ]]; then
                    printf '%s\n' "${cname}"
                fi
            fi
        fi
    done < <("${ps_args[@]}")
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
    log_error "新 API 容器 ${container} 健康检查超时"
    docker logs --tail=100 "${container}" >&2 || true
    return 1
}

snapshot_upstream() {
    if [[ -f "${UPSTREAM_FILE}" ]]; then
        PREV_UPSTREAM_EXISTED="true"
        PREV_UPSTREAM_CONTENT="$(cat "${UPSTREAM_FILE}")"
    else
        PREV_UPSTREAM_EXISTED="false"
        PREV_UPSTREAM_CONTENT=""
    fi
}

write_upstream() {
    local container="$1"
    mkdir -p "$(dirname "${UPSTREAM_FILE}")"
    # 原地覆写保持 bind mount inode，避免 mv 后容器仍读旧文件。
    printf 'upstream api_upstream {\n    server %s:8000;\n    keepalive 64;\n}\n' \
        "${container}" > "${UPSTREAM_FILE}"
}

restore_upstream() {
    if [[ "${PREV_UPSTREAM_EXISTED}" == "true" ]]; then
        printf '%s\n' "${PREV_UPSTREAM_CONTENT}" > "${UPSTREAM_FILE}"
    fi
}

reload_frontend() {
    local frontend_id
    frontend_id="$("${COMPOSE[@]}" ps -q frontend | head -n1)"
    if [[ -z "${frontend_id}" ]]; then
        log_warn "未找到运行中的 frontend 容器，跳过 nginx reload"
        return 0
    fi
    docker exec "${frontend_id}" nginx -t
    docker exec "${frontend_id}" nginx -s reload
}

# 智能切换 frontend：先用 compose up --no-deps 同步镜像/配置变更（无变更时不重启）；
# 若检测到 bind mount inode 失效（如源码解包覆写），再强制重建以刷新挂载；
# 常规后端发版/回滚仅执行 nginx -s reload，实现真正无连接中断的热切。
sync_frontend_upstream() {
    local target_container="$1"
    local frontend_id

    "${COMPOSE[@]}" up -d --no-deps frontend
    frontend_id="$("${COMPOSE[@]}" ps -q frontend | head -n1)"
    if [[ -n "${frontend_id}" ]]; then
        if ! docker exec "${frontend_id}" grep -q "${target_container}:8000" /etc/nginx/upstreams/api_upstream.inc 2>/dev/null; then
            log_info "检测到 upstream_api.inc bind mount inode 已变更，将重建 frontend 容器..."
            "${COMPOSE[@]}" up -d --no-deps --force-recreate frontend
        fi
    fi
    reload_frontend
}

run_api_container() {
    local tag="$1" network="$2" container="$3"
    local extra_env=()
    if [[ "${DEMO_MODE}" == "true" ]]; then
        extra_env+=(
            -e MOCK_LLM_BASE_URL=http://mock-llm:8001/v1
            -e MOCK_TARGET_BASE_URL=http://mock-target:8002
            -e MOCK_CAPABILITY_BASE_URL=http://mock-capability:8003
        )
    fi
    STARTED_API_CONTAINER="${container}"
    docker run -d \
        --name "${container}" \
        --label "com.docker.compose.project=${COMPOSE_PROJECT}" \
        --label "agent-eval.managed-by=release.sh" \
        --label "agent-eval.role=api" \
        --label "agent-eval.version=${tag}" \
        --restart unless-stopped \
        --stop-timeout 60 \
        --network "${network}" \
        --env-file "${ENV_FILE}" \
        -e TZ="${TZ:-Asia/Shanghai}" \
        -e APP_ENV="${RUNTIME_APP_ENV}" \
        -e DEBUG="${RUNTIME_DEBUG}" \
        -e APP_ROLE=api \
        -e WAIT_FOR_DB=true \
        -e AUTO_MIGRATE=false \
        -e INLINE_WORKER_ENABLED=false \
        -e APP_VERSION="${tag}" \
        -e DATABASE_URL="${RUNTIME_DATABASE_URL}" \
        -e REDIS_URL="${RUNTIME_REDIS_URL}" \
        -e LOG_DIR=/data/logs \
        -e LOG_SERVICE_NAME=api \
        -e POSTGRES_POOL_SIZE="${API_POSTGRES_POOL_SIZE:-${POSTGRES_POOL_SIZE:-8}}" \
        -e POSTGRES_MAX_OVERFLOW="${POSTGRES_MAX_OVERFLOW:--1}" \
        ${extra_env[@]+"${extra_env[@]}"} \
        --read-only \
        --tmpfs /tmp:rw,size=512m,mode=1777 \
        --security-opt no-new-privileges:true \
        --cap-drop ALL \
        --cpus "${BACKEND_CPU_LIMIT:-2.0}" \
        --memory "${BACKEND_MEM_LIMIT}" \
        --log-driver json-file \
        --log-opt max-size=20m \
        --log-opt max-file=5 \
        --ulimit nofile=65535:65535 \
        --health-cmd "python -c \"import json,sys,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3); d=json.loads(r.read()); sys.exit(0 if r.status==200 and d.get('status')=='ok' else 1)\"" \
        --health-interval 20s \
        --health-timeout 5s \
        --health-retries 5 \
        --health-start-period 25s \
        -v "${TRACE_VOLUME}:/data/traces" \
        -v "${LOG_HOST_PATH}:/data/logs" \
        "${IMAGE_PREFIX}/backend:${tag}" api >/dev/null
    wait_api_health "${container}"
}

run_worker_container() {
    local stage="$1" tag="$2" network="$3" container="$4"
    local service_name="worker-$(printf '%s' "${stage}" | tr '[:upper:]' '[:lower:]')"
    local worker_mem="${WORKER_MEM_LIMIT}"
    local extra_env=()
    if [[ "${DEMO_MODE}" == "true" ]]; then
        extra_env+=(
            -e MOCK_LLM_BASE_URL=http://mock-llm:8001/v1
            -e MOCK_TARGET_BASE_URL=http://mock-target:8002
            -e MOCK_CAPABILITY_BASE_URL=http://mock-capability:8003
        )
    fi
    STARTED_WORKER_CONTAINERS+=("${container}")
    docker run -d \
        --name "${container}" \
        --label "com.docker.compose.project=${COMPOSE_PROJECT}" \
        --label "agent-eval.managed-by=release.sh" \
        --label "agent-eval.role=worker" \
        --label "agent-eval.worker-stage=${stage}" \
        --label "agent-eval.version=${tag}" \
        --restart on-failure \
        --stop-timeout 1300 \
        --network "${network}" \
        --env-file "${ENV_FILE}" \
        -e TZ="${TZ:-Asia/Shanghai}" \
        -e APP_ENV="${RUNTIME_APP_ENV}" \
        -e DEBUG="${RUNTIME_DEBUG}" \
        -e APP_ROLE=worker \
        -e WAIT_FOR_DB=true \
        -e AUTO_MIGRATE=false \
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
        -e MALLOC_ARENA_MAX=2 \
        ${extra_env[@]+"${extra_env[@]}"} \
        --read-only \
        --tmpfs /tmp:rw,size=512m,mode=1777 \
        --security-opt no-new-privileges:true \
        --cap-drop ALL \
        --cpus "${WORKER_CPU_LIMIT:-2.0}" \
        --memory "${worker_mem}" \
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
        "${IMAGE_PREFIX}/backend:${tag}" worker >/dev/null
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
    log_warn "新 Worker 心跳未在 ${WORKER_READY_TIMEOUT}s 内全部注册，继续发布"
    return 0
}

wait_healthy() {
    local host port url deadline body
    host="${WEB_BIND_HOST:-127.0.0.1}"
    if [[ "${host}" == "0.0.0.0" || "${host}" == "::" ]]; then
        host="127.0.0.1"
    fi
    port="${WEB_PORT:-8080}"
    url="http://${host}:${port}/health"
    log_info "等待服务健康检查就绪: ${url}（最长 ${HEALTH_TIMEOUT}s）..."
    deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
    while [[ $(date +%s) -lt ${deadline} ]]; do
        if body="$(curl -fsS --max-time 3 "${url}" 2>/dev/null)" && printf '%s' "${body}" | grep -q '"status":"ok"'; then
            log_info "健康检查通过: ${body}"
            return 0
        fi
        sleep 2
    done
    log_error "健康检查超时，请检查日志: ${COMPOSE[*]} logs --tail=100 api frontend"
    return 1
}

record_history() {
    local op="$1" status="${2:-success}"
    mkdir -p "$(dirname "${HISTORY_FILE}")"
    printf '%s\t%s\t%s\t%s\n' "$(date -Iseconds)" "${op}" "${CURRENT_VERSION}" "${status}" >> "${HISTORY_FILE}"
}

# 事务失败自动回滚：在未 commit 前若任何步骤出错，恢复 upstream_api.inc、重载 Nginx，
# 并清理本次新建的未生效 API/Worker 容器，保障既有旧实例继续零中断对外服务。
on_release_exit() {
    local rc=$?
    set +e
    if [[ "${TX_ACTIVE}" == "true" && "${RELEASE_COMMITTED}" != "true" && "${rc}" -ne 0 ]]; then
        log_error "发布事务中断（exit=${rc}），开始自动回滚未提交变更..."
        if [[ "${UPSTREAM_SWITCHED}" == "true" && "${PREV_UPSTREAM_EXISTED}" == "true" ]]; then
            log_warn "恢复切换前的 upstream_api.inc 并重载 Nginx，将流量切回旧 API..."
            restore_upstream
            reload_frontend || log_warn "自动重载 frontend 失败，请手工检查 Nginx 状态。"
        fi
        local w
        if [[ ${#STARTED_WORKER_CONTAINERS[@]} -gt 0 ]]; then
            for w in "${STARTED_WORKER_CONTAINERS[@]}"; do
                [[ -z "${w}" ]] && continue
                log_warn "清理本次未生效的新 Worker 容器: ${w}"
                docker update --restart=no "${w}" >/dev/null 2>&1 || true
                docker stop -t 15 "${w}" >/dev/null 2>&1 || true
                docker rm -f "${w}" >/dev/null 2>&1 || true
            done
        fi
        if [[ -n "${STARTED_API_CONTAINER}" ]]; then
            log_warn "清理本次未生效的新 API 容器: ${STARTED_API_CONTAINER}"
            docker stop -t 15 "${STARTED_API_CONTAINER}" >/dev/null 2>&1 || true
            docker rm -f "${STARTED_API_CONTAINER}" >/dev/null 2>&1 || true
        fi
        record_history "${ACTION}" "failed" || true
        log_error "自动回滚完成，既有旧容器保持运行状态。"
    fi
    release_lock
    exit "${rc}"
}

# 阶段 A：拉起新 API → 探活 → 切流到新 API（保留旧 API 运行，待全链路就绪后再下线）。
stage_api_blue_green() {
    local network="$1"
    log_info "API 蓝绿启动与切流: ${NEW_API_CONTAINER}"
    snapshot_upstream
    run_api_container "${CURRENT_VERSION}" "${network}" "${NEW_API_CONTAINER}"
    write_upstream "${NEW_API_CONTAINER}"
    UPSTREAM_SWITCHED="true"
    sync_frontend_upstream "${NEW_API_CONTAINER}"
}

# 阶段 B：端到端健康校验通过后再优雅下线旧 API，并清理已退出历史 API 容器。
finalize_old_api_containers() {
    local network="$1" old stale_api
    while IFS= read -r old; do
        [[ -z "${old}" ]] && continue
        if [[ "${old}" != "${NEW_API_CONTAINER}" ]]; then
            log_info "停止旧 API 容器 ${old}（优雅停机 60s）"
            # m-10：显式 -t 60，与 compose stop_grace_period: 60s 对齐，
            # 避免 Docker 默认 10s 强杀导致在途请求/连接池回收不完整。
            docker stop -t 60 "${old}" >/dev/null || true
        fi
    done < <(list_managed_containers api running "${network}")

    while IFS= read -r stale_api; do
        [[ -z "${stale_api}" ]] && continue
        docker rm "${stale_api}" >/dev/null 2>&1 || true
    done < <(list_managed_containers api exited "${network}")
}

# 阶段 C：启动新版 Worker 并等待心跳注册（先不排空旧 Worker）。
stage_new_workers() {
    local network="$1" api_container="${NEW_API_CONTAINER}"
    log_info "启动新版 Worker: ${NEW_WORKER_QA_CONTAINER} / ${NEW_WORKER_DEV_CONTAINER}"
    run_worker_container QA "${CURRENT_VERSION}" "${network}" "${NEW_WORKER_QA_CONTAINER}"
    run_worker_container DEV "${CURRENT_VERSION}" "${network}" "${NEW_WORKER_DEV_CONTAINER}"
    wait_workers_registered "${api_container}" "${NEW_WORKER_QA_CONTAINER}" "${NEW_WORKER_DEV_CONTAINER}"
}

# 阶段 D：提交期软排空旧 Worker（关闭重启策略 + 写 DRAINING）并清理历史已退出容器。
drain_old_workers() {
    local network="$1" api_container="${NEW_API_CONTAINER}"
    # 旧 Worker 排空后以 75（on-failure 语义）退出，会被 --restart on-failure 自动拉起，
    # 导致旧版本继续注册为 ACTIVE、与新版本混跑。发版时先关闭旧 Worker 的重启策略，
    # 使其在途用例跑完后真正下线；新 Worker 仍保留 on-failure 以应对异常退出。
    local old_worker stale
    while IFS= read -r old_worker; do
        [[ -z "${old_worker}" ]] && continue
        if [[ "${old_worker}" != "${NEW_WORKER_QA_CONTAINER}" && "${old_worker}" != "${NEW_WORKER_DEV_CONTAINER}" ]]; then
            log_info "关闭旧 Worker 重启策略 ${old_worker}"
            docker update --restart=no "${old_worker}" >/dev/null || true
        fi
    done < <(list_managed_containers worker running "${network}")

    log_info "向旧 Worker 写 DRAINING（支持同 TAG 重发软排空，绝不强杀在途长用例）"
    docker exec "${api_container}" python -m agent_eval.ops_cli drain-old \
        --keep-version "${CURRENT_VERSION}" \
        --keep-worker-id "${NEW_WORKER_QA_CONTAINER}" \
        --keep-worker-id "${NEW_WORKER_DEV_CONTAINER}"

    # 清理历史上已经自然退出（Exited 0）的残余容器，不影响在途旧 Worker。
    while IFS= read -r stale; do
        [[ -z "${stale}" ]] && continue
        docker rm "${stale}" >/dev/null 2>&1 || true
    done < <(list_managed_containers worker exited "${network}")
}

print_dry_run_plan() {
    log_info "===== [DRY-RUN] 发布计划预演（未执行任何变更） ====="
    log_info "操作: ${ACTION} | 目标版本: ${CURRENT_VERSION} | 项目: ${COMPOSE_PROJECT}"
    log_info "环境文件: ${ENV_FILE} | APP_ENV=${RUNTIME_APP_ENV} | DEMO_MODE=${DEMO_MODE} | EXTERNAL_DB=${EXTERNAL_DB}"
    log_info "镜像策略: build=${BUILD_LOCAL}, pull=${PULL_IMAGES}, offline_bundle=${OFFLINE_BUNDLE:-none}"
    log_info "Compose 编排: ${COMPOSE_FILES[*]}"
    log_info "计划启动容器: ${NEW_API_CONTAINER}, ${NEW_WORKER_QA_CONTAINER}, ${NEW_WORKER_DEV_CONTAINER}"
    log_info "日志目录: ${LOG_HOST_PATH} | 互斥锁: ${LOCK_FILE}"
    log_info "执行步骤: 预检 → 备份(skip=${SKIP_BACKUP}) → db-init 迁移 → 新 API 探活与切流 → 端到端健康校验 → 新 Worker 注册 → 更新 cron → 软排空旧 Worker 与停旧 API → 写入历史"
    log_info "===== [DRY-RUN] 预检与计划校验全部通过 ====="
}

status_action() {
    "${COMPOSE[@]}" ps
    echo ""
    echo "独立蓝绿容器（项目: ${COMPOSE_PROJECT}）:"
    printf '%-48s %-24s %s\n' "NAMES" "STATUS" "VERSION"
    local role c line _n _s _v
    for role in api worker; do
        while IFS= read -r c; do
            [[ -z "${c}" ]] && continue
            line="$(docker ps --filter "name=^${c}$" --format '{{.Names}}\t{{.Status}}\t{{.Label "agent-eval.version"}}' | head -n1)"
            if [[ -n "${line}" ]]; then
                IFS=$'\t' read -r _n _s _v <<< "${line}"
                printf '%-48s %-24s %s\n' "${_n}" "${_s}" "${_v:-legacy}"
            fi
        done < <(list_managed_containers "${role}" running)
    done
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
            log_error "回滚必须通过 --version <tag> 指定目标版本，或使用 --previous 自动回滚到上一成功版本。"
            exit 1
        fi
        log_info "===== ${ACTION} 版本 ${CURRENT_VERSION} (dry_run=${DRY_RUN}) ====="
        preflight_check

        if [[ "${DRY_RUN}" == "true" ]]; then
            rollback_schema_preflight
            print_dry_run_plan
            exit 0
        fi

        trap 'on_release_exit' EXIT
        acquire_release_lock
        ensure_log_dirs
        load_offline_bundle

        if [[ "${BUILD_LOCAL}" == "true" ]]; then
            log_info "本机构建镜像..."
            "${COMPOSE[@]}" build
        elif [[ "${PULL_IMAGES}" == "true" ]]; then
            log_info "从镜像仓库拉取镜像..."
            "${COMPOSE[@]}" pull
        fi

        if [[ "${EXTERNAL_DB}" != "true" ]]; then
            log_info "确保内置 postgres 与 redis 就绪..."
            "${COMPOSE[@]}" up -d --wait postgres redis
            if [[ "${SKIP_BACKUP}" != "true" ]]; then
                if "${COMPOSE[@]}" exec -T postgres psql -U "${POSTGRES_USER:-agenteval}" -d "${POSTGRES_DB:-agent_eval}" \
                    -tAc "SELECT to_regclass('public.alembic_version')" 2>/dev/null | grep -q "alembic_version"; then
                    ENV_FILE="${ENV_FILE}" "${ROOT_DIR}/deploy/scripts/backup-db.sh" backup
                else
                    log_info "首次初始化库，跳过升级前备份。"
                fi
            fi
        fi

        if [[ "${DEMO_MODE}" == "true" ]]; then
            # 演示 Mock 仅补齐缺失实例：发版重建会瞬时打断旧 Worker 的在途请求，
            # 造成 ERROR / 提前退出，破坏零停机软排空验收。
            "${COMPOSE[@]}" up -d --no-recreate mock-llm mock-target mock-capability
        fi

        log_info "执行前向兼容迁移 (db-init)..."
        rollback_schema_preflight
        "${COMPOSE[@]}" run --rm db-init

        TX_ACTIVE="true"
        NETWORK="$(network_name)"

        # 1) 先切流新 API 并验证 Nginx → 新 API 全链路健康（旧 API 仍保活，异常可秒级自动回切）
        stage_api_blue_green "${NETWORK}"
        wait_healthy

        # 2) 新 API 验证通过后再拉起新版 Worker 与更新 cron
        stage_new_workers "${NETWORK}"
        log_info "更新 cron 服务..."
        "${COMPOSE[@]}" up -d --no-deps cron

        # 3) 最终提交期：排空旧 Worker → 优雅停止旧 API → 写入成功历史
        drain_old_workers "${NETWORK}"
        finalize_old_api_containers "${NETWORK}"
        record_history "${ACTION}" "success"
        RELEASE_COMMITTED="true"

        log_info "===== 版本 ${CURRENT_VERSION} ${ACTION} 成功（脚本返回 < 20s，旧 Worker 后台软排空）====="
        ;;
    *)
        usage >&2
        exit 1
        ;;
esac
