#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# 容器化发布 / 升级 / 回滚脚本
#
# 标准发布流程：
#   1. 环境与安全前置校验（拒绝默认密钥 / 校验 compose 配置）
#   2. 可选加载离线镜像包（并校验 sha256）或从仓库拉取指定版本镜像
#   3. 内置数据库自动执行发版前备份（pg_dump -Fc）
#   4. 执行 db-init（建库 + Alembic upgrade head + 内置权限/模板同步）
#   5. 顺序更新 backend（单 worker）与 frontend，并等待 /health 探活通过
#   6. 记录发布版本历史（deploy/.release-history），支持一键回滚
#
# 用法：
#   ./deploy/scripts/release.sh deploy --version v1.1.0
#   ./deploy/scripts/release.sh deploy --version v1.1.0 --offline-bundle deploy/dist/billing-qa-v1.1.0.tar.gz
#   ./deploy/scripts/release.sh deploy --version v1.1.0 --external-db
#   ./deploy/scripts/release.sh rollback --version v1.0.0
#   ./deploy/scripts/release.sh status
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${ENV_FILE:-${ROOT_DIR}/.env.docker}"
HISTORY_FILE="${ROOT_DIR}/deploy/.release-history"

ACTION="${1:-deploy}"
shift || true

TARGET_VERSION=""
OFFLINE_BUNDLE=""
EXTERNAL_DB="false"
DEMO_MODE="false"
SKIP_BACKUP="false"
PULL_IMAGES="false"
BUILD_LOCAL="false"
HEALTH_TIMEOUT=90

usage() {
    cat <<'EOF'
用法: deploy/scripts/release.sh <deploy|rollback|status> [选项]

选项:
  --env-file <path>          环境变量文件路径（默认: ./.env.docker）
  --version <tag>            目标发布或回滚的版本号（覆盖 .env.docker 中的 APP_VERSION）
  --offline-bundle <tar.gz>  从离线镜像包加载镜像（自动校验同名 .sha256）
  --pull                     从镜像仓库拉取目标版本镜像
  --build                    本机直接构建镜像（开发 / 单机源码发布）
  --external-db              使用外部托管 PostgreSQL / Redis（叠加 docker-compose.external-db.yml）
  --demo                     启用内置 Mock 演示模式（叠加 docker-compose.demo.yml）
  --skip-backup              跳过发版前数据库备份
  -h, --help                 显示帮助
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --env-file)
            ENV_FILE="$2"
            shift 2
            ;;
        --version)
            TARGET_VERSION="$2"
            shift 2
            ;;
        --offline-bundle)
            OFFLINE_BUNDLE="$2"
            shift 2
            ;;
        --pull)
            PULL_IMAGES="true"
            shift
            ;;
        --build)
            BUILD_LOCAL="true"
            shift
            ;;
        --external-db)
            EXTERNAL_DB="true"
            shift
            ;;
        --demo)
            DEMO_MODE="true"
            shift
            ;;
        --skip-backup)
            SKIP_BACKUP="true"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "[ERROR] 未知参数: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ ! -f "${ENV_FILE}" ]]; then
    echo "[ERROR] 未找到环境变量文件: ${ENV_FILE}" >&2
    echo "请先执行: cp deploy/.env.docker.example .env.docker && chmod 600 .env.docker" >&2
    exit 1
fi

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

if [[ -n "${TARGET_VERSION}" ]]; then
    export APP_VERSION="${TARGET_VERSION}"
fi
CURRENT_VERSION="${APP_VERSION:-latest}"

COMPOSE_FILES=(-f "${ROOT_DIR}/docker-compose.yml")
if [[ "${DEMO_MODE}" == "true" ]]; then
    COMPOSE_FILES+=(-f "${ROOT_DIR}/docker-compose.demo.yml")
elif [[ "${BUILD_LOCAL}" != "true" ]]; then
    COMPOSE_FILES+=(-f "${ROOT_DIR}/docker-compose.prod.yml")
fi
if [[ "${EXTERNAL_DB}" == "true" ]]; then
    COMPOSE_FILES+=(-f "${ROOT_DIR}/docker-compose.external-db.yml")
fi

COMPOSE=(docker compose --env-file "${ENV_FILE}" "${COMPOSE_FILES[@]}")

