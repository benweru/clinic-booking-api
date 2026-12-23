# clinic-booking-api

A concurrency-safe REST API for a 24/7 clinic appointment booking system built with **FastAPI**, **PostgreSQL (Neon)**, **SQLAlchemy**, and **Alembic**.

> **Project Status:** Phase 3 complete (API, Migrations, Seed Data, Tests, Docker, CI/CD & Live Deployment).  
> **Live API:** [https://clinic-booking-api-pau2.onrender.com](https://clinic-booking-api-pau2.onrender.com) ([OpenAPI Docs](https://clinic-booking-api-pau2.onrender.com/docs) · [Health](https://clinic-booking-api-pau2.onrender.com/health))

---

## Tech Stack

- **API & Validation:** Python 3.12, FastAPI, Pydantic
- **Database & Migrations:** PostgreSQL 16 (Neon in production), SQLAlchemy, Alembic
- **Testing & Quality:** pytest (53 tests against PostgreSQL, including concurrency tests), Ruff
- **Infrastructure & CI/CD:** Docker, Docker Compose, GitHub Actions, Render

---

## System Design Summary

The full architectural specification — including ERD, table constraints, SQL indexes, trade-off analyses, and engineering logs — lives in **[docs/system-design.md](docs/system-design.md)**.

### Core Architecture Highlights

- **Data Models:** `Doctor`, `WorkingHours` (local clinic minutes `0..1440` to represent 24/7 shifts cleanly including `23:30–24:00`), `ClinicHoliday`, `ScheduleOverride`, `DoctorTimeOff`, `Patient`, and `Appointment` (`booked` / `cancelled`, soft cancellation with reason & timestamp).
- **Timezone & Slot Discipline (`Africa/Nairobi`):** Rejects naive datetimes (`422`), stores UTC instants in PostgreSQL `TIMESTAMPTZ`, enforces strict 30-minute grid alignment (rejecting misaligned times like `09:10`), and enforces a **1-hour minimum notice** window consistently across availability, booking, and rescheduling.
- **Race-Condition-Safe Booking:** Uses PostgreSQL partial unique indexes on `(doctor_id, start_time) WHERE status = 'booked'` (`uq_doctor_slot_booked`) and `(patient_id, start_time) WHERE status = 'booked'` (`uq_patient_slot_booked`). Concurrent inserts serialize cleanly at the database index layer (`UniqueViolation` → `409 Conflict`), while cancelled rows drop out of the index so slots immediately become bookable again without deleting history.
- **24/7 Minimum-1-Doctor Coverage:** Supports all public holidays (`ClinicHoliday`), date overrides (`ScheduleOverride`), and doctor leave (`DoctorTimeOff`), while enforcing that **at least one doctor is always on shift** for every 30-minute slot of every day (serialized via a transaction-scoped advisory lock on schedule reductions).
- **Dynamic Availability & Atomic Mutations:** Availability is computed dynamically per request over half-open Nairobi midnight bounds `[day_start, next_day_start)` rather than pre-generating slot tables. Cancellations and reschedules lock the target row with `SELECT ... FOR UPDATE` inside a single transaction so failures leave the original booking untouched.
- **Day-1 Scalability Foundations:** Index reuse for availability and upcoming patient bookings, capped `limit`/`offset` pagination, data-driven doctor onboarding (no hard-coded doctor limit), and separate Neon pooled (`DATABASE_URL`) and direct (`DIRECT_DATABASE_URL`) connection support.

---

## API Endpoints

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Service health check |
| `GET` | `/docs` | Interactive OpenAPI / Swagger documentation |
| `GET` | `/doctors/{id}/availability?date=YYYY-MM-DD` | Available 30-minute slots for a doctor on a given date |
| `POST` | `/appointments` | Book a 30-minute appointment slot |
| `PATCH` | `/appointments/{id}/cancel` | Soft-cancel a booking with a required reason |
| `PATCH` | `/appointments/{id}/reschedule` | Atomically move an active booking to a new slot/doctor |
| `GET` | `/patients/{id}/appointments` | Paginated upcoming booked appointments sorted by `start_time` |

---

## Local Setup & Running

### Option A: Docker Compose (Recommended)

Starts PostgreSQL 16 (with both `clinic` and `clinic_test` databases initialized automatically) and the FastAPI server (running `alembic upgrade head` on startup):

```bash
# Build and start PostgreSQL + API and wait for healthchecks
docker compose up -d --build --wait

# Seed the 5 doctors (24/7 roster), sample patients, and Kenyan public holidays (idempotent)
docker compose exec api python -m app.db.seed

# Run the full 53-test pytest suite inside Docker against clinic_test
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

# 1. Health check
curl -s http://127.0.0.1:8000/health

# 2. Check Dr. Brian's available 30-minute slots on that Monday
curl -s "http://127.0.0.1:8000/doctors/${DOCTOR_ID}/availability?date=${DATE}"

# 3. Book a 10:00 EAT (+03:00) slot and capture the appointment ID
APPT_ID=$(curl -s -X POST http://127.0.0.1:8000/appointments \
  -H "Content-Type: application/json" \
  -d "{\"doctor_id\":\"${DOCTOR_ID}\",\"patient_id\":\"${PATIENT_ID}\",\"start_time\":\"${DATE}T10:00:00+03:00\"}" \
  | python3 -c "import sys, json; print(json.load(sys.stdin)['id'])")
echo "Booked appointment: ${APPT_ID}"

# 4. List Grace's upcoming booked appointments
curl -s "http://127.0.0.1:8000/patients/${PATIENT_ID}/appointments"

# 5. Reschedule the booking to 10:30 EAT (+03:00)
curl -s -X PATCH "http://127.0.0.1:8000/appointments/${APPT_ID}/reschedule" \
  -H "Content-Type: application/json" \
  -d "{\"start_time\":\"${DATE}T10:30:00+03:00\"}"

# 6. Soft-cancel the appointment with a reason
curl -s -X PATCH "http://127.0.0.1:8000/appointments/${APPT_ID}/cancel" \
  -H "Content-Type: application/json" \
  -d '{"reason":"Schedule conflict"}'
```

---

## CI/CD & Render + Neon Deployment

### GitHub Actions Pipeline (`.github/workflows/ci-cd.yml`)

- **On every Pull Request to `main`:** Spins up a PostgreSQL 16 service container, creates `clinic_test`, runs `ruff check .` and `ruff format --check .`, applies `alembic upgrade head` + `alembic check`, runs `python -m app.db.seed`, and executes the full 53-test `pytest` suite.
- **On push to `main`:** Runs the full `test` job first; only after `test` passes does the `deploy` job trigger the Render Deploy Hook (`RENDER_DEPLOY_HOOK_URL` with `&ref=${GITHUB_SHA}`) using a non-cancelling concurrency group (`render-deploy-main`).

### Render + Neon Production Setup

1. **Create a Neon PostgreSQL project** and copy both connection strings (using the `postgresql+psycopg://` driver prefix):
   - `DATABASE_URL` — Neon **pooled** connection string (used by FastAPI workers).
   - `DIRECT_DATABASE_URL` — Neon **direct (unpooled)** connection string (used by Alembic migrations).
2. **Create a Render Web Service** connected to this repository:
   - **Runtime:** Docker (Render builds the final `runtime` stage of `Dockerfile`, which runs as non-root `appuser` and binds uvicorn to `0.0.0.0:$PORT`).
   - **Health Check Path:** `/health`
   - **Auto-Deploy:** **Turn OFF** in Render settings so untested commits are never deployed directly; GitHub Actions triggers deploys only after CI passes.
   - **Environment Variables:** Set `DATABASE_URL`, `DIRECT_DATABASE_URL`, and `CLINIC_TIMEZONE=Africa/Nairobi`.
   - **Migrations:**
     - On **Render Free tier** (no Pre-Deploy Command): set **Docker Command** to `sh scripts/start.sh` so migrations run before uvicorn starts.
     - On **paid Render tiers**: leave the default Dockerfile `CMD` and set **Pre-Deploy Command** to `alembic upgrade head`.
3. **Wire the GitHub Actions Deploy Hook:** Copy the Render service's **Deploy Hook URL** and save it as the `RENDER_DEPLOY_HOOK_URL` repository secret in GitHub.
4. **Seed Neon once:** After the first deploy finishes running migrations, seed Neon from your local machine (Render Free tier has no SSH or dashboard shell):
   ```bash
   DATABASE_URL="<neon-pooled-url>" DIRECT_DATABASE_URL="<neon-direct-url>" python -m app.db.seed
   ```
   (Safe to re-run — seeding is idempotent and preserves any customized doctor working hours.)

---

## AI Reflection

Detailed, phase-by-phase engineering notes (research insights, pitfalls caught during adversarial plan/code review, and pivotal design decisions) are maintained in **[docs/system-design.md#6-ai-reflection--engineering-log](docs/system-design.md#6-ai-reflection--engineering-log)**.

**Phase 1 highlights:**
- Caught a subtle `TIME '24:00:00'` Python/PostgreSQL boundary issue when designing 24/7 shifts and resolved it cleanly with local minutes-since-midnight (`0..1440`).
- Tightened concurrency safety beyond basic booking conflicts to also cover concurrent cancellations (`SELECT ... FOR UPDATE`), specific `UniqueViolation` (`23505`) constraint mapping, and an advisory-locked minimum-1-doctor coverage guard for holidays and time off.
- Aligned API and database validation rules early (1-hour notice in availability, non-whitespace cancellation reason `CHECK` via `~ '\S'`, and half-open Nairobi midnight range queries).

**Phase 2 highlights:**
- Delivered all 6 REST endpoints, zero-drift Alembic migration (`alembic check` clean), idempotent 5-doctor 24/7 + Kenyan holiday seeder, and 53 PostgreSQL-backed tests (including 5 multi-threaded concurrency tests passing 10x in a row).
- Replaced Pydantic's permissive default datetime coercion with strict ISO-8601 timezone-aware parsing (`StrictAwareDatetime`) and adopted FastAPI `Annotated` dependencies for clean Ruff compliance.

**Phase 3 highlights:**
- Built a multi-stage, non-root `Dockerfile` (`base` → `dev` → `runtime` as final stage for Render), Docker Compose stack with host port `55432` and a dedicated `test` profile running all 53 tests against `clinic_test`, and a gated GitHub Actions CI/CD workflow (`test` → `deploy` via Render deploy hook).
- Avoided subtle container and CI pitfalls: keeping `README.md` in Docker build context for `pyproject.toml`, disabling pytest cache writes (`-p no:cacheprovider`) for non-root `appuser`, creating `clinic_test` via Python `psycopg` without extra apt installs in CI, and separating default runtime `CMD` from `scripts/start.sh` for Render Free vs paid Pre-Deploy workflows.
