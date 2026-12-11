ARG PYTHON_VERSION=3.12
ARG UV_VERSION=0.9.30

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# ---------------------------------------------------------------------------
# base: runtime OS packages, uv and the unprivileged app user
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS base

COPY --from=uv /uv /uvx /usr/local/bin/

# bash runs .sh scripts, git is used for the scripts repository (M2),
# tini reaps orphaned script processes and forwards signals.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends bash git tini \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 1000 marten \
    && useradd --uid 1000 --gid marten --home-dir /home/marten --create-home --shell /bin/bash marten

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

# ---------------------------------------------------------------------------
# deps: production dependencies and the app, installed into /app/.venv
# ---------------------------------------------------------------------------
FROM base AS deps

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --compile-bytecode

COPY README.md LICENSE ./
COPY src ./src
# Compiled catalogs are not committed; build them so they ship inside the installed package.
RUN pybabel -q compile -d src/marten/locales -D messages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --compile-bytecode

# ---------------------------------------------------------------------------
# test: `docker build --target test .` runs every check from tools/check.sh
# ---------------------------------------------------------------------------
FROM deps AS test

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project
COPY babel.cfg ./
COPY tools ./tools
COPY tests ./tests
COPY examples ./examples
COPY docs/spec.md docs/script-manifest.schema.json ./docs/
RUN --mount=type=cache,target=/root/.cache/uv \
    sh tools/check.sh

# ---------------------------------------------------------------------------
# dev: editable install; compose.dev.yaml mounts ./src and enables --reload
# ---------------------------------------------------------------------------
FROM deps AS dev

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked
COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/docker-entrypoint
RUN mkdir -p /scripts /config /data && chown marten:marten /data
ENV HOME=/home/marten UV_CACHE_DIR=/data/uv-cache
EXPOSE 8000
ENTRYPOINT ["tini", "--", "docker-entrypoint"]
CMD ["python", "-m", "marten", "serve", "--reload"]

# ---------------------------------------------------------------------------
# runtime: the production image
# ---------------------------------------------------------------------------
FROM base AS runtime

LABEL org.opencontainers.image.title="Marten" \
      org.opencontainers.image.description="Self-hosted web panel for running, scheduling and logging scripts" \
      org.opencontainers.image.source="https://github.com/DTroczyk/marten" \
      org.opencontainers.image.licenses="AGPL-3.0-only"

COPY --from=deps /app/.venv /app/.venv
COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/docker-entrypoint

RUN mkdir -p /scripts /config /data && chown marten:marten /data

ENV HOME=/home/marten \
    UV_CACHE_DIR=/data/uv-cache

VOLUME ["/scripts", "/config", "/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD ["python", "-m", "marten", "healthcheck"]

ENTRYPOINT ["tini", "--", "docker-entrypoint"]
CMD ["python", "-m", "marten", "serve"]
