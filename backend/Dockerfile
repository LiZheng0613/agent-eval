# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Builder — install Python dependencies into an isolated venv
# ==============================================================================
FROM python:3.14-slim AS builder

# 国内构建可通过 --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple 切换镜像源
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

RUN python -m venv /opt/venv

# Cache runtime dependencies before copying application source
COPY pyproject.toml ./
RUN /opt/venv/bin/pip install --upgrade pip setuptools wheel && \
    python -c "import pathlib, subprocess, tomllib; deps = tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['dependencies']; subprocess.check_call(['/opt/venv/bin/pip', 'install', '--no-cache-dir', *deps])"

# ==============================================================================
# Stage 2: Runtime — minimal non-root image
# ==============================================================================
FROM python:3.14-slim AS runtime

ARG APP_VERSION=dev
ARG VCS_REF=unknown
# 国内构建可通过 --build-arg APT_MIRROR=mirrors.tencent.com 切换 Debian 镜像源
ARG APT_MIRROR=deb.debian.org

LABEL org.opencontainers.image.title="agent-eval-backend" \
      org.opencontainers.image.description="企业级 AI Agent 自动化评测平台 - 后端服务" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}"

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    HOST=0.0.0.0 \
    PORT=8000

RUN sed -i "s@deb.debian.org@${APT_MIRROR}@g; s@security.debian.org@${APT_MIRROR}@g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; \
    apt-get update && \
    apt-get install -y --no-install-recommends tzdata && \
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime && \
    echo "${TZ}" > /etc/timezone && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd --gid 10001 agenteval && \
    useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --create-home agenteval

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY pyproject.toml alembic.ini ./
COPY agent_eval ./agent_eval
COPY mock_servers ./mock_servers
COPY migrations ./migrations
COPY scripts ./scripts
COPY docker-entrypoint.sh ./docker-entrypoint.sh

# Editable install keeps agent_eval in /app so migrations.py / config.py resolve
# BACKEND_ROOT = Path(__file__).resolve().parents[2] -> /app
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps --no-build-isolation -e . && \
    sed -i 's/\r$//' /app/docker-entrypoint.sh && \
    chmod 0755 /app/docker-entrypoint.sh && \
    chown -R agenteval:agenteval /app /opt/venv && \
    mkdir -p /data/traces /data/logs && \
    chown 10001:10001 /data/traces /data/logs

USER agenteval

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import json, os, sys, urllib.request; port = os.getenv('PORT', '8000'); r = urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3); d = json.loads(r.read()); sys.exit(0 if r.status == 200 and d.get('status') == 'ok' else 1)"

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["api"]