preflight_check() {
    local env_lower
    env_lower="$(printf '%s' "${APP_ENV:-prod}" | tr '[:upper:]' '[:lower:]')"
    if [[ "${DEMO_MODE}" != "true" && ( "${env_lower}" == "prod" || "${env_lower}" == "production" ) ]]; then
        if [[ -z "${SECRET_KEY:-}" || "${SECRET_KEY}" == "change-me-to-a-long-random-secret" ]]; then
            echo "[ERROR] 生产环境拒绝使用默认 SECRET_KEY，请先在 ${ENV_FILE} 中生成强随机密钥。" >&2
            exit 1
        fi
        if [[ "${ADMIN_PASSWORD:-}" == CHANGE_ME* ]]; then
            echo "[ERROR] 检测到 ${ENV_FILE} 中 ADMIN_PASSWORD 仍为占位值，请替换后再发布。" >&2
            exit 1
        fi
        if [[ "${EXTERNAL_DB}" == "true" ]]; then
            if [[ -z "${DATABASE_URL:-}" || -z "${REDIS_URL:-}" ]]; then
                echo "[ERROR] --external-db 模式下必须在 ${ENV_FILE} 中配置 DATABASE_URL 与 REDIS_URL。" >&2
                exit 1
            fi
        else
            if [[ -z "${POSTGRES_PASSWORD:-}" || "${POSTGRES_PASSWORD}" == CHANGE_ME* || -z "${REDIS_PASSWORD:-}" || "${REDIS_PASSWORD}" == CHANGE_ME* ]]; then
                echo "[ERROR] 内置数据库模式下必须设置非占位的 POSTGRES_PASSWORD 与 REDIS_PASSWORD。" >&2
                exit 1
            fi
        fi
    fi
    "${COMPOSE[@]}" config --quiet
}

load_offline_bundle() {
    if [[ -z "${OFFLINE_BUNDLE}" ]]; then
        return 0
    fi
    if [[ ! -f "${OFFLINE_BUNDLE}" ]]; then
        echo "[ERROR] 离线镜像包不存在: ${OFFLINE_BUNDLE}" >&2
        exit 1
    fi
    if [[ -f "${OFFLINE_BUNDLE}.sha256" ]]; then
        echo "[INFO] 校验离线镜像包 SHA256..."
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
    echo "[ERROR] 健康检查超时，请检查日志: ${COMPOSE[*]} logs --tail=100 backend frontend" >&2
    return 1
}

record_history() {
    local op="$1"
    mkdir -p "$(dirname "${HISTORY_FILE}")"
    printf '%s\t%s\t%s\n' "$(date -Iseconds)" "${op}" "${CURRENT_VERSION}" >> "${HISTORY_FILE}"
}

case "${ACTION}" in
    status)
        "${COMPOSE[@]}" ps
        if [[ -f "${HISTORY_FILE}" ]]; then
            echo ""
            echo "最近发布记录:"
            tail -n 10 "${HISTORY_FILE}"
        fi
        ;;
    deploy)
        echo "[INFO] ===== 开始发布版本 ${CURRENT_VERSION} ====="
        preflight_check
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
                # 仅当业务表已存在时执行升级前自动备份，首次全新部署静默跳过
                if "${COMPOSE[@]}" exec -T postgres psql -U "${POSTGRES_USER:-billingqa}" -d "${POSTGRES_DB:-batch_test}" \
                    -tAc "SELECT to_regclass('public.alembic_version')" 2>/dev/null | grep -q "alembic_version"; then
                    ENV_FILE="${ENV_FILE}" "${ROOT_DIR}/deploy/scripts/backup-db.sh" backup
                else
                    echo "[INFO] 检测到首次初始化库，跳过升级前备份。"
                fi
            fi
        fi

        if [[ "${DEMO_MODE}" == "true" ]]; then
            "${COMPOSE[@]}" up -d mock-llm mock-target mock-capability
        fi

        echo "[INFO] 执行数据库初始化与 Alembic 迁移 (db-init)..."
        "${COMPOSE[@]}" run --rm db-init

        echo "[INFO] 更新 backend（单 worker）与 frontend..."
        "${COMPOSE[@]}" up -d --no-deps --wait backend
        "${COMPOSE[@]}" up -d --no-deps --wait frontend

        wait_healthy
        record_history "deploy"
        echo "[INFO] ===== 版本 ${CURRENT_VERSION} 发布成功 ====="
        echo "[INFO] 回滚命令示例: ./deploy/scripts/release.sh rollback --version <上一版本号>"
        ;;
    rollback)
        if [[ -z "${TARGET_VERSION}" ]]; then
            echo "[ERROR] 回滚必须通过 --version <tag> 显式指定目标版本。" >&2
            if [[ -f "${HISTORY_FILE}" ]]; then
                echo "最近发布记录:" >&2
                tail -n 10 "${HISTORY_FILE}" >&2
            fi
            exit 1
        fi
        echo "[WARN] ===== 开始回滚应用镜像至版本 ${CURRENT_VERSION} ====="
        echo "[WARN] 注意：若新版本包含不可逆表结构变更，请先执行 deploy/scripts/backup-db.sh restore <backup.dump>。"
        preflight_check
        load_offline_bundle
        if [[ "${PULL_IMAGES}" == "true" ]]; then
            "${COMPOSE[@]}" pull backend frontend
        fi
        "${COMPOSE[@]}" up -d --no-deps --wait backend
        "${COMPOSE[@]}" up -d --no-deps --wait frontend
        wait_healthy
        record_history "rollback"
        echo "[INFO] ===== 已回滚至版本 ${CURRENT_VERSION} ====="
        ;;
    *)
        usage >&2
        exit 1
        ;;
esac
