# clinic-booking-api

A concurrency-safe REST API for a 24/7 clinic appointment booking system built with **FastAPI**, **PostgreSQL (Neon)**, **SQLAlchemy**, and **Alembic**.

> **Project Status:** Phase 2 complete (API, Migrations, Seed Data & Tests). Docker setup, CI/CD, and Render deployment follow in Phase 3.  
> **Live API:** _Pending deployment (Phase 3)_

---

## Tech Stack

- **API & Validation:** Python, FastAPI, Pydantic
- **Database & Migrations:** PostgreSQL (Neon), SQLAlchemy, Alembic
- **Testing & Quality:** pytest (against PostgreSQL, including concurrency tests), Ruff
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

## Planned API Endpoints (Phase 2)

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

## Local Setup & CI/CD (Phase 3)

_Local Docker Compose setup, Alembic migration commands, `pytest` instructions, endpoint `curl` examples, and GitHub Actions → Render deployment notes will be added in Phase 3._

---

## AI Reflection

Detailed, phase-by-phase engineering notes (research insights, pitfalls caught during adversarial plan/code review, and pivotal design decisions) are maintained in **[docs/system-design.md#6-ai-reflection--engineering-log](docs/system-design.md#6-ai-reflection--engineering-log)**.

**Phase 1 highlights:**
- Caught a subtle `TIME '24:00:00'` Python/PostgreSQL boundary issue when designing 24/7 shifts and resolved it cleanly with local minutes-since-midnight (`0..1440`).
- Tightened concurrency safety beyond basic booking conflicts to also cover concurrent cancellations (`SELECT ... FOR UPDATE`), specific `UniqueViolation` (`23505`) constraint mapping, and an advisory-locked minimum-1-doctor coverage guard for holidays and time off.
- Aligned API and database validation rules early (1-hour notice in availability, non-whitespace cancellation reason `CHECK` via `~ '\S'`, and half-open Nairobi midnight range queries).

**Phase 2 highlights:**
- Delivered all 6 REST endpoints, zero-drift Alembic migration (`alembic check` clean), idempotent 5-doctor 24/7 + Kenyan holiday seeder, and 51 PostgreSQL-backed tests (including 5 multi-threaded concurrency tests passing 10x in a row).
- Replaced Pydantic's permissive default datetime coercion with strict ISO-8601 timezone-aware parsing (`StrictAwareDatetime`) and adopted FastAPI `Annotated` dependencies for clean Ruff compliance.
