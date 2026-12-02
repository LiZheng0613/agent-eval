# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Build Vue 3 + TypeScript static bundle
# ==============================================================================
FROM node:22-alpine AS builder

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . ./
RUN npm run build

# ==============================================================================
# Stage 2: Unprivileged Nginx runtime serving SPA + reverse proxy
# ==============================================================================
FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime

ARG APP_VERSION=dev
ARG VCS_REF=unknown

LABEL org.opencontainers.image.title="billing-qa-frontend" \
      org.opencontainers.image.description="问账智能客服批量测试平台 - 前端与反向代理" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"

ENV TZ=Asia/Shanghai \
    BACKEND_UPSTREAM=backend:8000 \
    NGINX_ENVSUBST_FILTER=BACKEND_UPSTREAM

USER root
RUN apk add --no-cache tzdata && \
    cp "/usr/share/zoneinfo/${TZ}" /etc/localtime && \
    echo "${TZ}" > /etc/timezone
USER nginx

COPY --from=builder /app/dist /usr/share/nginx/html
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/nginx-health || exit 1
