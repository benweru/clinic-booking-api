#!/bin/sh
set -e
# Deliberate failed-deploy probe. Render sets RENDER=true; CI does not.
# Exit before migrations so a failed start cannot change the production schema.
if [ -n "${RENDER:-}" ]; then
  echo "deliberate failed-deploy probe: refusing to start on Render" >&2
  exit 1
fi
alembic upgrade head
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --no-access-log
