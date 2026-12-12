FROM ubuntu:24.04

ARG TARGETARCH
ARG NODE_VERSION=v24.16.0
ARG DSH_VERSION=0.2.2-rc.5
ARG CODEX_VERSION=0.174.0-alpha.17

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    PATH="/opt/node/bin:/opt/vista-venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    git \
    iproute2 \
    procps \
    xz-utils \
    python3.12 \
    python3.12-venv \
    python3-pip \
    docker.io \
    bubblewrap \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 24 matching container architecture (arm64 / amd64)
RUN set -eux; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      arm64|aarch64) NODE_ARCH="arm64" ;; \
      amd64|x86_64)  NODE_ARCH="x64" ;; \
      *) echo "Unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fL --retry 3 "https://nodejs.org/dist/${NODE_VERSION}/node-${NODE_VERSION}-linux-${NODE_ARCH}.tar.xz" -o /tmp/node.tar.xz; \
    mkdir -p /opt/node; \
    tar -xJf /tmp/node.tar.xz -C /opt/node --strip-components=1; \
    rm -f /tmp/node.tar.xz; \
    node -v; npm -v

# Install System-2 DSH CLI globally and pinned Codex CLI runtime in /opt/vista-tools/codex
RUN npm install -g "@deepseek-ai/dsh@${DSH_VERSION}" --no-audit --no-fund \
    && dsh --version \
    && mkdir -p /opt/vista-tools/codex \
    && npm --prefix /opt/vista-tools/codex install --no-audit --no-fund "@openai/codex@${CODEX_VERSION}"

# Bootstrap DSH headless profile skeleton
RUN dsh --profile headless --help >/dev/null 2>&1 || true

# Create Python 3.12 venv and install Playwright Chromium BEFORE copying app code (fast rebuilds)
WORKDIR /opt/vista-game
RUN python3.12 -m venv /opt/vista-venv \
    && /opt/vista-venv/bin/pip install --upgrade pip \
    && /opt/vista-venv/bin/pip install "playwright==1.45.0" \
    && /opt/vista-venv/bin/playwright install --with-deps chromium

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY scripts ./scripts
COPY docker ./docker

RUN /opt/vista-venv/bin/pip install --no-build-isolation -e ".[cloudphone]" || /opt/vista-venv/bin/pip install -e ".[cloudphone]" \
    && chmod +x /opt/vista-game/docker/entrypoint.sh /opt/vista-game/scripts/*.sh

EXPOSE 8765 8766

ENTRYPOINT ["/opt/vista-game/docker/entrypoint.sh"]
