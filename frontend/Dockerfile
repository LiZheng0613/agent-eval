# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Build Vue 3 + TypeScript static bundle
# ==============================================================================
FROM node:26-alpine AS builder

WORKDIR /app

# 国内构建可通过 --build-arg NPM_REGISTRY=https://mirrors.cloud.tencent.com/npm/ 切换镜像源
ARG NPM_REGISTRY=https://registry.npmjs.org
COPY package.json package-lock.json ./
RUN npm config set registry "${NPM_REGISTRY}" && npm ci

COPY . ./
RUN npm run build

# ==============================================================================
# Stage 2: Unprivileged Nginx runtime serving SPA + reverse proxy
# ==============================================================================
FROM nginxinc/nginx-unprivileged:1.30-alpine AS runtime

ARG APP_VERSION=dev
ARG VCS_REF=unknown
# 国内构建可通过 --build-arg APK_MIRROR=mirrors.tencent.com 切换 Alpine 镜像源
ARG APK_MIRROR=dl-cdn.alpinelinux.org

LABEL org.opencontainers.image.title="agent-eval-frontend" \
      org.opencontainers.image.description="企业级 AI Agent 自动化评测平台 - 前端与反向代理" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"

ENV TZ=Asia/Shanghai \
    BACKEND_UPSTREAM=backend:8000 \
    NGINX_ENVSUBST_FILTER=BACKEND_UPSTREAM

USER root
RUN sed -i "s@dl-cdn.alpinelinux.org@${APK_MIRROR}@g" /etc/apk/repositories && \
    apk add --no-cache tzdata && \
    cp "/usr/share/zoneinfo/${TZ}" /etc/localtime && \
    echo "${TZ}" > /etc/timezone
USER nginx

COPY --from=builder /app/dist /usr/share/nginx/html
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
# 默认上游；生产由 release.sh 挂载覆盖并 reload 实现蓝绿切换
COPY nginx/upstream_api.inc /etc/nginx/upstreams/api_upstream.inc
# 统一日志目录权限：创建 error.log 并放开为 0666，供 cron（10001）跨 UID 截断。
COPY --chmod=0755 nginx/05-log-perms.sh /docker-entrypoint.d/05-log-perms.sh

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/nginx-health || exit 1
