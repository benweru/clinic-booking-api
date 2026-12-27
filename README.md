# clinic-booking-api

A concurrency-safe REST API for a 24/7 clinic appointment booking system built with **FastAPI**, **PostgreSQL (Neon)**, **SQLAlchemy**, and **Alembic**.

> **Project Status:** Phase 6 complete (API, Migrations, Seed Data, Production Hardening, Observability, Keyset History Pagination, Audit Hardening, Tests, Docker, CI/CD & Live Deployment).  
> **Live API:** [https://clinic-booking-api-pau2.onrender.com](https://clinic-booking-api-pau2.onrender.com) ([OpenAPI Docs](https://clinic-booking-api-pau2.onrender.com/docs) · [Health](https://clinic-booking-api-pau2.onrender.com/health) · [Readiness](https://clinic-booking-api-pau2.onrender.com/health/ready))

[![CI](https://github.com/benweru/clinic-booking-api/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/benweru/clinic-booking-api/actions/workflows/ci-cd.yml)

## Pipeline guarantees

Details and local commands: [docs/ci-cd.md](docs/ci-cd.md).

| Guarantee | Evidence |
| --- | --- |
| One booked appointment per doctor slot | Partial unique index `uq_doctor_slot_booked`; container race in `ci/verify-image.sh`; `tests/test_concurrency.py` |
| Safe retries | `Idempotency-Key` replay; `tests/test_idempotency.py` |
| Image matches the commit | `GET /version`; digest checks in `image.yml` |
| Fixable high/critical CVEs blocked | Grype in `ci/scan-image.sh` |
| Merge gate | `ci-ok` is a required status check on `main` |

---

## Tech Stack

- **API & Validation:** Python 3.12, FastAPI, Pydantic
- **Database & Migrations:** PostgreSQL 16 (Neon in production), SQLAlchemy, Alembic
- **Testing & Quality:** pytest (191 PostgreSQL-backed tests, including multi-threaded concurrency, idempotency, and `EXPLAIN` index tests), branch coverage, strict mypy, Ruff, Squawk
- **Observability:** Pure ASGI `X-Request-ID` propagation, single-line structured JSON request logging, `/health` liveness + `/health/ready` DB readiness probe
- **Infrastructure & CI/CD:** Docker, Docker Compose, GitHub Actions, Render

---

## System Design Summary

The full architectural specification — including ERD, table constraints, SQL indexes, trade-off analyses, and engineering logs — lives in **[docs/system-design.md](docs/system-design.md)**.

### Core Architecture Highlights

- **Data Models:** `Doctor`, `WorkingHours` (local clinic minutes `0..1440` to represent 24/7 shifts cleanly including `23:30–24:00`), `ClinicHoliday`, `ScheduleOverride`, `DoctorTimeOff`, `Patient`, `Appointment` (`booked` / `cancelled`, soft cancellation with reason & timestamp), and `IdempotencyKey` (Stripe-style retry storage).
- **Timezone & Slot Discipline (`Africa/Nairobi`):** Rejects naive datetimes (`422`), stores UTC instants in PostgreSQL `TIMESTAMPTZ`, enforces strict 30-minute grid alignment (rejecting misaligned times like `09:10`), and enforces a **1-hour minimum notice** window consistently across availability, booking, and rescheduling.
- **Race-Condition-Safe Booking & Idempotency:** Uses PostgreSQL partial unique indexes on `(doctor_id, start_time) WHERE status = 'booked'` (`uq_doctor_slot_booked`) and `(patient_id, start_time) WHERE status = 'booked'` (`uq_patient_slot_booked`). Concurrent inserts serialize cleanly at the database index layer (`UniqueViolation` → `409 Conflict`), while cancelled rows drop out of the index so slots immediately become bookable again without deleting history. Optional `Idempotency-Key` headers on `POST /appointments` safely replay `201` responses (with `Idempotency-Replayed: true`) on network retries and reject key reuse with mismatched payloads (`409`).
- **24/7 Minimum-1-Doctor Coverage:** Supports all public holidays (`ClinicHoliday`), date overrides (`ScheduleOverride`), and doctor leave (`DoctorTimeOff` via `POST /doctors/{id}/time-off`), while enforcing that **at least one doctor is always on shift** for every 30-minute slot of every day (serialized via a transaction-scoped advisory lock on schedule reductions).
- **Dynamic Availability & Atomic Mutations:** Availability is computed dynamically per request over half-open Nairobi midnight bounds `[day_start, next_day_start)` rather than pre-generating slot tables. Cancellations and reschedules lock the target row with `SELECT ... FOR UPDATE` inside a single transaction so failures leave the original booking untouched.
- **Production Observability:** Every HTTP response (including `404`, `422`, and unhandled `500` errors) carries an `X-Request-ID` header and emits a single structured JSON log line to stdout (excluding query strings, bodies, and `Idempotency-Key` values). `/health` provides fast DB-free liveness checks while `/health/ready` verifies PostgreSQL connectivity (`200` / `503`).
- **Keyset-Paginated Patient History:** `GET /patients/{id}/appointments/history` serves full appointment history (past, upcoming, `booked`, and `cancelled`, with optional `?status=` filtering) using opaque base64url `(start_time, id)` keyset cursors backed by the composite index `ix_appointments_patient_start_id` on `(patient_id, start_time DESC, id DESC)` for index-seek pagination (`O(log N + limit)`) without scanning skipped pages or suffering offset drift.

### Deliberate Trade-Off: Fixed 30-Minute Slots vs `EXCLUDE USING gist (tstzrange)`

I intentionally modeled appointments as fixed 30-minute slots backed by B-tree partial unique indexes (`uq_doctor_slot_booked` and `uq_patient_slot_booked`) rather than introducing the `btree_gist` extension and `EXCLUDE USING gist` over `tstzrange(start_time, end_time)`:

- **Why B-tree partial unique indexes win here:** Because the service layer enforces strict `:00`/`:30` grid alignment and the database `CHECK` constraint `ck_appointments_duration_30m` enforces a fixed 30-minute duration, equality on `(doctor_id, start_time)` and `(patient_id, start_time)` is mathematically sufficient to prevent all overlapping bookings.
- **Avoiding unnecessary write & extension overhead:** Adding `btree_gist` + GiST exclusion indexes introduces extension setup and heavier GiST index write/maintenance cost on every insert and update without solving any additional correctness problem for fixed 30-minute slots.
- **Clean upgrade path:** If the clinic later introduces variable-duration visits (e.g., 15-, 45-, or 60-minute consultations), the migration path is well-defined: relax `ck_appointments_duration_30m`, replace the equality partial unique indexes with `EXCLUDE USING gist (doctor_id WITH =, tstzrange(start_time, end_time, '[)') WITH &&) WHERE (status = 'booked')` (plus the matching patient exclusion constraint), and map PostgreSQL `SQLSTATE 23P01` (`exclusion_violation`) to `409 Conflict`.

---

## API Endpoints

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Fast DB-free liveness check (`200 {"status": "ok"}`) |
| `GET` | `/health/ready` | Database readiness probe (`SELECT 1` → `200` ready / `503` unavailable) |
| `GET` | `/version` | Commit SHA baked into the image at build time (`unknown` for local builds) |
| `GET` | `/docs` | Interactive OpenAPI / Swagger documentation |
| `GET` | `/doctors` | List all doctors with their recurring weekly shifts (2 queries, no N+1) |
| `GET` | `/doctors/{id}/availability?date=YYYY-MM-DD` | Available 30-minute slots for a doctor on a given date |
| `POST` | `/doctors/{id}/time-off` | Record doctor leave while enforcing the 24/7 minimum-1-doctor coverage guard (`409` if unstaffed) |
| `POST` | `/patients` | Register a new patient (`409` on duplicate case-insensitive email) |
| `GET` | `/patients/{id}/appointments` | Paginated upcoming booked appointments sorted by `start_time` |
| `GET` | `/patients/{id}/appointments/history` | Full patient appointment history (keyset cursor pagination, optional `?status=booked\|cancelled`) |
| `GET` | `/clinic/holidays?year=YYYY` | List Kenyan public holidays for a year (defaults to current Nairobi year) |
| `POST` | `/appointments` | Book a 30-minute slot (supports optional `Idempotency-Key` header for safe retries) |
| `GET` | `/appointments/{id}` | Fetch a single appointment by ID (`booked`, `cancelled`, or past) |
| `PATCH` | `/appointments/{id}/cancel` | Soft-cancel a booking with a required reason |
| `PATCH` | `/appointments/{id}/reschedule` | Atomically move an active booking to a new slot/doctor |

---

## Local Setup & Running

### Option A: Docker Compose (Recommended)

Starts PostgreSQL 16 (with both `clinic` and `clinic_test` databases initialized automatically) and the FastAPI server (running `alembic upgrade head` on startup):

```bash
# Build and start PostgreSQL + API and wait for healthchecks
docker compose up -d --build --wait

# Seed the 5 doctors (24/7 roster), sample patients, and Kenyan public holidays (idempotent)
docker compose exec api python -m app.db.seed

# Run the full pytest suite inside Docker against clinic_test
docker compose --profile test run --rm test

# Tear down and wipe the local database volume when needed
docker compose down -v
```

> **Port overrides:** By default, Compose maps PostgreSQL to host port `55432` (avoiding conflicts with any local Postgres on `5432`) and the API to host port `8000`. Override either via environment variables if needed:
> ```bash
> POSTGRES_PORT=55433 API_PORT=8001 docker compose up -d --build --wait
> ```

### Option B: Local Python 3.12 Virtual Environment

```bash
# 1. Start only the PostgreSQL container (bound to 127.0.0.1:55432) and wait until ready
docker compose up -d --wait db

# 2. Configure environment variables (defaults match localhost:55432)
cp .env.example .env

# 3. Create a Python 3.12 venv and install dependencies
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 4. Run migrations and seed the database
alembic upgrade head
python -m app.db.seed

# 5. Start the API locally with auto-reload
uvicorn app.main:app --reload

# 6. Run tests and linter
pytest -q
ruff check .
```

Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

---

## Endpoint Examples (`curl`)

The examples below use two deterministic seeded IDs created by `python -m app.db.seed`:
- **Doctor:** Dr. Brian Kamau (`3007318e-9156-5f48-8588-beee7b872399`, Mon–Fri `08:00–16:00` `Africa/Nairobi`)
- **Patient:** Grace Njeri (`1cb627d3-0c66-5d0f-a8a4-5820da783abe`)

```bash
DOCTOR_ID="3007318e-9156-5f48-8588-beee7b872399"
PATIENT_ID="1cb627d3-0c66-5d0f-a8a4-5820da783abe"

# Compute the next Monday in Africa/Nairobi (guaranteed >= 1 day in the future)
DATE=$(python3 -c "from datetime import datetime, timedelta; from zoneinfo import ZoneInfo; d = datetime.now(ZoneInfo('Africa/Nairobi')).date(); print((d + timedelta(days=(7 - d.weekday()) or 7)).isoformat())")

# 1. Liveness and database readiness checks
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/health/ready

# 2. Discover doctors and their 24/7 shifts
curl -s http://127.0.0.1:8000/doctors

# 3. Check Dr. Brian's available 30-minute slots on that Monday
curl -s "http://127.0.0.1:8000/doctors/${DOCTOR_ID}/availability?date=${DATE}"

# 4. Book a 10:00 EAT (+03:00) slot with an Idempotency-Key
IDEM_KEY="booking-${DATE}-grace-1000"
APPT_ID=$(curl -s -X POST http://127.0.0.1:8000/appointments \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: ${IDEM_KEY}" \
  -d "{\"doctor_id\":\"${DOCTOR_ID}\",\"patient_id\":\"${PATIENT_ID}\",\"start_time\":\"${DATE}T10:00:00+03:00\"}" \
  | python3 -c "import sys, json; print(json.load(sys.stdin)['id'])")
echo "Booked appointment: ${APPT_ID}"

# 5. Safely replay the exact same request (returns 201 + Idempotency-Replayed: true + same ID)
curl -i -s -X POST http://127.0.0.1:8000/appointments \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: ${IDEM_KEY}" \
  -d "{\"doctor_id\":\"${DOCTOR_ID}\",\"patient_id\":\"${PATIENT_ID}\",\"start_time\":\"${DATE}T10:00:00+03:00\"}"

# 6. List Grace's upcoming booked appointments
curl -s "http://127.0.0.1:8000/patients/${PATIENT_ID}/appointments"

# 7. Reschedule the booking to 10:30 EAT (+03:00)
curl -s -X PATCH "http://127.0.0.1:8000/appointments/${APPT_ID}/reschedule" \
  -H "Content-Type: application/json" \
  -d "{\"start_time\":\"${DATE}T10:30:00+03:00\"}"

# 8. Soft-cancel the appointment with a reason
curl -s -X PATCH "http://127.0.0.1:8000/appointments/${APPT_ID}/cancel" \
  -H "Content-Type: application/json" \
  -d '{"reason":"Schedule conflict"}'

# 9. Request doctor time off (returns 201 when another doctor covers the shift, 409 if clinic would be unstaffed)
curl -s -X POST "http://127.0.0.1:8000/doctors/${DOCTOR_ID}/time-off" \
  -H "Content-Type: application/json" \
  -d "{\"start_time\":\"${DATE}T08:00:00+03:00\",\"end_time\":\"${DATE}T12:00:00+03:00\",\"reason\":\"Conference\"}"

# 10. Book a second slot (13:00 EAT, outside the 08:00–12:00 time off) so Grace has 2 history records,
#     then walk both pages using keyset cursor pagination (limit=1)
curl -s -X POST http://127.0.0.1:8000/appointments \
  -H "Content-Type: application/json" \
  -d "{\"doctor_id\":\"${DOCTOR_ID}\",\"patient_id\":\"${PATIENT_ID}\",\"start_time\":\"${DATE}T13:00:00+03:00\"}"

PAGE1=$(curl -s "http://127.0.0.1:8000/patients/${PATIENT_ID}/appointments/history?limit=1")
echo "${PAGE1}"
NEXT_CURSOR=$(printf '%s' "${PAGE1}" | python3 -c "import sys, json; print(json.load(sys.stdin)['next_cursor'])")
curl -s -G "http://127.0.0.1:8000/patients/${PATIENT_ID}/appointments/history" \
  --data-urlencode "limit=1" \
  --data-urlencode "cursor=${NEXT_CURSOR}"
```

### Live Concurrency & Idempotency Demo

Run the zero-dependency stdlib demo script against your local stack or the live Render deployment. It fires `N` simultaneous booking requests for the same doctor and slot using a `threading.Barrier(N)`, verifies `1x 201 Created` and `(N-1)x 409 Conflict`, replays the winning `Idempotency-Key` to verify `Idempotency-Replayed: true`, and cancels the booked slot in `finally`:

```bash
# Against local Docker Compose / uvicorn
BASE_URL=http://127.0.0.1:8000 python3 scripts/demo_concurrency.py

# Against the live Render deployment (waits for Render Free cold start automatically)
python3 scripts/demo_concurrency.py --base-url https://clinic-booking-api-pau2.onrender.com --requests 5
```

---

## CI/CD & Render + Neon Deployment

### GitHub Actions Pipeline (`.github/workflows/ci-cd.yml`)

- **On every Pull Request to `main` and push to `main`:**
  - `checks` spins up a PostgreSQL 16 service container, installs the versions pinned in `uv.lock` (`uv sync --locked --extra dev`), runs `ruff check .` and `ruff format --check .`, applies `alembic upgrade head` + `alembic check`, and runs `python -m app.db.seed`.
  - `quality` (`quality.yml`) runs strict `mypy`, the full `pytest` suite with a branch coverage floor, and two gates for new migrations: a Squawk lint of their SQL, and an upgrade of a seeded database that must keep every row. It also reviews new dependencies for high-severity vulnerabilities, which GitHub supports only on public repositories; until then that job passes with a notice.
  - `workflow-lint` runs `actionlint` and `zizmor`, and verifies `.github/workflows/actions.lock`, which pins every action to a commit.
  - `image` (`.github/workflows/image.yml`) builds the runtime image once, starts it against PostgreSQL, checks `/version`, runs the booking race and Schemathesis, and scans it with Grype. On `main` it then publishes that same image to GHCR by digest.
  - `ci-ok` passes only if every job above succeeded. A skipped or cancelled job counts as a failure.
- **On push to `main`:** Only after `ci-ok` passes does the `deploy` job run, in the `production` environment and the non-cancelling `render-deploy-main` group. It verifies the image's build attestation, asks Render to deploy that exact digest, waits for `/version` to report the commit, runs read-only smoke tests, and only then moves the `production` image tag. If the new version goes live but fails its smoke tests, it redeploys the previous `production` image, but only when both images have the same Alembic head. The job stays red either way.
- **Nightly and weekly:** `nightly.yml` repeats the race tests, runs a longer Schemathesis pass, and rescans the `production` image. `mutation.yml` mutation-tests booking, idempotency and schedule coverage and is non-blocking. Both run from `main` after merge. See [docs/ci-cd.md](docs/ci-cd.md).

After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`. After adding or changing a `uses:` line, run `gh actions-lock` ([extension](https://github.com/github/gh-actions-lock)) and commit `actions.lock`. CI fails if either file is out of date.

`uv lock` ignores releases less than 7 days old (`exclude-newer` in `pyproject.toml`). This also blocks Dependabot security updates to a version that new. To take an urgent fix sooner:

1. Add an exception under `[tool.uv]`, with a comment linking the advisory: `exclude-newer-package = { somepackage = false }`. List companion packages too, such as `psycopg` and `psycopg-binary`.
2. Run `uv lock --upgrade-package somepackage` and commit `pyproject.toml` and `uv.lock` together.
3. Once the release is 7 days old, remove the exception, run `uv lock` and commit both files again.

To run the migration gates locally before opening a PR (the second one recreates `clinic_upgrade_test`):

```bash
python -m scripts.migration_gate lint --base origin/main
python -m scripts.migration_gate upgrade-test --base origin/main
```

### Render + Neon Production Setup

1. **Create a Neon PostgreSQL project** and copy both connection strings (using the `postgresql+psycopg://` driver prefix):
   - `DATABASE_URL` — Neon **pooled** connection string (used by FastAPI workers).
   - `DIRECT_DATABASE_URL` — Neon **direct (unpooled)** connection string (used by Alembic migrations).
2. **Point the existing Render Web Service at the GHCR image** (Settings > Build > Source). Image-backed services do not auto-deploy when a tag moves; GitHub Actions triggers each deploy through the deploy hook, passing the exact digest as `imgURL`. After the first verified deploy has moved the `production` tag, set the service image to `ghcr.io/benweru/clinic-booking-api:production` so a restart pulls the last image that passed its smoke tests. Until that tag exists, use the digest or commit tag that `main` published:
   - **Runtime:** a prebuilt image. The image runs as non-root `appuser` and binds uvicorn to `0.0.0.0:$PORT`.
   - **Health Check Path:** `/health`
   - **Environment Variables:** Set `DATABASE_URL` and `DIRECT_DATABASE_URL`. Leave `GIT_SHA` unset so `/version` reports the commit baked into the image.
   - **Migrations:**
     - On **Render Free tier** (no Pre-Deploy Command): set **Docker Command** to `sh scripts/start.sh` so migrations run before uvicorn starts.
     - On **paid Render tiers**: leave the default Dockerfile `CMD` and set **Pre-Deploy Command** to `alembic upgrade head`.
3. **Wire the GitHub Actions Deploy Hook:** Copy the Render service's **Deploy Hook URL** and save it as the `RENDER_DEPLOY_HOOK_URL` secret of the `production` environment in GitHub, limited to `main`. Image-backed services reject a Git `ref` and expect a URL-encoded `imgURL`.
4. **Seed Neon once:** After the first deploy finishes running migrations, seed Neon from your local machine (Render Free tier has no SSH or dashboard shell):
   ```bash
   DATABASE_URL="<neon-pooled-url>" DIRECT_DATABASE_URL="<neon-direct-url>" python -m app.db.seed
   ```
   (Safe to re-run — seeding is idempotent and preserves any customized doctor working hours.)

---

## AI Reflection

I built this project using a structured 4-stage multi-agent workflow — **Planner → Adversarial Plan Reviewer → Builder → Code Reviewer** — where each phase plan was critiqued before implementation and major changes went through an independent review pass before merging to `main`. Treating AI as specialized teammates (one designing and shipping, the other actively trying to break assumptions) produced far better engineering than prompting for code in one shot.

Six concrete moments from this repo show where that workflow actually paid off — and where human judgment still had to steer it:

1. **The `24:00:00` midnight trap.** Early on, I pushed to make the clinic genuinely 24/7 with a minimum-1-doctor coverage invariant across weekends and Kenyan public holidays. My first draft modeled `WorkingHours` with PostgreSQL `TIME` columns (`16:00:00` to `24:00:00`). During adversarial plan review, I caught that while PostgreSQL accepts `TIME '24:00:00'`, Python's `datetime.time` caps at `23:59:59.999999` — so evening shifts would either crash on deserialization or silently drop the `23:30–00:00` slot. Pivoting to local minutes since midnight (`0..1440`, multiples of 30) eliminated the boundary bug completely and made `format_minutes_hhmm(1440) -> "24:00"` trivial.
2. **Real bugs caught by adversarial code review before `main`.** Even with green tests, the Code Reviewer stage caught subtle production hazards: mapping psycopg3's `orig.sqlstate` instead of psycopg2's `pgcode`, rejecting >6 fractional second digits (`10:00:00.0000001+03:00`) before Python's `datetime.fromisoformat()` could silently truncate them, calling `db.refresh()` *before* `db.commit()` so post-commit updates couldn't race into responses, avoiding raw exception tracebacks in request logs (logging only `error_type` so SQL bind parameters containing emails or idempotency keys never leak), and adding a `pg_advisory_xact_lock_shared` lock on bookings/reschedules so they stay 100% parallel with each other while serializing cleanly against exclusive `add_time_off` mutations.
3. **Why idempotency keys race on the booking index first.** While planning Phase 4's Stripe-style `Idempotency-Key` support, it looked tempting to only handle `UniqueViolation` on `pk_idempotency_keys`. Tracing the actual execution order under `READ COMMITTED` revealed a sharper truth: two identical concurrent retries both miss the initial key lookup and collide on `uq_doctor_slot_booked` (or `uq_patient_slot_booked`) *before* either loser ever touches `idempotency_keys`. Rolling back first so the subsequent `SELECT` runs in a fresh `READ COMMITTED` snapshot — and then re-checking `idempotency_keys` before falling through to `409 Conflict` — turned what would have been a false `409` on concurrent retries into a clean `201` replay with `Idempotency-Replayed: true`.
4. **Deliberately rejecting GiST exclusion indexes (`EXCLUDE USING gist` / `tstzrange`) for fixed 30-minute slots.** It is easy to reach for `btree_gist` and `EXCLUDE USING gist` over `tstzrange(start_time, end_time)` because it sounds more general. I intentionally passed on it: for fixed 30-minute slots aligned to `:00`/`:30`, B-tree partial unique indexes on `(doctor_id, start_time)` and `(patient_id, start_time)` already guarantee zero overlaps with simpler operations and without paying GiST write/maintenance overhead on every booking mutation. Instead of paying that tax prematurely, I documented `EXCLUDE USING gist` on `tstzrange` + `SQLSTATE 23P01` mapping as the exact migration path if the clinic ever introduces variable-length visits.
5. **Where my own engineering judgment led the system.** AI is great at enumerating patterns, but it will happily over-engineer or take shortcuts if you don't hold the line. I insisted on keeping the clinic open 24/7 on holidays (minimum-1-doctor advisory lock) instead of taking the easy path of closing on holidays, drew a strict boundary between Day-1 foundations (partial unique indexes, functional `lower(email)` uniqueness, capped pagination, pooled vs direct Neon URLs) and YAGNI scale features (deferring GiST exclusion constraints until variable durations are actually needed, while implementing keyset cursor pagination once I added the real full-history endpoint), required real PostgreSQL `threading.Barrier` concurrency tests instead of SQLite mocks, and kept the codebase small and readable enough that I can explain every module line-by-line.
6. **Nightly failures the pull-request pipeline missed.** After the scheduled workflow landed on `main`, Nightly failed three days running. The production rescan treated Crane's `--format=oci` output as a tar archive, but Crane writes an OCI layout directory, so `tar` died with `Cannot read: Is a directory`. Separately, Nightly Schemathesis, with a fresh seed and 300 examples, caught a trim-then-length mismatch the pull-request seed never hit: OpenAPI advertised `maxLength` on the raw string, while validators trimmed first and then accepted padded over-length input. I fixed the rescan to consume the same OCI layout the other image scripts already use, and made validation reject request strings longer than the published `maxLength` before trimming. A green scheduled Nightly run still has to be confirmed on `main`.

The full phase-by-phase engineering log is maintained in **[docs/system-design.md#6-ai-reflection--engineering-log](docs/system-design.md#6-ai-reflection--engineering-log)**.
