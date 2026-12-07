#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# 镜像构建与打包脚本（支持私有仓库推送与离线内网 tar.gz 交付）
#
# 用法：
#   ./deploy/scripts/build.sh --tag v1.0.0
#   ./deploy/scripts/build.sh --tag v1.0.0 --registry registry.corp.local/qa --push
#   ./deploy/scripts/build.sh --tag v1.0.0 --export deploy/dist
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
REGISTRY=""
TAG=""
PUSH="false"
EXPORT_DIR=""
PLATFORM=""
ENV_FILE="${ENV_FILE:-${ROOT_DIR}/.env.docker}"

usage() {
    cat <<'EOF'
用法: deploy/scripts/build.sh [选项]

选项:
  --tag <version>        镜像版本标签（默认取 git describe / 短 SHA）
  --registry <prefix>    镜像仓库前缀（默认: agent-eval 或环境变量 IMAGE_REGISTRY）
  --platform <arch>      目标架构（例如 linux/amd64，可选）
  --push                 构建后推送至镜像仓库
  --export <dir>         构建后导出离线交付包 (<dir>/agent-eval-<tag>.tar.gz + .sha256)
  -h, --help             显示帮助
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
        --tag)
            TAG="$2"
            shift 2
            ;;
        --registry)
            REGISTRY="$2"
            shift 2
            ;;
        --platform)
            PLATFORM="$2"
            shift 2
            ;;
        --push)
            PUSH="true"
            shift
            ;;
        --export)
            EXPORT_DIR="$2"
            shift 2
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

VCS_REF="$(git -C "${ROOT_DIR}" rev-parse --short HEAD 2>/dev/null || echo unknown)"
if [[ -f "${ENV_FILE}" ]]; then
    load_env_file "${ENV_FILE}"
fi
REGISTRY="${REGISTRY:-${IMAGE_REGISTRY:-agent-eval}}"
TAG="${TAG:-${APP_VERSION:-}}"
if [[ -z "${TAG}" ]]; then
    TAG="$(git -C "${ROOT_DIR}" describe --tags --exact-match 2>/dev/null || echo "sha-${VCS_REF}")"
fi

BACKEND_IMAGE="${REGISTRY}/backend:${TAG}"
FRONTEND_IMAGE="${REGISTRY}/frontend:${TAG}"

BUILD_ARGS=(
    --build-arg "APP_VERSION=${TAG}"
    --build-arg "VCS_REF=${VCS_REF}"
)
# 构建源镜像地址：与 compose 构建保持一致，避免服务器访问 pypi/npm 官方源超时
[[ -n "${PIP_INDEX_URL:-}" ]] && BUILD_ARGS+=(--build-arg "PIP_INDEX_URL=${PIP_INDEX_URL}")
[[ -n "${NPM_REGISTRY:-}" ]] && BUILD_ARGS+=(--build-arg "NPM_REGISTRY=${NPM_REGISTRY}")
[[ -n "${APT_MIRROR:-}" ]] && BUILD_ARGS+=(--build-arg "APT_MIRROR=${APT_MIRROR}")
[[ -n "${APK_MIRROR:-}" ]] && BUILD_ARGS+=(--build-arg "APK_MIRROR=${APK_MIRROR}")
if [[ -n "${PLATFORM}" ]]; then
    BUILD_ARGS+=(--platform "${PLATFORM}")
fi

echo "[INFO] 开始构建镜像 (version=${TAG}, rev=${VCS_REF})"
echo "[INFO]   backend : ${BACKEND_IMAGE}"
echo "[INFO]   frontend: ${FRONTEND_IMAGE}"

docker build "${BUILD_ARGS[@]}" \
    -t "${BACKEND_IMAGE}" \
    -f "${ROOT_DIR}/backend/Dockerfile" \
    "${ROOT_DIR}/backend"

docker build "${BUILD_ARGS[@]}" \
    -t "${FRONTEND_IMAGE}" \
    -f "${ROOT_DIR}/frontend/Dockerfile" \
    "${ROOT_DIR}/frontend"

if [[ "${PUSH}" == "true" ]]; then
    echo "[INFO] 推送镜像至仓库..."
    docker push "${BACKEND_IMAGE}"
    docker push "${FRONTEND_IMAGE}"
fi

if [[ -n "${EXPORT_DIR}" ]]; then
    mkdir -p "${EXPORT_DIR}"
    BUNDLE="${EXPORT_DIR}/agent-eval-${TAG}.tar.gz"
    echo "[INFO] 导出离线镜像包: ${BUNDLE}"
    docker save "${BACKEND_IMAGE}" "${FRONTEND_IMAGE}" | gzip -c > "${BUNDLE}"
    if command -v sha256sum >/dev/null 2>&1; then
        (cd "${EXPORT_DIR}" && sha256sum "$(basename "${BUNDLE}")" > "$(basename "${BUNDLE}").sha256")
    elif command -v shasum >/dev/null 2>&1; then
        (cd "${EXPORT_DIR}" && shasum -a 256 "$(basename "${BUNDLE}")" > "$(basename "${BUNDLE}").sha256")
    fi
    echo "[INFO] 离线镜像包已生成: ${BUNDLE}"
fi

echo "[INFO] 构建完成。"
