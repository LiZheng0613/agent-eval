#!/bin/sh
# 统一日志目录权限：Nginx（UID 101）写日志，后端 cron（UID 10001）跨 UID 截断/归档。
# 入口脚本在容器启动时执行；所有失败都降级为告警，不能阻塞 Nginx 启动。
set -u

LOG_DIR="${NGINX_LOG_DIR:-/var/log/nginx}"

mkdir -p "${LOG_DIR}" 2>/dev/null || true
# 目录 0777 允许 10001 在该目录创建归档文件（不能加 sticky bit）。
chmod 0777 "${LOG_DIR}" 2>/dev/null || true
# error.log 固定为 0666：既允许 Nginx 续写，也允许 cron 以 10001 执行 r+b/truncate。
touch "${LOG_DIR}/error.log" 2>/dev/null || true
chmod 0666 "${LOG_DIR}/error.log" 2>/dev/null || true

exit 0
