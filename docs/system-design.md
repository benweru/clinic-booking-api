# System Design & Engineering Notes — `clinic-booking-api`

> **Status:** Phase 6 complete (API, Migrations, Seed Data, Production Hardening, Observability, Keyset History Pagination, Audit Hardening, Tests, Docker, CI/CD & Live Deployment).  
> **Project overview:** See [README.md](../README.md).

## Table of Contents

- [1. Overview](#1-overview)
  - [1.1 Implemented Capabilities](#11-implemented-capabilities)
  - [1.2 Request Flow](#12-request-flow)
- [2. Data Models](#2-data-models)
- [3. Key Design Decisions and Trade-offs](#3-key-design-decisions-and-trade-offs)
  - [3.1 Timezone Handling (`Africa/Nairobi`)](#31-timezone-handling-africanairobi)
  - [3.2 Strict 30-Minute Slot Alignment & 1-Hour Minimum Notice](#32-strict-30-minute-slot-alignment--1-hour-minimum-notice)
  - [3.3 Race-Condition-Safe Double-Booking Prevention](#33-race-condition-safe-double-booking-prevention)
  - [3.4 Dynamic Availability vs Pre-Generated Slot Rows](#34-dynamic-availability-vs-pre-generated-slot-rows)
  - [3.5 Soft Cancellation & Atomic Single-Transaction Rescheduling](#35-soft-cancellation--atomic-single-transaction-rescheduling)
  - [3.6 24/7 Minimum-1-Doctor Coverage, Holidays & Time Off](#36-247-minimum-1-doctor-coverage-holidays--time-off)
- [4. Explicit Assumptions & Production Auth Roadmap](#4-explicit-assumptions--production-auth-roadmap)
- [5. Growth Considerations (Day-1 vs Future Scale)](#5-growth-considerations-day-1-vs-future-scale)
- [6. AI Reflection & Engineering Log](#6-ai-reflection--engineering-log)

---

## 1. Overview

`clinic-booking-api` is a backend service for scheduling clinic appointments across **5 doctors** (extensible to any number) using fixed **30-minute appointment slots** in `Africa/Nairobi` (UTC+3). The clinic operates **24/7, including all public holidays**, with an invariant that **at least one doctor is always on shift** for every 30-minute slot of every day.

### 1.1 Implemented Capabilities

The API implements the following core capabilities:

1. **Check doctor availability** — return open 30-minute slots for a given doctor and date, subtracting booked appointments, doctor time off, and slots within the 1-hour minimum notice window.
2. **Book an appointment** — reserve a 30-minute slot for a patient with a doctor, enforcing working hours/overrides, slot alignment, notice period, and concurrency safety.
3. **Cancel an appointment** — soft-cancel an active booking with a required non-empty cancellation reason, immediately freeing the slot for rebooking.
4. **Reschedule an appointment** — atomically move an active booking to a new slot (and optionally a different doctor) in a single database transaction.
5. **List a patient's upcoming booked appointments** — return future `booked` appointments for a patient, sorted by `start_time` ascending with capped `limit`/`offset` pagination.
6. **Browse a patient's full appointment history** — return past, upcoming, `booked`, and `cancelled` appointments for a patient (with optional `?status=` filtering) in descending `(start_time, id)` order using strict opaque keyset cursor pagination backed by a composite B-tree index.

### 1.2 Request Flow

```text
Client ──▶ FastAPI (Routing & Pydantic Validation)
              │
              ▼
       Service Layer (Domain Rules: Timezone, Alignment, Notice Window, Coverage Checks, Transactions)
              │
              ▼
        SQLAlchemy (ORM & Session Management)
              │
              ▼
      PostgreSQL / Neon (Constraints, Partial Unique Indexes, Row & Advisory Locks)
```

---

## 2. Data Models

```mermaid
erDiagram
    DOCTOR ||..o{ WORKING_HOURS : "has base shifts"
    DOCTOR ||..o{ DOCTOR_TIME_OFF : "takes time off"
    DOCTOR ||..o{ SCHEDULE_OVERRIDE : "has date override"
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
        smallint start_minute
        smallint end_minute
    }

    CLINIC_HOLIDAY {
        uuid id PK
        date holiday_date UK
        text name
    }

    SCHEDULE_OVERRIDE {
        uuid id PK
        uuid doctor_id FK
        date override_date
        smallint start_minute
        smallint end_minute
    }

    DOCTOR_TIME_OFF {
        uuid id PK
        uuid doctor_id FK
        timestamptz start_time
        timestamptz end_time
        text reason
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

    IDEMPOTENCY_KEY {
        text key PK
        text request_hash
        smallint status_code
        jsonb response_body
        timestamptz created_at
    }
```

### `Doctor` (`doctors`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `name` | `TEXT` | `NOT NULL` |
| `specialty` | `TEXT` | `NOT NULL` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL`, default `now()` |

### `WorkingHours` (`working_hours`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `doctor_id` | `UUID` | `NOT NULL`, FK → `doctors.id` |
| `weekday` | `SMALLINT` | `NOT NULL`, `CHECK (weekday BETWEEN 0 AND 6)` (`0` = Monday … `6` = Sunday) |
| `start_minute` | `SMALLINT` | `NOT NULL`, minutes since Nairobi midnight (`0..1410`), multiple of `30` |
| `end_minute` | `SMALLINT` | `NOT NULL`, minutes since Nairobi midnight (`30..1440`), multiple of `30` |

**Why `start_minute` / `end_minute` (`0..1440`) instead of `TIME`:**  
For 24/7 coverage, an evening shift ending at midnight must cover `23:30–24:00`. PostgreSQL `TIME '24:00:00'` cannot be deserialized into Python's `datetime.time` (which caps at `23:59:59.999999`). Storing local clinic minutes since midnight (`0..1440`, e.g., `960..1440` for `16:00–24:00`) avoids midnight boundary bugs completely and makes 30-minute grid math exact.

**Table constraints & semantics:**
- `CHECK (start_minute >= 0 AND end_minute <= 1440 AND start_minute < end_minute)` — blocks invalid/overnight ranges within a single row (overnight coverage is represented as `16:00–24:00` on day D and `00:00–08:00` on day D+1).
- `CHECK (start_minute % 30 = 0 AND end_minute % 30 = 0)` — guarantees alignment to 30-minute slots and a minimum 30-minute window.
- Multiple non-overlapping blocks per `(doctor_id, weekday)` are permitted (supports lunch breaks / split shifts); absence of a row for `(doctor_id, weekday)` means the doctor is off that weekday unless covered by a `ScheduleOverride`.

### `ClinicHoliday` (`clinic_holidays`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `holiday_date` | `DATE` | `NOT NULL`, `UNIQUE` (local clinic date in `Africa/Nairobi`) |
| `name` | `TEXT` | `NOT NULL` (e.g., `Madaraka Day`, `Jamhuri Day`) |

Populated with Kenyan public holidays (and extensible via admin entries). Holidays do **not** close the clinic; see [Section 3.6](#36-247-minimum-1-doctor-coverage-holidays--time-off).

### `ScheduleOverride` (`schedule_overrides`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `doctor_id` | `UUID` | `NOT NULL`, FK → `doctors.id` |
| `override_date` | `DATE` | `NOT NULL` (local clinic date in `Africa/Nairobi`) |
| `start_minute` | `SMALLINT` | Nullable (`0..1410`, multiple of `30`); `NULL` means off all day |
| `end_minute` | `SMALLINT` | Nullable (`30..1440`, multiple of `30`); must be `NULL` iff `start_minute IS NULL` |

If rows exist for `(doctor_id, override_date)`, they replace that doctor's recurring `WorkingHours` for that date (enabling holiday duty rosters or custom hours).

### `DoctorTimeOff` (`doctor_time_off`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `doctor_id` | `UUID` | `NOT NULL`, FK → `doctors.id` |
| `start_time` | `TIMESTAMPTZ` | `NOT NULL` |
| `end_time` | `TIMESTAMPTZ` | `NOT NULL`, `CHECK (start_time < end_time)` |
| `reason` | `TEXT` | `NOT NULL` |

Captures ad-hoc sick leave, vacation, or emergency blocks. Subtracted from availability after resolving `WorkingHours` / `ScheduleOverride`.

### `Patient` (`patients`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `UUID` | Primary key |
| `name` | `TEXT` | `NOT NULL` |
| `email` | `TEXT` | `NOT NULL`, case-insensitively unique via functional index `uq_patients_email_lower` on `lower(email)` (redundant case-sensitive `uq_patients_email` dropped in `0004_drop_patient_email_unique`) |
| `phone` | `TEXT` | `NOT NULL` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL`, default `now()` |

### `Appointment` (`appointments`)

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
- Partial unique indexes on `(doctor_id, start_time)` and `(patient_id, start_time)` where `status = 'booked'` (detailed in Sections 3.3 and 4).
- Composite B-tree index `ix_appointments_patient_start_id` on `(patient_id, start_time DESC, id DESC)` backing keyset-paginated full appointment history reads (`GET /patients/{id}/appointments/history`).

### `IdempotencyKey` (`idempotency_keys`)

| Field | Type | Constraints / Notes |
| --- | --- | --- |
| `key` | `TEXT` | Primary key (`pk_idempotency_keys`), trimmed caller-supplied `Idempotency-Key` (`1..255` chars) |
| `request_hash` | `TEXT` | `NOT NULL`, SHA-256 of canonical `[doctor_id, patient_id, start_time_utc_iso]` |
| `status_code` | `SMALLINT` | `NOT NULL`, stored HTTP status code (`201`) |
| `response_body` | `JSONB` | `NOT NULL`, serialized `AppointmentResponse` JSON payload |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL`, default `now()` |

**Idempotency & Concurrency Semantics:**
- Checked *before* slot validation so legitimate retries replay cleanly even after the 1-hour notice window passes or after a booking is later cancelled.
- Inserted in the same database transaction as the `Appointment` row; failed `404`/`422`/`409` attempts never persist a key.
- Under concurrent retries, a losing request can hit `uq_doctor_slot_booked` or `uq_patient_slot_booked` *before* touching `idempotency_keys`. On `SQLSTATE 23505` for any of those three constraints, the service rolls back first (opening a fresh `READ COMMITTED` snapshot), re-queries `idempotency_keys` by `key`, replays `201` with `Idempotency-Replayed: true` if `request_hash` matches, returns `409` on payload mismatch, or maps to the underlying booking conflict if no key exists.

---

## 3. Key Design Decisions and Trade-offs

### 3.1 Timezone Handling (`Africa/Nairobi`)

- **Decision:** Fix the clinic timezone to `Africa/Nairobi` (`CLINIC_TIMEZONE_NAME = "Africa/Nairobi"`, UTC+3, no DST) rather than exposing a runtime timezone override env var. Reject naive datetimes at the API boundary with `422 Unprocessable Entity`. Convert all timezone-aware input timestamps to `Africa/Nairobi` to derive the local weekday and minute-of-day against `WorkingHours` / `ScheduleOverride`. Persist appointment instants as PostgreSQL `TIMESTAMPTZ` (stored in UTC internally) and serialize API responses in `Africa/Nairobi` (`+03:00`).
- **Why:** Rejecting naive datetimes eliminates silent misinterpretation between client local time and server UTC. Converting to `Africa/Nairobi` before checking weekday schedules prevents UTC weekday drift (e.g., `01:00+03:00` on Tuesday is `22:00Z` on Monday in UTC). Fixing the timezone to `Africa/Nairobi` (a non-DST zone) guarantees every local day has exactly 1,440 minutes (48 × 30-minute slots); allowing arbitrary DST-observing zones via an env var would introduce 23-hour spring-forward and 25-hour fall-back days that break fixed 30-minute wall-clock duration invariants and `start_minute`/`end_minute` (`0..1440`) arithmetic. Storing `TIMESTAMPTZ` preserves unambiguous absolute instants in PostgreSQL.
- **Trade-off:** Clients must always send ISO-8601 timestamps with an explicit offset or `Z`, and the design assumes a single clinic timezone (`Africa/Nairobi`). Expanding to multi-timezone or DST-observing clinic branches later would require adding a `timezone` column per clinic/location and revisiting day-length/DST transition rules.

### 3.2 Strict 30-Minute Slot Alignment & 1-Hour Minimum Notice

- **Decision:** Every appointment `start_time` (converted to `Africa/Nairobi`) must satisfy:
  - zero seconds and microseconds,
  - `(slot_minute - shift.start_minute) % 30 == 0`,
  - `slot_minute >= shift.start_minute` and `slot_minute + 30 <= shift.end_minute` for an effective shift on that date (not overlapping any `DoctorTimeOff`),
  - `start_time >= now_nairobi + 1 hour` (not in the past and respecting at least **1-hour notice**).

  For a doctor working `09:00–17:00`, `09:00` and `16:30` are valid slots; `09:10` (misaligned) and `17:00` (would end at `17:30`, past `end_minute`) are rejected with `422` and are never silently rounded. The same 1-hour notice cutoff (`start_time >= now_nairobi + 1 hour`) applies consistently across booking, rescheduling, and availability responses.
- **Why:** Rejecting misaligned timestamps instead of rounding prevents accidentally booking a patient into a time they did not request. Applying the 1-hour notice window to availability responses as well as writes avoids showing "available" slots that immediately fail with `422` when booked. Strict grid alignment also makes equality-based unique indexing sound.
- **Trade-off:** The API is less forgiving of sloppy client inputs and cannot support ad-hoc 15-minute or variable-length visits without revisiting both validation rules and database conflict constraints.

### 3.3 Race-Condition-Safe Double-Booking Prevention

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

### 3.4 Dynamic Availability vs Pre-Generated Slot Rows

- **Decision:** Compute open slots dynamically per request from the doctor's effective shifts for the requested date (`ScheduleOverride` if present, otherwise `WorkingHours` for that weekday), querying existing `booked` appointments over the half-open clinic-day range `[day_start_nairobi, next_day_start_nairobi)` using bound Nairobi-midnight timestamps (`start_time >= :day_start_nairobi AND start_time < :next_day_start_nairobi`), then subtracting booked slots, overlapping `DoctorTimeOff` intervals, and any slots earlier than `now_nairobi + 1 hour`.
- **Why:** With 5 doctors and 30-minute slots (up to 48 slots/day), dynamic computation is trivial in-memory arithmetic over a single sargable range query on `uq_doctor_slot_booked` (comparing `start_time` directly against Nairobi midnight bounds avoids UTC-day drift and preserves index usability). It avoids background cron jobs to materialize future slot rows, eliminates table bloat, and reflects schedule/holiday/time-off changes immediately.
- **Trade-off:** Every availability read performs lightweight computation instead of a raw `SELECT` on a slots table. In addition, availability is always a point-in-time snapshot: two patients can see the same open slot concurrently, and the second booking attempt will still receive `409 Conflict` when it hits `uq_doctor_slot_booked`.

### 3.5 Soft Cancellation & Atomic Single-Transaction Rescheduling

- **Decision:**
  - **Soft cancellation:** Cancelling an appointment runs inside a single transaction using `SELECT ... FOR UPDATE` on the appointment row (or an atomic `UPDATE ... WHERE id = :id AND status = 'booked'`) before updating `status = 'cancelled'`, `cancellation_reason`, and `cancelled_at = now()`. `cancellation_reason` is required and must contain non-whitespace characters after trimming (otherwise `422`). Locking or guarding the status transition ensures that two concurrent cancel requests serialize cleanly: the first commits and the second sees `status = 'cancelled'` and returns `409 Conflict` without overwriting the original reason.
  - **Atomic rescheduling:** Rescheduling runs inside a single database transaction:
    1. Acquire a row-level lock on the target appointment with `SELECT ... FOR UPDATE`.
    2. Reject missing appointments with `404` and already-cancelled appointments with `409`.
    3. Validate the target slot (target doctor exists, effective shift, 30-minute alignment, no `DoctorTimeOff` overlap, `>= 1 hour` notice).
    4. If the target `(doctor_id, start_time)` equals the appointment's current `(doctor_id, start_time)` and passes validation, treat it as a safe no-op and return `200` with the unchanged appointment.
    5. Otherwise, update `doctor_id`, `start_time`, `end_time`, and `updated_at` in place and commit.
- **Why:** Keeping cancelled rows preserves audit history and cancellation reasons while the partial unique index frees the slot immediately. Using `SELECT ... FOR UPDATE` inside one transaction for both cancel and reschedule guarantees that concurrent mutations on the same booking serialize cleanly, and that any validation failure or concurrent `UniqueViolation` on `uq_doctor_slot_booked` / `uq_patient_slot_booked` (including two reschedules racing for the same destination slot) rolls back cleanly, leaving the original booking intact.
- **Trade-off:** In-place rescheduling overwrites `start_time` / `doctor_id` rather than preserving a linked chain of historical reschedule rows. If full reschedule audit trails are needed later, an append-only `appointment_events` table can record transitions without changing the transactional locking model.

### 3.6 24/7 Minimum-1-Doctor Coverage, Holidays & Time Off

- **Decision:**
  - The clinic stays open **24/7, including all public holidays** (`ClinicHoliday` tracks Kenyan public holidays for visibility and holiday-duty scheduling, but holidays never reduce clinic coverage to zero).
  - **Coverage invariant:** Every 30-minute slot of every day (`00:00–24:00` in `Africa/Nairobi`, across all 7 weekdays and all holidays) must have **at least 1 doctor on shift** after combining `WorkingHours`, `ScheduleOverride`, and `DoctorTimeOff`.
  - **Seed schedule (5 doctors):** The 5 seeded doctors cover 24/7 via overlapping rotating 8-hour shifts (`00:00–08:00`, `08:00–16:00`, `16:00–24:00`) across all 7 days of the week so every single hour of the day has at least 1–2 doctors on shift, including weekends and holidays.
  - **Mutation guard:** Any schedule-reduction operation (adding `DoctorTimeOff`, reducing/deleting `WorkingHours`, or adding a day-off `ScheduleOverride`) acquires a clinic-wide transaction-scoped PostgreSQL advisory lock (`pg_advisory_xact_lock`) and verifies that every affected 30-minute slot still has `>= 1` on-shift doctor. If any slot would drop to `0` doctors, the transaction rolls back and returns `409 Conflict`.
- **Why:** A clinic that promises continuous 24/7 care cannot allow concurrent leave requests (e.g., the last two doctors on a holiday night shift requesting time off simultaneously) to leave the clinic unstaffed. Serializing schedule-reduction checks with a transaction-scoped advisory lock prevents a TOCTOU race between two doctors' time-off requests.
- **Trade-off:** Serializing schedule mutations with a clinic-level advisory lock slightly reduces write concurrency on schedule-admin endpoints, which is negligible because schedule edits are rare compared to appointment reads/bookings.

---

## 4. Explicit Assumptions & Production Auth Roadmap

| Topic | v1 Assumption / Policy | Production Path & Rationale |
| --- | --- | --- |
| **Authentication & authorization** | None in v1. Callers supply an existing `patient_id` when booking, and any caller can cancel or reschedule an appointment by ID. | Keeps v1 focused on scheduling correctness and concurrency. In production: (1) **Patients** browse availability publicly and verify via SMS/email OTP + a signed manage token/magic link (low-friction UX, scoped to their own booking); (2) **Doctors** authenticate via JWT/OAuth2 scoped to `doctor_id == current_user.doctor_id`; (3) **Clinic staff/admins** use RBAC (`staff`/`admin`) with audit logs for PII/PHI compliance. |
| **Switching doctors on reschedule** | Allowed. Target `doctor_id` is optional on reschedule; if omitted, the current doctor is kept. If changed, the new slot is validated against the new doctor's effective shift and conflicts. | Supports practical clinic workflows (e.g., moving a patient to an available colleague on shift) at minimal extra complexity. |
| **Patient overlapping two doctors** | Disallowed. Enforced by a second partial unique index: `CREATE UNIQUE INDEX uq_patient_slot_booked ON appointments (patient_id, start_time) WHERE status = 'booked';` | A patient cannot physically attend two appointments at the same time; enforcing this in PostgreSQL gives the same race-condition safety as doctor double-booking prevention. |
| **Holidays & days off** | All public holidays are supported via `ClinicHoliday`, with `ScheduleOverride` and `DoctorTimeOff` subject to the **minimum-1-doctor 24/7 coverage invariant**. | Ensures the clinic is never left with 0 doctors on shift at any hour or on any holiday. |
| **Working-hour changes & existing bookings** | Updating a doctor's `WorkingHours` applies only to future availability and new/rescheduled bookings; existing appointments are not retroactively cancelled. | Prevents silent disruption to already-confirmed patients; clinic staff can explicitly reschedule or cancel affected bookings. |
| **Past-appointment mutations (`409`)** | Cancelling or rescheduling an appointment whose `start_time <= now` returns `409 Conflict` (checked after `SELECT ... FOR UPDATE` and the already-cancelled check, and before target slot validation on reschedule). | Preserves historical attendance records once a visit has started or passed; staff record no-shows/outcomes separately rather than rewriting past bookings. |
| **Doctor time-off guards (`422` / `409`)** | `POST /doctors/{id}/time-off` rejects wholly-past leave (`end_time <= now`) with `422` (allowing ongoing leave where `start_time < now < end_time`), and rejects windows overlapping any active future `booked` appointment (`end_time > now`) with `409 Conflict` (reporting count and earliest Nairobi start time, with zero patient PII) under the exclusive advisory lock. | Prevents silently stranding confirmed patients when a doctor requests leave; staff cancel or reschedule conflicting appointments before approving the leave block. |
| **`422` error response shape** | OpenAPI documents `422` using `UnprocessableResponse` (`detail: str \| list[ValidationErrorItem]`): domain rule violations (`RuleViolationError`) return `{"detail": "..."}` (`str`), while FastAPI/Pydantic schema validation errors return `{"detail": [{loc, msg, type}, ...]}` (`list`). | Keeps FastAPI's native field-level validation diagnostics intact while returning concise plain-text messages for scheduling/domain rule rejections. |

---

## 5. Growth Considerations (Day-1 vs Future Scale)

### Implemented from Day 1 (Phase 2)
- **Partial unique indexes that double as query indexes:**
  - `uq_doctor_slot_booked` on `(doctor_id, start_time) WHERE status = 'booked'` enforces doctor conflict safety and serves availability range queries.
  - `uq_patient_slot_booked` on `(patient_id, start_time) WHERE status = 'booked'` enforces patient non-overlap and directly serves `GET /patients/{id}/appointments` ordered by `ORDER BY start_time ASC` without a redundant index.
- **Data-driven doctor onboarding:** Doctors and shifts are purely rows in `doctors` and `working_hours` — no hard-coded limit of 5 and no schema migration required to add clinicians.
- **Capped `limit`/`offset` pagination:** Built into `GET /patients/{id}/appointments` from day 1 (`limit` default `20`, max `100`; `offset` default `0`) to prevent unbounded responses.
- **Neon pooled vs direct connection URLs:** `DATABASE_URL` (pooled via PgBouncer) for FastAPI workers and `DIRECT_DATABASE_URL` (unpooled) for Alembic migrations.

### Implemented in Phase 5
- **Keyset/cursor pagination & composite history index:** Added `ix_appointments_patient_start_id` on `(patient_id, start_time DESC, id DESC)` (`0003_patient_history_index`) and `GET /patients/{id}/appointments/history` using strict opaque base64url `(start_time, id)` keyset cursors with `limit + 1` lookahead (`has_more`, `next_cursor`) so historical reads (including multiple cancelled rows sharing a `start_time`) paginate via index seek (`O(log N + limit)`) without scanning skipped pages and without duplicate or skipped rows for unchanged sort keys.

### Deliberately Deferred Until Variable Durations Are Needed
- **Variable-length appointments (`EXCLUDE USING gist` / `tstzrange`):** With the service layer enforcing `:00`/`:30` grid alignment and `ck_appointments_duration_30m` enforcing the fixed 30-minute duration at the database layer, B-tree partial unique indexes (`uq_doctor_slot_booked`, `uq_patient_slot_booked`) are mathematically sufficient without `btree_gist` extension setup or GiST index write/maintenance overhead. If the clinic later introduces variable-length visits (e.g., 15-, 45-, or 60-minute consultations), relax `ck_appointments_duration_30m`, replace the equality partial unique indexes with `EXCLUDE USING gist (doctor_id WITH =, tstzrange(start_time, end_time, '[)') WITH &&) WHERE (status = 'booked')` (and matching patient constraint), and map PostgreSQL `SQLSTATE 23P01` (`exclusion_violation`) to `409 Conflict`.

### Operational Trade-offs & Future Production Hardening
- **Idempotency key retention & principal scoping:** In v1, `idempotency_keys` stores keys globally without TTL expiration. At production volume, ship three pieces together: (1) a 24-hour TTL policy, (2) a scheduled prune job (`DELETE FROM idempotency_keys WHERE created_at < now() - interval '24 hours'`), and (3) a B-tree index on `idempotency_keys (created_at)` so pruning stays fast. Once authentication is introduced, scope keys by `(principal_id, key)` instead of a global `key` primary key so tenants cannot probe or collide with each other's keys. Note the post-prune retry trade-off: retrying an expired key after 24 hours will no longer replay the cached `201` — it will execute as a fresh booking (typically returning `409 Conflict` if the slot is still booked or `422` if the 1-hour notice window has passed).
- **CI deploy verification trade-off:** The GitHub Actions `deploy` job currently triggers Render's Deploy Hook (`POST ${RENDER_DEPLOY_HOOK_URL}&ref=${GITHUB_SHA}`) fire-and-forget after all tests pass. For stricter post-deploy verification, expose `RENDER_GIT_COMMIT` on `/health/ready` (or a dedicated `/health/version` endpoint) and have CI poll `/health/ready` until the live service reports `commit == GITHUB_SHA` and `status == "ready"`, turning failed image builds or migration errors on Render into red CI builds.

---

## 6. AI Reflection & Engineering Log

This section is a living engineering log updated at the end of each phase to capture research findings, early mistakes caught before writing code, and pivotal design decisions for end-of-project reflection.

### Phase 1: System Design

#### Research and Insights
- **PostgreSQL partial unique indexes (`WHERE status = 'booked'`):** Provide index-backed uniqueness scoped strictly to active bookings with no application-level locking required, while allowing unlimited historical `cancelled` rows for the same `(doctor_id, start_time)` or `(patient_id, start_time)`.
- **`TIMESTAMPTZ` vs local clinic minutes (`0..1440`) in `Africa/Nairobi`:** PostgreSQL stores `TIMESTAMPTZ` as UTC instants internally; converting to `Africa/Nairobi` (UTC+3) before deriving weekday/minute-of-day and querying availability with half-open Nairobi midnight bounds `[day_start_nairobi, next_day_start_nairobi)` prevents UTC midnight drift. Storing shift bounds as minutes since midnight (`0..1440`) avoids Python's `datetime.time` inability to represent `24:00:00` for 24/7 shifts.
- **TOCTOU races under `READ COMMITTED`:** Application-level `SELECT` checks before `INSERT` cannot prevent double-booking under concurrent traffic; similarly, concurrent doctor time-off requests require a transaction-scoped advisory lock (`pg_advisory_xact_lock`) to protect the clinic-wide minimum-1-doctor coverage invariant.

#### Mistakes and Pitfalls Caught Early
- **Missing 1-hour notice rule in availability calculation:** An initial draft applied the 1-hour minimum notice window only to booking/rescheduling writes, which would have caused the availability endpoint to advertise slots that immediately fail with `422`. Adversarial plan review caught this so availability and write validation share the exact same `now_nairobi + 1 hour` cutoff.
- **Python `datetime.time` `24:00` midnight boundary:** When extending the design to 24/7 minimum-1-doctor coverage, we caught that `TIME '24:00:00'` in PostgreSQL cannot deserialize to Python `datetime.time` (`23:59:59.999999` max), which would either break deserialization or drop the `23:30–00:00` slot. Switching `WorkingHours` and `ScheduleOverride` to `start_minute`/`end_minute` (`0..1440`) solves this cleanly.
- **Full unique index vs partial unique index:** Using a plain `UNIQUE (doctor_id, start_time)` would have permanently blocked rebooking a slot after a soft cancellation. Switching to a partial unique index with `WHERE status = 'booked'` solves both concurrency and rebooking cleanly.
- **Concurrent cancellations & blanket `IntegrityError` handling:** Code review caught two subtle failure modes: (1) cancelling without `SELECT ... FOR UPDATE` (or a `WHERE status = 'booked'` guard) lets two simultaneous cancel requests both succeed and overwrite the first reason instead of returning `409`, and (2) catching every `IntegrityError` as `409` would misclassify foreign-key or `CHECK` violations — only `UniqueViolation` (`23505`) on `uq_doctor_slot_booked` or `uq_patient_slot_booked` should map to `409`.
- **PostgreSQL `btrim()` whitespace edge case:** Default `btrim(text)` only strips ASCII spaces, so tab- or newline-only cancellation reasons would pass the DB `CHECK` constraint while failing Python `.strip()`. Switching the DB check to `cancellation_reason ~ '\S'` provides a stronger database backstop alongside API-layer `.strip()` validation.

#### Pivotal Decisions and Why
- **Database-enforced concurrency safety over app-only checks:** Relying on PostgreSQL partial unique indexes (`uq_doctor_slot_booked` and `uq_patient_slot_booked`) guarantees correctness across multiple FastAPI workers without distributed locks.
- **24/7 minimum-1-doctor coverage invariant across holidays and shifts:** Modeled with `ClinicHoliday`, `ScheduleOverride`, and `DoctorTimeOff`, guarded by a transaction-scoped advisory lock so no schedule edit can leave the clinic unstaffed.
- **Dynamic availability over pre-generated slot rows:** Eliminates background slot-generation jobs, avoids table bloat, and keeps `WorkingHours`, holiday, and time-off changes immediately consistent.
- **In-place transactional rescheduling with `SELECT ... FOR UPDATE`:** Serializes concurrent edits to the same booking and ensures any validation error or destination-slot conflict rolls back atomically without losing the original appointment.
- **Day-1 vs YAGNI growth split:** Building zero-cost high-leverage foundations in Phase 2 (partial unique indexes, capped pagination, data-driven doctors, Neon pooled/direct URLs) while deferring premature complexity (keyset cursors, GiST exclusion constraints) until scale or requirements demand it.

### Phase 2: API, Migrations, Seed Data & Tests

#### Implementation Highlights
- **Zero-drift schema & migration:** Explicitly named every foreign key, unique constraint, check constraint, and index in both SQLAlchemy 2.x ORM models (`app/models/`) and `alembic/versions/0001_initial.py`, verified with `alembic upgrade head`, `alembic downgrade base`, `alembic upgrade head`, and `alembic check` (`No new upgrade operations detected.`).
- **Strict timezone & boundary validation:** Implemented `StrictAwareDatetime` (rejecting naive datetimes, numeric Unix timestamps, and overflow dates/datetimes with `422`), `SafeClinicDate` (guarding `date.max` overflow), and `NairobiDatetime` (serializing all response timestamps in `+03:00`).
- **Database-enforced concurrency & 24/7 coverage guard:** Implemented `book_appointment` without pre-check `SELECT`s so PostgreSQL partial unique indexes (`uq_doctor_slot_booked`, `uq_patient_slot_booked`) resolve races atomically, `cancel_appointment` and `reschedule_appointment` with `SELECT ... FOR UPDATE` and targeted `SQLSTATE 23505` / `40P01` conflict mapping, and advisory-locked (`pg_advisory_xact_lock`) schedule mutation guards (`add_time_off`, `set_schedule_override`, `replace_working_hours`).
- **Idempotent 24/7 seed & PostgreSQL test suite:** Built deterministic UUID seeding (`python -m app.db.seed`) covering all 336 weekly 30-minute slots across 5 doctors plus Kenyan public holidays (`holidays.KE`), alongside 53 tests including 5 multi-threaded concurrency tests executed 10x back-to-back against real PostgreSQL.

#### Pitfalls Caught & Resolved During Build
- **FastAPI `Depends`/`Query` linting (`B008`):** Ruff flagged `Depends(...)` and `Query(...)` in function parameter defaults; switching route signatures to modern `Annotated[..., Depends(...)]` / `Annotated[..., Query(...)]` resolved all warnings cleanly without suppressing lint rules.
- **Pydantic numeric timestamp coercion:** Pydantic v2's default `datetime` parser accepts integers/floats and numeric strings as Unix timestamps; adding a strict `BeforeValidator` using `datetime.fromisoformat()` guarantees only ISO-8601 strings with explicit timezone offsets are accepted.
- **PgBouncer / Neon & Alembic URL safety:** Passing `connect_args={"prepare_threshold": None}` in SQLAlchemy/psycopg3 and supplying the migration URL directly to `create_engine()` in `alembic/env.py` avoids prepared-statement issues behind PgBouncer and `%`-interpolation bugs with special characters in database passwords.
- **Pytest test-package imports:** Adding `pythonpath = ["."]` to `[tool.pytest.ini_options]` kept `tests/conftest.py` helper imports clean without polluting `tests/` with `__init__.py`.
- **Stage 4 Code Review catches:**
  - **Live DB name verification in test harness:** Added `SELECT current_database()` checks before Alembic upgrades and `TRUNCATE` in `tests/conftest.py` so URL-path spoofing or connection-pooler remapping can never wipe a non-`_test` database.
  - **Non-destructive reseeding:** Updated `app/db/seed.py` to preserve existing `WorkingHours` for already-seeded doctors so rerunning the seeder on a live DB with custom shifts or approved leave cannot violate the 24/7 coverage invariant.
  - **In-transaction `db.flush()` + `db.refresh()` & full rollback guards:** Moved `db.refresh()` before `db.commit()` across all write services (leveraging `expire_on_commit=False`) so concurrent post-commit mutations cannot leak into responses, wrapped every write service in rollback guards, broadened `reschedule_appointment` deadlock (`40P01`) mapping across the entire transaction, and guarded `_dates_in_range` against `date.max` overflow (`422`).
  - **Sub-microsecond ISO-8601 truncation:** Rejected timestamps with `> 6` fractional second digits (`r"[.,]\d{7,}"`) before `datetime.fromisoformat()` so values like `10:00:00.0000001+03:00` return `422` instead of silently truncating to `.000000`.
  - **True HTTP & post-lock concurrency tests:** Upgraded `test_simultaneous_booking_one_201_one_409` to run concurrent HTTP `POST /appointments` requests synchronized in `before_flush`, and synchronized `test_reschedule_swap_never_500` after `SELECT ... FOR UPDATE` row locks so PostgreSQL's lock/deadlock path is deterministically exercised.

### Phase 3: Docker, CI/CD & Deployment Prep

#### Research and Insights
- **Render Docker stage selection & `$PORT` binding:** Render builds the final stage of a multi-stage `Dockerfile` and injects `$PORT` at runtime, requiring `uvicorn` to bind `0.0.0.0:${PORT:-8000}` via a shell-expanded `CMD` so environment interpolation works while still using `exec` to keep `uvicorn` as PID 1 for graceful `SIGTERM` handling.
- **Neon pooled vs direct migrations in container startup:** Separating `DATABASE_URL` (pooled) and `DIRECT_DATABASE_URL` (unpooled) lets `scripts/start.sh` run `alembic upgrade head` safely before starting `uvicorn` on Render Free tier, while paid tiers can keep the default runtime `CMD` and move `alembic upgrade head` to Render's Pre-Deploy Command.
- **Zero-dependency test DB provisioning in GitHub Actions:** Because `psycopg` is already installed with the project's dependencies, creating `clinic_test` in CI via `psycopg.connect(..., autocommit=True)` avoids installing `postgresql-client` via `apt-get` and works deterministically on every `ubuntu-latest` runner.

#### Mistakes and Pitfalls Caught Early
- **`.dockerignore` excluding `README.md`:** `pyproject.toml` declares `readme = "README.md"`, so excluding `README.md` in `.dockerignore` would have broken `pip install .` during `docker build`. Keeping `README.md` in the build context while excluding `docs/` avoids build failures without bloating the image.
- **Non-root `appuser` and pytest cache writes:** Running the `dev` stage as non-root `appuser` over a root-owned `/app` working directory causes pytest's cacheprovider to warn or fail when creating `.pytest_cache`. Setting `CMD ["pytest", "-q", "-p", "no:cacheprovider"]` eliminates filesystem writes in the test container.
- **Host PostgreSQL port collision (`5432`):** Binding Compose's `db` service to host port `5432` conflicts with other local PostgreSQL containers. Defaulting to `${POSTGRES_PORT:-55432}:5432` (matching `.env.example`) prevents accidental port collisions while still allowing overrides.
- **Render Auto-Deploy bypassing CI:** Leaving Render Auto-Deploy enabled would deploy pushes to `main` even if GitHub Actions fails. Disabling Auto-Deploy and triggering `RENDER_DEPLOY_HOOK_URL` (with `&ref=${GITHUB_SHA}`) only in a `deploy` job with `needs: test` and `concurrency: { group: render-deploy-main, cancel-in-progress: false }` guarantees only tested commits deploy.

#### Pivotal Decisions and Why
- **Multi-stage `Dockerfile` (`base` → `dev` → `runtime` last):** Keeps production images free of dev dependencies (`pytest`, `httpx`, `ruff`) and `tests/` while letting Render build the final `runtime` stage directly without requiring custom target configuration.
- **Dedicated `test` profile in `docker-compose.yml` + `initdb` SQL script:** Initializing `clinic_test` via `docker/initdb/01-create-test-db.sql` and running tests via `docker compose --profile test run --rm test` keeps normal `docker compose up` lean while giving contributors one-command containerized test execution against an isolated `_test` database.
- **Migration-free default `CMD` + explicit `scripts/start.sh`:** Avoids running migrations inside every scaled replica automatically on multi-instance paid deployments, while still giving local Docker Compose and Render Free tier a single reliable `sh scripts/start.sh` entrypoint.

### Phase 4: Production Hardening, Discoverability & Observability

#### Research and Insights
- **Concurrent idempotency retries collide on the booking index first:** When two identical `POST /appointments` requests arrive simultaneously with the same `Idempotency-Key`, both miss the pre-insert key lookup and race on `uq_doctor_slot_booked` (or `uq_patient_slot_booked`) inside PostgreSQL before the loser ever inserts into `idempotency_keys`. Rolling back first so the follow-up lookup executes in a fresh `READ COMMITTED` transaction allows the loser to see the winner's committed `IdempotencyKey` row and return a `201` replay instead of a spurious `409 Conflict`.
- **Canonical UTC hashing for idempotency payloads:** Hashing `[doctor_id, patient_id, start_time.astimezone(UTC).isoformat()]` ensures that equivalent timestamps expressed with different offsets (e.g., `10:00:00+03:00` vs `07:00:00Z`) are treated as identical retries rather than payload mismatches.
- **Pure ASGI middleware vs `BaseHTTPMiddleware`:** Implementing `RequestContextMiddleware` directly over ASGI avoids `BaseHTTPMiddleware` body-streaming overhead and guarantees `X-Request-ID` injection and single-line JSON request logging on every response path, including unhandled `500` errors.

#### Mistakes and Pitfalls Caught Early
- **Alembic `fileConfig` disabling application loggers:** `alembic/env.py` called `fileConfig(config.config_file_name)` with the default `disable_existing_loggers=True`, which would silently mute `"app.request"` whenever migrations run in-process (e.g., during pytest). Passing `disable_existing_loggers=False` preserves request logging cleanly.
- **Duplicate log handlers across `create_app()` calls:** Guarding handler attachment on `"app.request"` prevents tests that instantiate multiple FastAPI apps from emitting duplicated JSON log lines.
- **Safe structured error logging (no traceback/PII leakage):** Instead of logging raw exception tracebacks or `str(exc)` (which can contain SQL bind parameters such as patient emails/phones or idempotency keys), `RequestContextMiddleware` records only `error_type = type(exc).__name__` on the single JSON `"app.request"` log line and returns `500 {"detail": "Internal server error"}` with `X-Request-ID`.
- **Shared vs exclusive advisory locking for booking vs schedule mutations:** `_insert_booking` and `reschedule_appointment` acquire `pg_advisory_xact_lock_shared` before `validate_slot` using the same lock key as `pg_advisory_xact_lock` on `add_time_off`/`set_schedule_override`/`replace_working_hours`, keeping concurrent bookings 100% parallel while preventing TOCTOU races with concurrent time-off additions.
- **Database-level case-insensitive patient email uniqueness:** Added functional unique index `uq_patients_email_lower` on `patients (lower(email))` in `0002_idempotency_keys` so even legacy mixed-case rows cannot collide with lowercased `POST /patients` inserts.

#### Pivotal Decisions and Why
- **Discoverable directory & live coverage endpoints (`GET /doctors`, `POST /patients`, `GET /clinic/holidays`, `POST /doctors/{id}/time-off`):** Lets evaluators and clients exercise the full 24/7 booking and minimum-1-doctor coverage system end-to-end without memorizing seeded UUIDs, while keeping `GET /doctors` to two queries (no N+1) and formatting `1440` cleanly as `"24:00"`.
- **Separate `/health` (liveness) and `/health/ready` (DB readiness) + `connect_timeout=10`:** Keeps Render's liveness probe fast and resilient while providing an explicit PostgreSQL readiness check (`SELECT 1` → `200`/`503`) for operational monitoring.
- **Zero-dependency stdlib concurrency demo (`scripts/demo_concurrency.py`):** Enables anyone with Python 3 to prove `1x 201 / (N-1)x 409`, `Idempotency-Replayed: true`, and clean cancellation against either localhost or the live Render deployment with a single command.

### Phase 5: Patient History & Keyset Cursor Pagination

#### Implementation Highlights
- **Composite history index (`0003_patient_history_index`):** Added `ix_appointments_patient_start_id` on `(patient_id, start_time DESC, id DESC)` in both `Appointment.__table_args__` and Alembic migration `0003_patient_history_index`, verified with `alembic check` and PostgreSQL `EXPLAIN (FORMAT JSON)` on both page 1 and seek pages.
- **Strict canonical opaque cursor codec (`app/core/pagination.py`):** Encodes `(start_time_utc_iso, appointment_id)` as compact JSON in unpadded URL-safe base64. `decode_cursor` enforces length (`<= 256`), strict ASCII URL-safe alphabet, canonical UTC ISO-8601 formatting (rejecting naive timestamps, `Z` suffixes, and >6-digit fractional truncation), exact round-trip re-encoding equality, and uniform `422 RuleViolationError("Invalid cursor.")` responses without ever echoing caller input.
- **Shared query builder & non-breaking route (`GET /patients/{id}/appointments/history`):** Extracted `_patient_history_stmt` so production queries and `EXPLAIN` tests verify the exact same SQLAlchemy statement (`tuple_(Appointment.start_time, Appointment.id) < (cursor_start_time, cursor_id)` with `limit + 1` lookahead), while keeping `GET /patients/{id}/appointments` 100% unchanged. Patient existence (`404`) is checked before cursor validation (`422`).

#### Trade-Offs & Deliberate Decisions
- **Reschedule crossing a cursor boundary:** If an appointment's `start_time` is rescheduled while a client is mid-walk through history pages, that row can move ahead of or behind the client's current `(start_time, id)` cursor (standard keyset pagination snapshot trade-off vs holding long-lived server-side cursors).
- **Residual `status` filter on index scan:** Optional `?status=booked|cancelled` filters rows after scanning `ix_appointments_patient_start_id` rather than adding a separate `(patient_id, status, start_time DESC, id DESC)` index, keeping write amplification low for single-patient history sizes.
- **Extra B-tree index write cost:** Adding `ix_appointments_patient_start_id` adds one B-tree index update on `appointments` inserts and `start_time` reschedules, which is modest and directly buys index-seek pagination (`O(log N + limit)`) without scanning skipped pages and index-ordered scans for full patient history.
- **Why GiST (`EXCLUDE USING gist` / `tstzrange`) remains deferred:** Because the service layer enforces `:00`/`:30` grid alignment and `ck_appointments_duration_30m` enforces the fixed 30-minute duration at the database layer, B-tree partial unique indexes already guarantee zero overlaps without `btree_gist` setup or GiST index write/maintenance overhead. `EXCLUDE USING gist` on `tstzrange(start_time, end_time, '[)')` + `SQLSTATE 23P01` mapping remains the documented upgrade path if variable-duration visits are ever added.

### Phase 6: Audit Hardening & Modularization

#### Hardening & Refactoring Highlights
- **Clean service boundary (`app/services/schedule.py`):** Extracted schedule coverage, override, working-hours, and time-off logic out of `app/services/booking.py` into `app/services/schedule.py` with a strict one-way dependency (`booking.py` → `schedule.py`, zero circular imports).
- **Tighter domain invariants & read API:** Added `409 Conflict` guards preventing cancellation or rescheduling of started/past appointments (`start_time <= now`), capped `CancelAppointmentRequest.reason` at 500 characters as sent (`422`), guarded `add_time_off` against wholly-past windows (`422`) and active future booked appointments (`409` with count and earliest Nairobi start time, no patient PII) under the exclusive advisory lock, and added `GET /appointments/{id}` alongside accurate per-route OpenAPI `responses=` metadata (`ErrorResponse` / `UnprocessableResponse`).
- **Schema & config hygiene:** Removed the dead `CLINIC_TIMEZONE` setting (centralizing `CLINIC_TIMEZONE_NAME = "Africa/Nairobi"` in `app/core/time.py` while keeping `extra="ignore"` for backward compatibility), dropped the redundant case-sensitive `uq_patients_email` constraint via `0004_drop_patient_email_unique` (keeping `uq_patients_email_lower`), and strengthened `test_repeat_cancel_returns_409_and_keeps_first_reason` to re-query PostgreSQL directly and verify via the history endpoint.
- **Alembic `VARCHAR(32)` revision ID catch:** Running `alembic upgrade head` immediately caught that `alembic_version.version_num` defaults to `VARCHAR(32)`; shortening the revision ID to `0004_drop_patient_email_unique` (30 chars) kept migration `0004` clean and reversible without altering Alembic's metadata table.

### Scheduled pipeline: Nightly failures after merge

Nightly (`nightly.yml`) runs only from `main`. Once it was on the default branch it failed on 2026-12-25, 2026-12-26, and 2026-12-27. Repeat concurrency tests stayed green. The two real failures were:

- **Production rescan treated an OCI layout as a tar archive.** `ci/rescan-production.sh` resolved `ghcr.io/benweru/clinic-booking-api:production` to digest `sha256:71a882df72f98a24f8c8f3f758d4f1a641f68c382557f75576aeda59926bcb52`, then ran `crane pull --format=oci ... /out/image.tar` and `tar -xf`. Crane's OCI format writes a layout directory (`index.json`, `oci-layout`, `blobs/`), which is what `ci/build-image.sh`, `ci/image-digest.sh`, and `ci/scan-image.sh` already consume. `tar` failed with `Cannot read: Is a directory`. The fix pulls that layout and copies it into the scan directory instead of extracting a tarball.
- **OpenAPI `maxLength` did not match trim-then-length validation.** Pull-request Schemathesis uses seed `20261223` and 100 examples. Nightly uses a fresh seed and 300 examples. On 2026-12-26, seed `2106713067` sent `PATCH /appointments/{appointment_id}/cancel` with a `reason` that violated `maxLength` 500; the API trimmed leading whitespace/`U+001D` and accepted the shorter stored value (`ST201`). On 2026-12-27, seed `1903495507` did the same for `POST /patients` `name` (`maxLength` 200) and returned `201` with the leading space stripped. Validators had been checking length after `.strip()`, while `documented_text()` published `maxLength` on the raw request string. JSON Schema cannot express "trim, then enforce length", so the honest contract is the published schema: reject over-length input as sent, then trim. The same raw-length check now applies to patient name/email/phone, cancel reason, time-off reason, and `Idempotency-Key`. Padded values that still fit `maxLength` continue to be trimmed. Schemathesis checks were not disabled.

The fix landed on `main` at `3dfa01d`. On 2026-12-28, the [first scheduled Nightly run after the fix](https://github.com/benweru/clinic-booking-api/actions/runs/52269981352) passed all three jobs on `dbf5173`, with Schemathesis seed `592817215`.

The first weekly [mutation run](https://github.com/benweru/clinic-booking-api/actions/runs/52293939118) also finished on 2026-12-28 and reported 100% (1,002 of 1,002 mutants killed). I do not trust that score. Parallel mutmut workers shared one test database, and PostgreSQL logged 440 deadlocks involving the `TRUNCATE` that resets the tables between tests. Those collisions can fail tests and make a mutant look killed. See [docs/ci-cd.md#known-limits](ci-cd.md#known-limits).
