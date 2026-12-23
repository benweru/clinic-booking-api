#!/usr/bin/env bash
# Start the real runtime image against PostgreSQL and prove it works before it can ship:
# migrations, readiness, seeding, baked commit, booking race, and API contract fuzzing.
#
# Required environment:
#   IMAGE           image to run, by digest (registry/name@sha256:...)
#   EXPECTED_SHA    commit that GET /version must report
#   DATABASE_URL    empty database, as reached from inside DOCKER_NETWORK
#   DOCKER_NETWORK  user-defined Docker network the database is on
# Optional: API_PORT (host port, default 8000), LOG_DIR (default ./image-logs)
# Nightly overrides: BOOKING_RACE_REPEATS (default 1), SCHEMATHESIS_SEED,
# SCHEMATHESIS_MAX_EXAMPLES. Unset Schemathesis values keep ci/schemathesis.toml.
set -euo pipefail

: "${IMAGE:?}" "${EXPECTED_SHA:?}" "${DATABASE_URL:?}" "${DOCKER_NETWORK:?}"
api_port=${API_PORT:-8000}
log_dir=${LOG_DIR:-image-logs}
race_repeats=${BOOKING_RACE_REPEATS:-1}
if ! [[ $race_repeats =~ ^[1-9][0-9]*$ ]]; then
  echo "BOOKING_RACE_REPEATS must be a positive integer, got '${race_repeats}'" >&2
  exit 2
fi
cd "$(dirname "$0")/.."
. ci/tools.env

name="clinic-api-verify-${api_port}"
base="http://127.0.0.1:${api_port}"
mkdir -p "$log_dir"
log_dir=$(cd "$log_dir" && pwd)

fail() {
  echo "FAILED: $*" >&2
  exit 1
}

finish() {
  docker logs "$name" >"$log_dir/api.log" 2>&1 || true
  docker inspect --format '{{json .State}}' "$name" >"$log_dir/state.json" 2>&1 || true
  docker rm --force "$name" >/dev/null 2>&1 || true
}
trap finish EXIT

echo "== Start $IMAGE with sh scripts/start.sh"
# RENDER_GIT_COMMIT is a decoy: /version must report the baked commit, not the platform's.
docker run --detach --name "$name" --platform linux/amd64 \
  --network "$DOCKER_NETWORK" --publish "127.0.0.1:${api_port}:8000" \
  --env PORT=8000 --env DATABASE_URL --env "DIRECT_DATABASE_URL=${DATABASE_URL}" \
  --env RENDER_GIT_COMMIT=ffffffffffffffffffffffffffffffffffffffff \
  "$IMAGE" sh scripts/start.sh

echo "== Wait for /health/ready"
for _ in $(seq 60); do
  [ "$(docker inspect --format '{{.State.Running}}' "$name")" = true ] ||
    { docker logs --tail 50 "$name" >&2; fail "container exited during startup"; }
  if curl -fsS --max-time 5 "$base/health/ready" 2>/dev/null; then ready=1; break; fi
  sleep 2
done
[ "${ready:-}" = 1 ] || { docker logs --tail 50 "$name" >&2; fail "never became ready"; }

echo
echo "== Check the baked commit"
commit=$(curl -fsS "$base/version" | jq -r .commit)
[ "$commit" = "$EXPECTED_SHA" ] || fail "/version is ${commit}, expected ${EXPECTED_SHA}"
label=$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$name")
[ "$label" = "$EXPECTED_SHA" ] || fail "revision label is ${label}, expected ${EXPECTED_SHA}"
echo "$commit"

echo "== Seed"
docker exec "$name" python -m app.db.seed

echo "== Booking race: exactly one 201, the rest 409, then an idempotent replay"
echo "Repeating the race ${race_repeats} time(s)"
for race in $(seq 1 "$race_repeats"); do
  echo "-- race ${race}/${race_repeats}"
  python3 scripts/demo_concurrency.py --base-url "$base" --requests 20
done

echo "== Book a few appointments for the fuzzer to reschedule"
doctor=3007318e-9156-5f48-8588-beee7b872399
patient=1cb627d3-0c66-5d0f-a8a4-5820da783abe
# The first day at least a week away with four open slots, so weekends and holidays are skipped.
for offset in $(seq 7 21); do
  FUZZ_BOOKING_DATE=$(python3 -c 'import sys
from datetime import date, timedelta
print(date.today() + timedelta(days=int(sys.argv[1])))' "$offset")
  slots=$(curl -fsS "$base/doctors/$doctor/availability?date=$FUZZ_BOOKING_DATE" | jq -c '.slots[:4]')
  [ "$(jq length <<<"$slots")" = 4 ] && break
done
[ "$(jq length <<<"$slots")" = 4 ] || fail "no day with four open slots in the next three weeks"
export FUZZ_BOOKING_DATE
# Time off that ends in the past is 422, so give the fuzzer a future window on the same day.
export FUZZ_TIME_OFF_START="${FUZZ_BOOKING_DATE}T18:00:00+03:00"
export FUZZ_TIME_OFF_END="${FUZZ_BOOKING_DATE}T20:00:00+03:00"
echo "Booking on $FUZZ_BOOKING_DATE"
jq -c --arg d "$doctor" --arg p "$patient" \
  '.[] | {doctor_id: $d, patient_id: $p, start_time}' <<<"$slots" |
  while read -r booking; do
    curl -fsS -o /dev/null -w '%{http_code}\n' -H 'Content-Type: application/json' \
      --data "$booking" "$base/appointments"
  done

echo "== Fuzz the API against its OpenAPI schema"
schemathesis_args=(run "http://${name}:8000/openapi.json")
if [ -n "${SCHEMATHESIS_SEED:-}" ]; then
  echo "Schemathesis seed: ${SCHEMATHESIS_SEED}"
  schemathesis_args+=(--seed "$SCHEMATHESIS_SEED")
else
  echo "Schemathesis seed: value from ci/schemathesis.toml"
fi
if [ -n "${SCHEMATHESIS_MAX_EXAMPLES:-}" ]; then
  echo "Schemathesis max examples: ${SCHEMATHESIS_MAX_EXAMPLES}"
  schemathesis_args+=(--max-examples "$SCHEMATHESIS_MAX_EXAMPLES")
fi
docker run --rm --network "$DOCKER_NETWORK" \
  --env FUZZ_BOOKING_DATE --env FUZZ_TIME_OFF_START --env FUZZ_TIME_OFF_END \
  --volume "$PWD/ci/schemathesis.toml:/config/schemathesis.toml:ro" \
  "$SCHEMATHESIS_IMAGE" --config-file /config/schemathesis.toml \
  "${schemathesis_args[@]}" 2>&1 | tee "$log_dir/schemathesis.log"

echo "== Check the server survived"
[ "$(docker inspect --format '{{.State.Running}}' "$name")" = true ] || fail "container died"
if docker logs "$name" 2>&1 | grep '"status_code":5'; then
  fail "the API returned a 5xx during verification (requests listed above)"
fi

echo "VERIFIED: $IMAGE"
