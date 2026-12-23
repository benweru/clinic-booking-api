#!/usr/bin/env bash
# Repeat the concurrency and idempotency tests to expose flakes.
#
#   REPEAT_COUNT=20 ci/repeat-concurrency.sh
#
# Uses pytest from PATH. TEST_DATABASE_URL must point at a *_test database.
set -euo pipefail

repeats=${REPEAT_COUNT:-20}
cd "$(dirname "$0")/.."

if ! [[ $repeats =~ ^[1-9][0-9]*$ ]]; then
  echo "REPEAT_COUNT must be a positive integer, got '${repeats}'" >&2
  exit 2
fi

echo "Repeating concurrency and idempotency tests ${repeats} times"
for run in $(seq 1 "$repeats"); do
  echo "== repeat ${run}/${repeats}"
  python -m pytest -q tests/test_concurrency.py tests/test_idempotency.py
done
echo "All ${repeats} repeats passed"
