#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# PostgreSQL 容器化备份与恢复脚本
#
# 用法：
#   ./deploy/scripts/backup-db.sh backup [输出目录]
#   ./deploy/scripts/backup-db.sh restore <backup.dump>
# ==============================================================================

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${ENV_FILE:-${ROOT_DIR}/.env.docker}"
ACTION="${1:-backup}"

if [[ ! -f "${ENV_FILE}" ]]; then
    echo "[ERROR] 未找到环境变量文件: ${ENV_FILE}" >&2
    exit 1
fi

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

load_env_file "${ENV_FILE}"

COMPOSE=(docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml")
PG_USER="${POSTGRES_USER:-agenteval}"
PG_DB="${POSTGRES_DB:-agent_eval}"

# R2 FINAL-32：恢复前对全部在线 Worker 写 DRAINING，并等待在途用例排空（最长 RESTORE_DRAIN_TIMEOUT 秒）。
# 通过任一在线 API 容器内的 ops_cli 操作 Redis Worker 注册表，不直接触碰在途用例。
drain_workers_before_restore() {
    local api_container deadline workers_busy
    api_container="$(docker ps --filter 'name=ae-api-' --format '{{.Names}}' | head -n 1 || true)"
    if [[ -z "${api_container}" ]]; then
        echo "[WARN] 未找到在线 API 容器，无法调用 ops_cli drain-old，跳过软排空。"
        return 0
    fi
    echo "[INFO] 向全部 Worker 写 DRAINING（keep-version=__restore_none__，不保留任何 Worker）..."
    if ! docker exec "${api_container}" python -m agent_eval.ops_cli drain-old \
        --keep-version "__restore_none__" >/dev/null 2>&1; then
        echo "[WARN] ops_cli drain-old 调用失败（Redis 不可达或 CLI 异常），继续按超时停止容器。"
        return 0
    fi
    deadline=$(( $(date +%s) + ${RESTORE_DRAIN_TIMEOUT:-600} ))
    while [[ $(date +%s) -lt ${deadline} ]]; do
        workers_busy="$(docker exec "${api_container}" python -m agent_eval.ops_cli list 2>/dev/null \
            | awk '$2 == "RUNNING" || $2 == "DRAINING" { if ($5 + 0 > 0) busy++ } END { print busy + 0 }' || echo 0)"
        if [[ "${workers_busy:-0}" -eq 0 ]]; then
            echo "[INFO] Worker 在途用例已排空。"
            return 0
        fi
        sleep 5
    done
    echo "[WARN] 等待 ${RESTORE_DRAIN_TIMEOUT:-600}s 后仍有 Worker 存在在途用例，继续停止容器（将按 RESTORE_STOP_TIMEOUT 优雅停止）。"
}

case "${ACTION}" in
    backup)
        BACKUP_DIR="${2:-${ROOT_DIR}/deploy/backups}"
        mkdir -p "${BACKUP_DIR}"
        STAMP="$(date +%Y%m%d_%H%M%S)"
        OUT_FILE="${BACKUP_DIR}/${PG_DB}_${STAMP}.dump"
        echo "[INFO] 正在备份数据库 ${PG_DB} -> ${OUT_FILE}"
        "${COMPOSE[@]}" exec -T postgres pg_dump -U "${PG_USER}" -d "${PG_DB}" -Fc > "${OUT_FILE}"
        if [[ ! -s "${OUT_FILE}" ]]; then
            rm -f "${OUT_FILE}"
            echo "[ERROR] 备份产物为空，请检查 postgres 容器状态。" >&2
            exit 1
        fi
        echo "[INFO] 备份完成: ${OUT_FILE} ($(du -h "${OUT_FILE}" | cut -f1))"
        ;;
    restore)
        DUMP_FILE="${2:-}"
        if [[ -z "${DUMP_FILE}" || ! -f "${DUMP_FILE}" ]]; then
            echo "[ERROR] 请提供有效的备份文件路径: backup-db.sh restore <file.dump>" >&2
            exit 1
        fi
        echo "[WARN] 即将使用 ${DUMP_FILE} 覆盖恢复数据库 ${PG_DB}，先停止蓝绿 API / Worker / cron 写入..."
        # 蓝绿 API 与 Worker 是 release.sh 通过 docker run 启动的独立容器，
        # 并不在 compose 服务中；必须直接按容器名停止，不能用 compose stop。
        RESTORE_CONTAINERS=()
        while IFS= read -r name; do
            [[ -n "${name}" ]] && RESTORE_CONTAINERS+=("${name}")
        done < <(
            docker ps \
                --filter 'name=ae-api-' \
                --filter 'name=ae-worker-' \
                --filter 'name=agent-eval-cron-' \
                --format '{{.Names}}'
        )
        # R2 FINAL-32：先向全部 Worker 写 DRAINING 并等待在途用例排空（有上限），
        # 避免直接 docker stop 的 10s SIGKILL 把正在运行的用例杀成 ERROR(WORKER_LOST)。
        drain_workers_before_restore
        if [[ ${#RESTORE_CONTAINERS[@]} -gt 0 ]]; then
            docker stop -t "${RESTORE_STOP_TIMEOUT:-1250}" "${RESTORE_CONTAINERS[@]}" >/dev/null || true
        fi
        restore_containers_start() {
            if [[ ${#RESTORE_CONTAINERS[@]} -eq 0 ]]; then
                return
            fi
            echo "[INFO] 重新启动 API / Worker / cron 容器..."
            local name
            for name in "${RESTORE_CONTAINERS[@]}"; do
                if ! docker start "${name}" >/dev/null 2>&1; then
                    sleep 1
                    if ! docker start "${name}" >/dev/null 2>&1; then
                        echo "[WARN] 容器 ${name} 启动失败，请手动检查" >&2
                    fi
                fi
            done
            # API 容器重启后 Docker 可能分配新 IP；reload nginx 重新解析 upstream，
            # 避免前端持续 502。
            local frontend
            frontend=$(docker ps --filter 'name=agent-eval-frontend-' --format '{{.Names}}' | head -n 1)
            if [[ -n "${frontend}" ]]; then
                docker exec "${frontend}" nginx -s reload >/dev/null 2>&1 || true
            fi
        }
        # 无论 pg_restore 成功与否，退出前都保证拉起已停止的容器，避免服务长期停机
        trap restore_containers_start EXIT
        restore_rc=0
        "${COMPOSE[@]}" exec -T postgres pg_restore \
            -U "${PG_USER}" -d "${PG_DB}" --clean --if-exists --no-owner --no-privileges < "${DUMP_FILE}" || restore_rc=$?
        if [[ "${restore_rc}" -ne 0 ]]; then
            echo "[WARN] pg_restore 退出码为 ${restore_rc}（部分场景为对象不存在或注释权限的良性警告），请结合上方输出确认恢复结果。" >&2
        fi
        echo "[INFO] 恢复流程完成。"
        ;;
    *)
        echo "用法: $0 {backup [dir] | restore <file.dump>}" >&2
        exit 1
        ;;
esac
