# clinic-booking-api

A concurrency-safe REST API for a 24/7 clinic appointment booking system built with **FastAPI**, **PostgreSQL (Neon)**, **SQLAlchemy**, and **Alembic**.

> **Project Status:** Phase 6 complete (API, Migrations, Seed Data, Production Hardening, Observability, Keyset History Pagination, Audit Hardening, Tests, Docker, CI/CD & Live Deployment).  
> **Live API:** [https://clinic-booking-api-pau2.onrender.com](https://clinic-booking-api-pau2.onrender.com) ([OpenAPI Docs](https://clinic-booking-api-pau2.onrender.com/docs) · [Health](https://clinic-booking-api-pau2.onrender.com/health) · [Readiness](https://clinic-booking-api-pau2.onrender.com/health/ready))  
> Hosted on Render Free: the service sleeps after 15 minutes of inactivity, and the first request can take about 25–30 seconds to wake up.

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
- **Testing & Quality:** pytest (245 PostgreSQL-backed tests, including multi-threaded concurrency, idempotency, and `EXPLAIN` index tests), branch coverage, strict mypy, Ruff, Squawk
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

# 3. Install locked dependencies with uv (same installer CI uses)
uv sync --locked --extra dev

# 4. Run migrations and seed the database
uv run alembic upgrade head
uv run python -m app.db.seed

# 5. Start the API locally with auto-reload
uv run uvicorn app.main:app --reload

# 6. Run tests and linter
uv run pytest -q
uv run ruff check .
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

## CI/CD

The live API is [https://clinic-booking-api-pau2.onrender.com](https://clinic-booking-api-pau2.onrender.com). Only `main` deploys, and only after `ci-ok` passes.

On every pull request, GitHub Actions runs lint, migrations, types, tests, workflow lint, and a build of the runtime image. That image is started against PostgreSQL, raced, fuzzed, and scanned before merge. On `main`, the same digest is published, attested, deployed to Render, and smoke-tested. A scheduled Nightly workflow then repeats the race tests, runs a longer Schemathesis pass, and rescans the production image.

Pipeline details, local gate commands, and Render + Neon setup: [docs/ci-cd.md](docs/ci-cd.md).

---

## AI Reflection

I used a four-stage multi-agent workflow — Planner, Adversarial Plan Reviewer, Builder, and Code Reviewer — and I still owned the booking rules, the holiday coverage decision, and what actually shipped.

1. **What did you use AI for across the four sections?**  
   For system design, AI drafted the schema, timezone rules, and concurrency trade-offs, then an adversarial review pass challenged the first plan. For the API and tests, AI implemented FastAPI routes, Alembic migrations, seed data, and the PostgreSQL suite, including the concurrency cases. For Docker and CI/CD, AI wrote the image, Compose setup, GitHub Actions gates, and later the digest deploy path. For this reflection, AI helped organize the engineering log; the judgments below are mine.

2. **One example where an AI suggestion improved the work, and what you prompted it with.**  
   The original brief asked for: *"Race-condition-safe double-booking prevention using a PostgreSQL partial unique index on `(doctor_id, start_time) WHERE status = 'booked'` (explain why an app-level check alone is not enough, and how this lets cancelled slots become bookable again)."*  
   The design pass turned that into the actual invariant: a `SELECT` before `INSERT` cannot close the race under `READ COMMITTED`, so the database index has to reject the second booking, and cancelled rows must drop out of the index so the slot can be booked again. That became `uq_doctor_slot_booked`, later matched by `uq_patient_slot_booked`, and the concurrency tests that prove one `201` and the rest `409`.

3. **One example where AI output was wrong or incomplete, and how you caught it.**  
   After another agent expanded the pipeline, Nightly failed three days running. The production rescan treated Crane's `--format=oci` output as a tar archive, but Crane writes an OCI layout directory, so `tar` died with `Cannot read: Is a directory`. Separately, Nightly Schemathesis, with a fresh seed and 300 examples, found that validators trimmed first and then accepted padded input longer than the published `maxLength`. The pull-request seed never hit either miss. I caught them from the failed scheduled runs, not from the green PR checks. The rescan now consumes the OCI layout, and request text longer than `maxLength` is rejected before trimming. The fix landed on `main` at `3dfa01d`. On 2026-12-28, the first scheduled [Nightly run](https://github.com/benweru/clinic-booking-api/actions/runs/52269981352) after that fix passed all three jobs: the repeated concurrency tests, the longer container checks, and the production image rescan.

4. **Two decisions you made without AI, and why you trusted your own judgment.**  
   I kept the clinic open 24/7 on Kenyan public holidays, with at least one doctor on every 30-minute slot. Closing on holidays would have been the easier generated default, and it would have broken the coverage rule I actually wanted. I also kept B-tree partial unique indexes instead of `EXCLUDE USING gist` over `tstzrange`. For fixed 30-minute slots aligned to `:00`/`:30`, equality on `(doctor_id, start_time)` already prevents overlaps, and GiST would add extension and write cost without buying correctness. I trusted those calls because they follow from the clinic rules and the slot model, not from whichever pattern an AI draft preferred.

The full phase-by-phase engineering log is maintained in **[docs/system-design.md#6-ai-reflection--engineering-log](docs/system-design.md#6-ai-reflection--engineering-log)**.
