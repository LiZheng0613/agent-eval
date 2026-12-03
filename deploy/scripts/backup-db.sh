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

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a

COMPOSE=(docker compose --env-file "${ENV_FILE}" -f "${ROOT_DIR}/docker-compose.yml")
PG_USER="${POSTGRES_USER:-billingqa}"
PG_DB="${POSTGRES_DB:-batch_test}"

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
                --filter 'name=bqb-api-' \
                --filter 'name=bqb-worker-' \
                --filter 'name=billing-qa-cron-' \
                --format '{{.Names}}'
        )
        if [[ ${#RESTORE_CONTAINERS[@]} -gt 0 ]]; then
            docker stop "${RESTORE_CONTAINERS[@]}" >/dev/null || true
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
            frontend=$(docker ps --filter 'name=billing-qa-frontend-' --format '{{.Names}}' | head -n 1)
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
