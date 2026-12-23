#!/usr/bin/env bash
# Mutation-test booking, idempotency and schedule coverage against real Postgres.
#
# mutmut is installed at the version pinned in ci/tools.env, outside the
# project's dev extra and uv.lock. The active Python must already provide
# pytest and the application dependencies (the project .venv).
#
#   TEST_DATABASE_URL=... ci/mutation.sh REPORT_DIR
set -euo pipefail

report=${1:-mutation-report}
cd "$(dirname "$0")/.."
. ci/tools.env

: "${TEST_DATABASE_URL:?TEST_DATABASE_URL must point at a *_test database}"

mkdir -p "$report"
report=$(cd "$report" && pwd)

if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$(command -v python)" "mutmut==${MUTMUT_VERSION}"
else
  python -m ensurepip --upgrade >/dev/null
  python -m pip install --disable-pip-version-check --quiet "mutmut==${MUTMUT_VERSION}"
fi

rm -rf mutants html
python -m mutmut run
# mutmut marks a mutant timeout when a test run exceeds its limit. On this
# suite that is often a slow run, not a hang. Retest those mutants once so
# the report can tell survivors from timeouts.
python -m mutmut results | awk '/timeout/ { sub(/:$/, "", $1); print $1 }' >"$report/timeouts.txt" || true
while read -r mutant; do
  [ -n "$mutant" ] || continue
  python -m mutmut run "$mutant" || true
done <"$report/timeouts.txt"
python -m mutmut export-cicd-stats
python -m mutmut results >"$report/results.txt" || true

cp mutants/mutmut-cicd-stats.json "$report/mutmut-cicd-stats.json"
cp "$report/results.txt" "$report/survivors.txt"

python3 - "$report/mutmut-cicd-stats.json" "$report/summary.md" <<'PY'
import json
import sys
from pathlib import Path

stats = json.loads(Path(sys.argv[1]).read_text())
killed = int(stats.get("killed", 0))
survived = int(stats.get("survived", 0))
timeout = int(stats.get("timeout", 0))
suspicious = int(stats.get("suspicious", 0))
no_tests = int(stats.get("no_tests", 0))
total = killed + survived + timeout + suspicious
score = (100.0 * killed / total) if total else 0.0
lines = [
    f"Mutation score: {score:.1f}% ({killed} killed / {total} checked)",
    f"Survived: {survived}",
    f"Timeout: {timeout}",
    f"Suspicious: {suspicious}",
    f"No tests: {no_tests}",
]
Path(sys.argv[2]).write_text("\n".join(lines) + "\n")
print("\n".join(lines))
PY
