# syntax=docker/dockerfile:1
# Multi-stage build: uv resolves and installs into a venv, the runtime image
# contains only Python and that venv. Runs as UID/GID 1000 with /data as the
# single persistent volume.

FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Resolve dependencies first so source-only changes reuse the layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project --no-editable

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.14-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    FEEDER_CONFIG=/data/config.toml

RUN groupadd --gid 1000 feeder \
    && useradd --uid 1000 --gid 1000 --create-home feeder

WORKDIR /app
COPY --from=builder --chown=1000:1000 /app/.venv /app/.venv
RUN mkdir -p /data && chown 1000:1000 /data

USER 1000:1000
EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["python", "-m", "feeder"]
