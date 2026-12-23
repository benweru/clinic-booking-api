# clinic-booking-api
REST API for a clinic appointment booking system built with FastAPI and PostgreSQL.

> **Status:** Phase 1: System Design — application code, migrations, and CI/CD follow in Phases 2–3.

**Planned Stack:** Python · FastAPI · PostgreSQL (Neon) · SQLAlchemy · Alembic · pytest · Docker · GitHub Actions · Render

## Table of Contents

- [1. System Design](#1-system-design)
  - [1.1 Overview](#11-overview)
  - [1.2 Data Models](#12-data-models)
  - [1.3 Key Design Decisions and Trade-offs](#13-key-design-decisions-and-trade-offs)
  - [1.4 Explicit Assumptions](#14-explicit-assumptions)
  - [1.5 Growth Considerations](#15-growth-considerations)
- [AI Reflection](#ai-reflection)

---

## 1. System Design

### 1.1 Overview

`clinic-booking-api` is a backend service for scheduling outpatient clinic appointments across **5 doctors** using fixed **30-minute appointment slots** constrained to each doctor's weekday working hours in the clinic's local timezone (`Africa/Nairobi`).

#### Planned Capabilities

All endpoints below are planned for Phase 2 (no application code exists yet):

1. **Check doctor availability** — return open 30-minute slots for a given doctor and date, excluding booked slots and slots within the 1-hour minimum notice window.
2. **Book an appointment** — reserve a 30-minute slot for a patient with a doctor, enforcing working hours, slot alignment, notice period, and concurrency safety.
3. **Cancel an appointment** — soft-cancel an active booking with a required non-empty cancellation reason, immediately freeing the slot for rebooking.
4. **Reschedule an appointment** — atomically move an active booking to a new slot (and optionally a different doctor) in a single database transaction.
5. **List a patient's upcoming booked appointments** — return future `booked` appointments for a patient, sorted by `start_time` ascending.

#### Request Flow

```text
Client ──▶ FastAPI (Routing & Pydantic Validation)
              │
              ▼
       Service Layer (Domain Rules: Timezone, Alignment, Notice Window, Transactions)
              │
              ▼
        SQLAlchemy (ORM & Session Management)
              │
              ▼
      PostgreSQL / Neon (Constraints, Partial Unique Indexes, Row Locks)
```

---

### 1.2 Data Models

```mermaid
erDiagram
    DOCTOR ||..o{ WORKING_HOURS : "has schedule"
    DOCTOR ||..o{ APPOINTMENT : "conducts"
    PATIENT ||..o{ APPOINTMENT : "books"

    DOCTOR {
        uuid id PK
        text name
        text specialty
        timestamptz created_at
    }

    WORKING_HOURS {
        uuid id PK
        uuid doctor_id FK
        smallint weekday
        time start_time
        time end_time
    }

    PATIENT {
        uuid id PK
        text name
        text email UK
        text phone
        timestamptz created_at
    }

    APPOINTMENT {
        uuid id PK
        uuid doctor_id FK
        uuid patient_id FK
        timestamptz start_time
        timestamptz end_time
        text status
        text cancellation_reason
        timestamptz cancelled_at
        timestamptz created_at
        timestamptz updated_at
    }
```

#### `Doctor` (`doctors`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `name` | `TEXT` | `NOT NULL` |
| `specialty` | `TEXT` | `NOT NULL` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL`, default `now()` |

#### `WorkingHours` (`working_hours`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `doctor_id` | `UUID` | `NOT NULL`, FK → `doctors.id` |
| `weekday` | `SMALLINT` | `NOT NULL`, `CHECK (weekday BETWEEN 0 AND 6)` (`0` = Monday … `6` = Sunday) |
| `start_time` | `TIME` | `NOT NULL`, local clinic wall-clock time (`Africa/Nairobi`), aligned to `:00` or `:30` |
| `end_time` | `TIME` | `NOT NULL`, local clinic wall-clock time (`Africa/Nairobi`), aligned to `:00` or `:30` |

**Table constraints & semantics:**
- `UNIQUE (doctor_id, weekday)` — at most one continuous working block per doctor per weekday.
- `CHECK (start_time < end_time)` — blocks overnight shifts.
- `CHECK (end_time - start_time >= interval '30 minutes')` — guarantees at least one bookable slot.
- `CHECK` enforcing zero seconds and minutes in `{0, 30}` on both `start_time` and `end_time`.
- Absence of a row for `(doctor_id, weekday)` means the doctor is off that day.

#### `Patient` (`patients`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `name` | `TEXT` | `NOT NULL` |
| `email` | `TEXT` | `NOT NULL`, `UNIQUE` |
| `phone` | `TEXT` | `NOT NULL` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL`, default `now()` |

#### `Appointment` (`appointments`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `doctor_id` | `UUID` | `NOT NULL`, FK → `doctors.id` |
| `patient_id` | `UUID` | `NOT NULL`, FK → `patients.id` |
| `start_time` | `TIMESTAMPTZ` | `NOT NULL` |
| `end_time` | `TIMESTAMPTZ` | `NOT NULL` |
| `status` | `TEXT` | `NOT NULL`, `CHECK (status IN ('booked', 'cancelled'))` |
| `cancellation_reason` | `TEXT` | Nullable; required when `status = 'cancelled'` |
| `cancelled_at` | `TIMESTAMPTZ` | Nullable; required when `status = 'cancelled'` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL`, default `now()` |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL`, default `now()` |

**Table constraints & indexes:**
- `CHECK (end_time = start_time + interval '30 minutes')` — enforces fixed 30-minute duration at the database layer.
- `CHECK` status invariant:
  - When `status = 'cancelled'`: `cancelled_at IS NOT NULL AND cancellation_reason IS NOT NULL AND cancellation_reason ~ '\S'` (database defense-in-depth against empty and whitespace-only strings, backing up API-layer Python `.strip()` validation which also strips Unicode whitespace).
  - When `status = 'booked'`: `cancelled_at IS NULL AND cancellation_reason IS NULL`.
- Partial unique indexes on `(doctor_id, start_time)` and `(patient_id, start_time)` where `status = 'booked'` (detailed in Sections 1.3 and 1.4).

---

### 1.3 Key Design Decisions and Trade-offs

#### 1. Timezone Handling (`Africa/Nairobi`)

- **Decision:** Reject naive datetimes at the API boundary with `422 Unprocessable Entity`. Convert all timezone-aware input timestamps to `Africa/Nairobi` (UTC+3, no DST) to derive the local weekday and wall-clock slot against `WorkingHours` (stored as local `TIME`). Persist appointment instants as PostgreSQL `TIMESTAMPTZ` (stored in UTC internally) and serialize API responses in `Africa/Nairobi` (`+03:00`).
- **Why:** Rejecting naive datetimes eliminates silent misinterpretation between client local time and server UTC. Converting to `Africa/Nairobi` before checking `WorkingHours` prevents UTC weekday drift (for example, `01:00+03:00` on Tuesday is `22:00Z` on Monday in UTC). Storing `TIMESTAMPTZ` preserves unambiguous absolute instants in PostgreSQL while `WorkingHours` stays cleanly expressed in clinic wall-clock `TIME`.
- **Trade-off:** Clients must always send ISO-8601 timestamps with an explicit offset or `Z`, and the design assumes a single clinic timezone (`Africa/Nairobi`). Expanding to multi-timezone clinic branches later would require adding a `timezone` column per clinic/location.

#### 2. Strict 30-Minute Slot Alignment & 1-Hour Minimum Notice

- **Decision:** Every appointment `start_time` (converted to `Africa/Nairobi`) must satisfy:
  - zero seconds and microseconds,
  - `(start - work_start) % 30 minutes == 0`,
  - `start >= work_start` and `start + 30 minutes <= work_end`,
  - `start_time >= now_nairobi + 1 hour` (not in the past and respecting at least **1-hour notice**).

  For a doctor working `09:00–17:00`, `09:00` and `16:30` are valid slots; `09:10` (misaligned) and `17:00` (would end at `17:30`, past `work_end`) are rejected with `422` and are never silently rounded. The same 1-hour notice cutoff (`start_time >= now_nairobi + 1 hour`) applies consistently across booking, rescheduling, and availability responses.
- **Why:** Rejecting misaligned timestamps instead of rounding prevents accidentally booking a patient into a time they did not request. Applying the 1-hour notice window to availability responses as well as writes avoids showing "available" slots that immediately fail with `422` when booked. Strict grid alignment also makes equality-based unique indexing sound (see Decision 3).
- **Trade-off:** The API is less forgiving of sloppy client inputs and cannot support ad-hoc 15-minute or variable-length visits without revisiting both validation rules and database conflict constraints.

#### 3. Race-Condition-Safe Double-Booking Prevention

- **Decision:** Enforce single-booking-per-slot at the database layer using a PostgreSQL partial unique index:

  ```sql
  CREATE UNIQUE INDEX uq_doctor_slot_booked
    ON appointments (doctor_id, start_time)
    WHERE status = 'booked';
  ```

  Application-level validation still runs first to return clear `404`/`422` errors (missing doctor, outside working hours, misaligned slot, `< 1 hour` notice), while the partial unique indexes act as the concurrency backstop: on a PostgreSQL `UniqueViolation` (`SQLSTATE 23505`) specifically targeting `uq_doctor_slot_booked` or `uq_patient_slot_booked`, the transaction rolls back and the API returns `409 Conflict` (rather than blindly catching every `IntegrityError`, which would misclassify foreign-key or `CHECK` violations).

- **Why:** An application-level `SELECT` followed by `INSERT` is vulnerable to a classic TOCTOU (time-of-check to time-of-use) race under PostgreSQL's default `READ COMMITTED` isolation level:

  ```text
  t1  Request A: SELECT ... WHERE doctor_id = D AND start_time = T AND status = 'booked'  --> 0 rows
  t2  Request B: SELECT ... WHERE doctor_id = D AND start_time = T AND status = 'booked'  --> 0 rows
  t3  Request A: INSERT INTO appointments (doctor_id=D, start_time=T, status='booked')    --> succeeds
  t4  Request B: INSERT INTO appointments (doctor_id=D, start_time=T, status='booked')    --> succeeds (DOUBLE BOOKED!)
  ```

  With `uq_doctor_slot_booked` in place, PostgreSQL enforces uniqueness atomically at the index level without requiring application-level locks: if two transactions insert the same slot concurrently, the second waits for the first to resolve and fails with `UniqueViolation` once Request A commits, which the API translates to `409 Conflict`. Because the index is filtered with `WHERE status = 'booked'`, cancelled rows are excluded from uniqueness, so a cancelled slot immediately becomes bookable again without deleting historical records.

- **Trade-off:** Equality on `(doctor_id, start_time)` only guarantees non-overlapping appointments because all slots are fixed 30-minute intervals aligned to the same grid. If the clinic later introduces variable-length appointments (e.g., 15-, 45-, or 60-minute visits), this index must be replaced with a PostgreSQL `EXCLUDE USING gist` constraint over `tstzrange(start_time, end_time)` with `btree_gist`.

#### 4. Dynamic Availability vs Pre-Generated Slot Rows

- **Decision:** Compute open slots dynamically per request from the doctor's `WorkingHours` for the requested date's weekday, querying existing `booked` appointments over the half-open clinic-day range `[day_start_nairobi, next_day_start_nairobi)` using bound Nairobi-midnight timestamps (`start_time >= :day_start_nairobi AND start_time < :next_day_start_nairobi`), then subtracting booked slots and any slots earlier than `now_nairobi + 1 hour`.
- **Why:** With 5 doctors and 30-minute slots (~16 slots/doctor/day), dynamic computation is trivial in-memory arithmetic over a single sargable range query on `uq_doctor_slot_booked` (comparing `start_time` directly against Nairobi midnight bounds avoids UTC-day drift and preserves index usability). It avoids background cron jobs to materialize future slot rows, eliminates table bloat from millions of empty slots, and reflects `WorkingHours` updates immediately.
- **Trade-off:** Every availability read performs lightweight computation instead of a raw `SELECT` on a slots table. In addition, availability is always a point-in-time snapshot: two patients can see the same open slot concurrently, and the second booking attempt will still receive `409 Conflict` when it hits `uq_doctor_slot_booked`.

#### 5. Soft Cancellation & Atomic Single-Transaction Rescheduling

- **Decision:**
  - **Soft cancellation:** Cancelling an appointment runs inside a single transaction using `SELECT ... FOR UPDATE` on the appointment row (or an atomic `UPDATE ... WHERE id = :id AND status = 'booked'`) before updating `status = 'cancelled'`, `cancellation_reason`, and `cancelled_at = now()`. `cancellation_reason` is required and must contain non-whitespace characters after trimming (otherwise `422`). Locking or guarding the status transition ensures that two concurrent cancel requests serialize cleanly: the first commits and the second sees `status = 'cancelled'` and returns `409 Conflict` without overwriting the original reason.
  - **Atomic rescheduling:** Rescheduling runs inside a single database transaction:
    1. Acquire a row-level lock on the target appointment with `SELECT ... FOR UPDATE`.
    2. Reject missing appointments with `404` and already-cancelled appointments with `409`.
    3. Validate the target slot (target doctor exists, `WorkingHours`, 30-minute alignment, `>= 1 hour` notice).
    4. If the target `(doctor_id, start_time)` equals the appointment's current `(doctor_id, start_time)` and passes validation, treat it as a safe no-op and return `200` with the unchanged appointment.
    5. Otherwise, update `doctor_id`, `start_time`, `end_time`, and `updated_at` in place and commit.
- **Why:** Keeping cancelled rows preserves audit history and cancellation reasons while the partial unique index frees the slot immediately. Using `SELECT ... FOR UPDATE` inside one transaction for both cancel and reschedule guarantees that concurrent mutations on the same booking serialize cleanly, and that any validation failure or concurrent `UniqueViolation` on `uq_doctor_slot_booked` / `uq_patient_slot_booked` (including two reschedules racing for the same destination slot) rolls back cleanly, leaving the original booking intact instead of cancelling the old slot and losing the new one.
- **Trade-off:** In-place rescheduling overwrites `start_time` / `doctor_id` rather than preserving a linked chain of historical reschedule rows. If full reschedule audit trails are needed later, an append-only `appointment_events` table can record transitions without changing the transactional locking model.

---

### 1.4 Explicit Assumptions

| Topic | v1 Assumption / Policy | Rationale & Future Path |
| --- | --- | --- |
| **Authentication & authorization** | None in v1. Callers supply an existing `patient_id` when booking, and any caller can cancel or reschedule an appointment by ID. | Keeps v1 focused on scheduling correctness and concurrency. Production use with real PHI requires authentication (e.g., JWT/OAuth2) and resource ownership checks. |
| **Switching doctors on reschedule** | Allowed. Target `doctor_id` is optional on reschedule; if omitted, the current doctor is kept. If changed, the new slot is validated against the new doctor's `WorkingHours` and conflicts. | Supports practical clinic workflows (e.g., moving a patient to an available colleague) at minimal extra complexity. |
| **Patient overlapping two doctors** | Disallowed. Enforced by a second partial unique index: `CREATE UNIQUE INDEX uq_patient_slot_booked ON appointments (patient_id, start_time) WHERE status = 'booked';` | A patient cannot physically attend two appointments at the same time; enforcing this in PostgreSQL gives the same race-condition safety as doctor double-booking prevention. |
| **Holidays, ad-hoc days off, and breaks** | Out of scope for v1. Each doctor has at most one continuous working block per weekday. | Keeps the schedule model simple for v1. Future support can add a `DoctorTimeOff` or split-shift table whose intervals are subtracted during dynamic availability calculation. |
| **Working-hour changes & past bookings** | Updating a doctor's `WorkingHours` applies only to future availability and new/rescheduled bookings; existing appointments are not retroactively cancelled. | Prevents silent disruption to already-confirmed patients; clinic staff can explicitly reschedule or cancel affected bookings. |

---

### 1.5 Growth Considerations

- **Indexing strategy:**
  - `uq_doctor_slot_booked` on `(doctor_id, start_time) WHERE status = 'booked'` doubles as the primary lookup index for doctor availability queries over a date range.
  - `uq_patient_slot_booked` on `(patient_id, start_time) WHERE status = 'booked'` directly serves the v1 "upcoming booked appointments for a patient, ordered by `start_time`" query without adding a redundant index (since `start_time` is unique per patient among `booked` rows, ordering by `start_time` is already deterministic).
  - If a future endpoint exposes full patient history (including `cancelled` rows), add a dedicated composite index on `(patient_id, start_time, id)` to cover unfiltered history queries and deterministic tie-breaking.
- **Pagination:**
  - Start with capped `limit`/`offset` pagination ordered by `ORDER BY start_time ASC` for v1 upcoming booked appointments (deterministic because `uq_patient_slot_booked` guarantees unique `start_time` per patient among active bookings).
  - Evolve to keyset/cursor pagination on `(start_time, id)` when adding unfiltered full-history endpoints (where cancelled rows can share a `start_time`) to keep ordering deterministic and avoid `OFFSET` scan degradation.
- **Adding doctors:**
  - Doctors and schedules are purely data-driven rows in `doctors` and `working_hours` — there is no hard-coded limit of 5 doctors and no schema migration required to onboard more clinicians.
- **Database scaling (Neon):**
  - Use Neon's **pooled** connection string (PgBouncer) for FastAPI application workers to handle concurrent requests efficiently without exhausting Postgres connections.
  - Use Neon's **direct** (unpooled) connection string for Alembic schema migrations, which require session-level features and transactional DDL.

---

## AI Reflection

This section is a living engineering log updated at the end of each phase to capture research findings, early mistakes caught before writing code, and pivotal design decisions for end-of-project reflection.

### Phase 1: System Design

#### Research and Insights
- **PostgreSQL partial unique indexes (`WHERE status = 'booked'`):** Provide index-backed uniqueness scoped strictly to active bookings with no application-level locking required, while allowing unlimited historical `cancelled` rows for the same `(doctor_id, start_time)` or `(patient_id, start_time)`.
- **`TIMESTAMPTZ` vs local `TIME` in `Africa/Nairobi`:** PostgreSQL stores `TIMESTAMPTZ` as UTC instants internally; business rules tied to clinic operating hours (`WorkingHours`) must convert instants into `Africa/Nairobi` (UTC+3) before extracting weekday or wall-clock time, and availability queries must filter `start_time` using half-open Nairobi midnight bounds `[day_start_nairobi, next_day_start_nairobi)` so late-night/early-morning slots never drift across UTC midnight.
- **TOCTOU races under `READ COMMITTED`:** Application-level `SELECT` checks before `INSERT` cannot prevent double-booking under concurrent traffic because two transactions can observe zero rows simultaneously before either commits.

#### Mistakes and Pitfalls Caught Early
- **Missing 1-hour notice rule in availability calculation:** An initial draft applied the 1-hour minimum notice window only to booking/rescheduling writes, which would have caused the availability endpoint to advertise slots that immediately fail with `422`. Adversarial plan review caught this so availability and write validation share the exact same `now_nairobi + 1 hour` cutoff.
- **Full unique index vs partial unique index:** Using a plain `UNIQUE (doctor_id, start_time)` would have permanently blocked rebooking a slot after a soft cancellation. Switching to a partial unique index with `WHERE status = 'booked'` solves both concurrency and rebooking cleanly.
- **Concurrent cancellations & blanket `IntegrityError` handling:** Code review caught two subtle failure modes: (1) cancelling without `SELECT ... FOR UPDATE` (or a `WHERE status = 'booked'` guard) lets two simultaneous cancel requests both succeed and overwrite the first reason instead of returning `409`, and (2) catching every `IntegrityError` as `409` would misclassify foreign-key or `CHECK` violations — only `UniqueViolation` (`23505`) on `uq_doctor_slot_booked` or `uq_patient_slot_booked` should map to `409`.
- **PostgreSQL `btrim()` whitespace edge case:** Default `btrim(text)` only strips ASCII spaces, so tab- or newline-only cancellation reasons would pass the DB `CHECK` constraint while failing Python `.strip()`. Switching the DB check to `cancellation_reason ~ '\S'` provides a stronger database backstop alongside API-layer `.strip()` validation (which handles all Unicode whitespace).
- **UTC weekday drift & equality-based index limits:** Checking `WorkingHours.weekday` on UTC instead of `Africa/Nairobi` would misclassify early-morning East Africa Time slots into the previous day, and `(doctor_id, start_time)` uniqueness is only sound because slots are strictly 30-minute aligned (`EXCLUDE USING gist` on `tstzrange` is the upgrade path for variable durations).

#### Pivotal Decisions and Why
- **Database-enforced concurrency safety over app-only checks:** Relying on PostgreSQL partial unique indexes (`uq_doctor_slot_booked` and `uq_patient_slot_booked`) guarantees correctness across multiple FastAPI workers without distributed locks.
- **Dynamic availability over pre-generated slot rows:** Eliminates background slot-generation jobs, avoids table bloat, and keeps `WorkingHours` changes immediately consistent while remaining fast for clinic-scale schedules.
- **In-place transactional rescheduling with `SELECT ... FOR UPDATE`:** Serializes concurrent edits to the same booking and ensures any validation error or destination-slot conflict rolls back atomically without losing the original appointment.
- **Disallowing patient double-booking via a second partial unique index:** Prevents a patient from holding two simultaneous bookings with different doctors using the same database-level guarantee as doctor conflict prevention.

<!-- Phases 2 and 3 will append matching subsections here -->
