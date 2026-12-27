# syntax=docker/dockerfile:1
# WebLens (AI-native-browser) container image.
#
# Runs the streamable-HTTP MCP server and the live dashboard on Python 3.12
# with the distribution's Chromium driven by WebLens' own DevTools-protocol
# engine (WEBLENS_BROWSER_BACKEND=devtools): no Playwright, no Node, no desktop.
# The process binds 0.0.0.0 inside the container, so `weblens serve` refuses to
# start unless WEBLENS_API_KEYS (or WEBLENS_HTTP_TOKEN) is supplied at runtime.
# See compose.yaml for a loopback-published local setup.

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Chromium plus fonts and the CA bundle for the governed browser backend.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        chromium \
        fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --system --gid 10001 weblens \
    && useradd --system --uid 10001 --gid weblens --create-home --home-dir /home/weblens weblens

WORKDIR /app

# Install only what the server needs: the browser extra (Playwright) is not
# required because the image drives the distro Chromium directly.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && rm -rf /app/src

ENV WEBLENS_BROWSER_BACKEND=devtools \
    WEBLENS_BROWSER_EXECUTABLE=/usr/bin/chromium \
    WEBLENS_BROWSER_AGENT_ENABLED=true \
    WEBLENS_BROWSER_DASHBOARD_ENABLED=true \
    WEBLENS_MCP_PROFILE=full \
    WEBLENS_HTTP_HOST=0.0.0.0 \
    WEBLENS_HTTP_PORT=8765 \
    WEBLENS_CACHE_DIR=/data \
    HOME=/home/weblens

VOLUME ["/data"]
EXPOSE 8765

USER weblens

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status == 200 else 1)"]

ENTRYPOINT ["weblens", "serve", "--http", "--host", "0.0.0.0", "--port", "8765"]
