# Images are pinned to multi-arch index digests, so the same line builds on
# Apple Silicon (linux/arm64) and on Render (linux/amd64). Dependabot updates them.
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv


FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base

WORKDIR /app

# The virtual environment is on PATH so alembic, uvicorn and python resolve to
# the locked versions without activation.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}"

RUN addgroup --system appuser && adduser --system --ingroup appuser appuser


# Installs the locked runtime dependencies. uv stays in this stage and in dev, so
# it is not part of the runtime image.
FROM base AS deps

ENV UV_COMPILE_BYTECODE=1 \
    UV_NO_CACHE=1 \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PYTHON_DOWNLOADS=never

COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./

RUN uv sync --locked


FROM deps AS dev

RUN uv sync --locked --extra dev

COPY README.md alembic.ini ./
COPY alembic/ ./alembic/
COPY app/ ./app/
COPY scripts/ ./scripts/
COPY ci/ ./ci/
COPY tests/ ./tests/

USER appuser

CMD ["pytest", "-q", "-p", "no:cacheprovider"]


# Final stage: Render builds the last stage in the Dockerfile.
# The default CMD binds uvicorn to 0.0.0.0:$PORT without running migrations
# automatically. On Render Free tier, set the Docker Command to:
#   sh scripts/start.sh
# On paid Render services, keep the default CMD and configure the Pre-Deploy
# Command to:
#   alembic upgrade head
FROM base AS runtime

COPY --from=deps /app/.venv ./.venv
COPY pyproject.toml README.md alembic.ini ./
COPY alembic/ ./alembic/
COPY app/ ./app/
COPY scripts/ ./scripts/

USER appuser

EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]

# The commit this image was built from, reported by GET /version. CI passes GIT_SHA; local
# builds report "unknown". Kept last so a new commit does not invalidate earlier layers.
ARG GIT_SHA=unknown
ENV GIT_SHA=${GIT_SHA}
LABEL org.opencontainers.image.title="clinic-booking-api" \
      org.opencontainers.image.source="https://github.com/benweru/clinic-booking-api" \
      org.opencontainers.image.revision="${GIT_SHA}"
