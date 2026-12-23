FROM python:3.12-slim AS base

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN addgroup --system appuser && adduser --system --ingroup appuser appuser

COPY pyproject.toml README.md alembic.ini ./
COPY alembic/ ./alembic/
COPY app/ ./app/
COPY scripts/ ./scripts/

RUN chmod +x scripts/start.sh && pip install --no-cache-dir .


FROM base AS dev

RUN pip install --no-cache-dir ".[dev]"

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

USER appuser

EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
