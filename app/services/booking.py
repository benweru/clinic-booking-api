import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import Select, delete, func, select, text, tuple_
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, NotFoundError, RuleViolationError
from app.core.pagination import decode_cursor, encode_cursor
from app.core.time import (
    MIN_NOTICE,
    MINUTES_PER_DAY,
    SLOT_DURATION,
    SLOT_DURATION_MINUTES,
    clinic_day_bounds,
    minute_of_day,
    to_nairobi,
)
from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.models.schedule import DoctorTimeOff, ScheduleOverride
from app.models.working_hours import WorkingHours

ShiftBlock = tuple[int, int]
SCHEDULE_COVERAGE_LOCK_KEY = 42_000_001


def get_effective_shifts(
    db: Session,
    doctor_id: uuid.UUID,
    clinic_date: date,
) -> list[ShiftBlock]:
    """Return effective (start_minute, end_minute) shifts for a doctor on clinic_date."""
    overrides = (
        db.execute(
            select(ScheduleOverride)
            .where(
                ScheduleOverride.doctor_id == doctor_id,
                ScheduleOverride.override_date == clinic_date,
            )
            .order_by(ScheduleOverride.start_minute.asc())
        )
        .scalars()
        .all()
    )
    if overrides:
        return [
            (row.start_minute, row.end_minute)
            for row in overrides
            if row.start_minute is not None and row.end_minute is not None
        ]

    weekly = (
        db.execute(
            select(WorkingHours)
            .where(
                WorkingHours.doctor_id == doctor_id,
                WorkingHours.weekday == clinic_date.weekday(),
            )
            .order_by(WorkingHours.start_minute.asc())
        )
        .scalars()
        .all()
    )
    return [(row.start_minute, row.end_minute) for row in weekly]


def validate_slot(
    db: Session,
    doctor_id: uuid.UUID,
    start_time: datetime,
    now: datetime,
) -> tuple[datetime, datetime]:
    """Validate slot alignment, notice window, effective shift, and time-off overlap."""
    try:
        start_nairobi = to_nairobi(start_time)
        now_nairobi = to_nairobi(now)
        end_nairobi = start_nairobi + SLOT_DURATION
        clinic_day_bounds(start_nairobi.date())
    except (ValueError, OverflowError) as exc:
        raise RuleViolationError(str(exc)) from exc

    if start_nairobi.second != 0 or start_nairobi.microsecond != 0:
        raise RuleViolationError("Appointment start_time must have zero seconds and microseconds")

    slot_min = minute_of_day(start_nairobi)
    if slot_min % SLOT_DURATION_MINUTES != 0:
        raise RuleViolationError("Appointment start_time must be aligned to 30-minute boundaries")

    if start_nairobi < now_nairobi + MIN_NOTICE:
        raise RuleViolationError("Appointments require at least 1 hour notice")

    clinic_date = start_nairobi.date()
    shifts = get_effective_shifts(db, doctor_id, clinic_date)
    in_shift = any(
        s_start <= slot_min
        and slot_min + SLOT_DURATION_MINUTES <= s_end
        and (slot_min - s_start) % SLOT_DURATION_MINUTES == 0
        for s_start, s_end in shifts
    )
    if not in_shift:
        raise RuleViolationError("Requested slot is outside the doctor's working hours")

    overlapping_time_off = db.execute(
        select(DoctorTimeOff.id)
        .where(
            DoctorTimeOff.doctor_id == doctor_id,
            DoctorTimeOff.start_time < end_nairobi,
            DoctorTimeOff.end_time > start_nairobi,
        )
        .limit(1)
    ).scalar_one_or_none()
    if overlapping_time_off is not None:
        raise RuleViolationError("Doctor is on time off during the requested slot")

    return start_nairobi, end_nairobi


def list_available_slots(
    db: Session,
    doctor_id: uuid.UUID,
    clinic_date: date,
    now: datetime,
) -> list[tuple[datetime, datetime]]:
    """Compute open 30-minute slots for a doctor on a given clinic date."""
    try:
        day_start, next_day_start = clinic_day_bounds(clinic_date)
    except ValueError as exc:
        raise RuleViolationError(str(exc)) from exc

    if db.get(Doctor, doctor_id) is None:
        raise NotFoundError("Doctor not found")

    now_nairobi = to_nairobi(now)
    cutoff = now_nairobi + MIN_NOTICE
    if next_day_start <= cutoff:
        return []

    shifts = get_effective_shifts(db, doctor_id, clinic_date)
    if not shifts:
        return []

    booked_starts = {
        to_nairobi(ts)
        for ts in db.execute(
            select(Appointment.start_time).where(
                Appointment.doctor_id == doctor_id,
                Appointment.status == "booked",
                Appointment.start_time >= day_start,
                Appointment.start_time < next_day_start,
            )
        )
        .scalars()
        .all()
    }

    time_offs = (
        db.execute(
            select(DoctorTimeOff).where(
                DoctorTimeOff.doctor_id == doctor_id,
                DoctorTimeOff.start_time < next_day_start,
                DoctorTimeOff.end_time > day_start,
            )
        )
        .scalars()
        .all()
    )

    slots: list[tuple[datetime, datetime]] = []
    for s_start, s_end in sorted(shifts):
        for minute in range(s_start, s_end, SLOT_DURATION_MINUTES):
            slot_start = day_start + timedelta(minutes=minute)
            slot_end = slot_start + SLOT_DURATION
            if slot_start < cutoff:
                continue
            if slot_start in booked_starts:
                continue
            if any(to.start_time < slot_end and to.end_time > slot_start for to in time_offs):
                continue
            slots.append((slot_start, slot_end))
    return slots


def _map_booking_conflict(exc: DBAPIError, *, allow_deadlock: bool = False) -> None:
    """Raise ConflictError only for known booking unique violations (or deadlock on reschedule)."""
    orig = exc.orig
    sqlstate = getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    constraint_name = getattr(diag, "constraint_name", None)

    if sqlstate == "23505":
        if constraint_name == "uq_doctor_slot_booked":
            raise ConflictError("Doctor already has a booked appointment in this slot") from exc
        if constraint_name == "uq_patient_slot_booked":
            raise ConflictError("Patient already has a booked appointment in this slot") from exc
    if allow_deadlock and sqlstate == "40P01":
        raise ConflictError("Concurrent reschedule conflict; please retry") from exc


def _insert_booking(
    db: Session,
    doctor_id: uuid.UUID,
    patient_id: uuid.UUID,
    start_time: datetime,
    now: datetime,
) -> Appointment:
    """Validate and flush a new booked appointment without committing."""
    if db.get(Doctor, doctor_id) is None:
        raise NotFoundError("Doctor not found")
    if db.get(Patient, patient_id) is None:
        raise NotFoundError("Patient not found")

    _acquire_shared_coverage_lock(db)
    start_nairobi, end_nairobi = validate_slot(db, doctor_id, start_time, now)

    appointment = Appointment(
        doctor_id=doctor_id,
        patient_id=patient_id,
        start_time=start_nairobi,
        end_time=end_nairobi,
        status="booked",
    )
    db.add(appointment)
    db.flush()
    db.refresh(appointment)
    return appointment


def book_appointment(
    db: Session,
    doctor_id: uuid.UUID,
    patient_id: uuid.UUID,
    start_time: datetime,
    now: datetime,
) -> Appointment:
    """Book a 30-minute slot, relying on PostgreSQL partial unique indexes for concurrency."""
    try:
        appointment = _insert_booking(
            db,
            doctor_id=doctor_id,
            patient_id=patient_id,
            start_time=start_time,
            now=now,
        )
        db.commit()
        return appointment
    except IntegrityError as exc:
        db.rollback()
        _map_booking_conflict(exc)
        raise
    except Exception:
        db.rollback()
        raise


def cancel_appointment(
    db: Session,
    appointment_id: uuid.UUID,
    reason: str,
    now: datetime,
) -> Appointment:
    """Soft-cancel an active booking inside a single locked transaction."""
    try:
        now_nairobi = to_nairobi(now)
        appointment = db.execute(
            select(Appointment).where(Appointment.id == appointment_id).with_for_update()
        ).scalar_one_or_none()
        if appointment is None:
            raise NotFoundError("Appointment not found")
        if appointment.status == "cancelled":
            raise ConflictError("Appointment is already cancelled")

        appointment.status = "cancelled"
        appointment.cancellation_reason = reason
        appointment.cancelled_at = now_nairobi
        appointment.updated_at = now_nairobi
        db.flush()
        db.refresh(appointment)
        db.commit()
        return appointment
    except Exception:
        db.rollback()
        raise


def reschedule_appointment(
    db: Session,
    appointment_id: uuid.UUID,
    new_start_time: datetime,
    new_doctor_id: uuid.UUID | None,
    now: datetime,
) -> Appointment:
    """Atomically move an active booking to a new slot/doctor inside one transaction."""
    try:
        now_nairobi = to_nairobi(now)
        appointment = db.execute(
            select(Appointment).where(Appointment.id == appointment_id).with_for_update()
        ).scalar_one_or_none()
        if appointment is None:
            raise NotFoundError("Appointment not found")
        if appointment.status == "cancelled":
            raise ConflictError("Cannot reschedule a cancelled appointment")

        target_doctor_id = new_doctor_id or appointment.doctor_id
        if target_doctor_id != appointment.doctor_id and db.get(Doctor, target_doctor_id) is None:
            raise NotFoundError("Doctor not found")

        _acquire_shared_coverage_lock(db)
        start_nairobi, end_nairobi = validate_slot(
            db, target_doctor_id, new_start_time, now_nairobi
        )

        if (
            target_doctor_id == appointment.doctor_id
            and to_nairobi(appointment.start_time) == start_nairobi
        ):
            db.flush()
            db.refresh(appointment)
            db.commit()
            return appointment

        appointment.doctor_id = target_doctor_id
        appointment.start_time = start_nairobi
        appointment.end_time = end_nairobi
        appointment.updated_at = now_nairobi
        db.flush()
        db.refresh(appointment)
        db.commit()
        return appointment
    except DBAPIError as exc:
        db.rollback()
        _map_booking_conflict(exc, allow_deadlock=True)
        raise
    except Exception:
        db.rollback()
        raise


def list_patient_appointments(
    db: Session,
    patient_id: uuid.UUID,
    now: datetime,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[Appointment], int]:
    """List upcoming booked appointments for a patient ordered by start_time ASC."""
    if db.get(Patient, patient_id) is None:
        raise NotFoundError("Patient not found")

    now_nairobi = to_nairobi(now)
    criteria = (
        Appointment.patient_id == patient_id,
        Appointment.status == "booked",
        Appointment.start_time >= now_nairobi,
    )
    total = db.execute(select(func.count()).select_from(Appointment).where(*criteria)).scalar_one()
    items = (
        db.execute(
            select(Appointment)
            .where(*criteria)
            .order_by(Appointment.start_time.asc(), Appointment.id.asc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )
    return list(items), total


def _patient_history_stmt(
    patient_id: uuid.UUID,
    limit: int,
    cursor_pos: tuple[datetime, uuid.UUID] | None = None,
    status_filter: str | None = None,
) -> Select[tuple[Appointment]]:
    stmt = select(Appointment).where(Appointment.patient_id == patient_id)
    if status_filter is not None:
        stmt = stmt.where(Appointment.status == status_filter)
    if cursor_pos is not None:
        cursor_start_time, cursor_id = cursor_pos
        stmt = stmt.where(
            tuple_(Appointment.start_time, Appointment.id) < (cursor_start_time, cursor_id)
        )
    return stmt.order_by(Appointment.start_time.desc(), Appointment.id.desc()).limit(limit + 1)


def list_patient_history(
    db: Session,
    *,
    patient_id: uuid.UUID,
    limit: int = 20,
    cursor: str | None = None,
    status_filter: str | None = None,
) -> tuple[list[Appointment], bool, str | None]:
    """List full appointment history for a patient using keyset cursor pagination."""
    if db.get(Patient, patient_id) is None:
        raise NotFoundError("Patient not found")

    cursor_pos = decode_cursor(cursor) if cursor is not None else None
    stmt = _patient_history_stmt(
        patient_id=patient_id,
        limit=limit,
        cursor_pos=cursor_pos,
        status_filter=status_filter,
    )
    rows = list(db.execute(stmt).scalars().all())
    has_more = len(rows) > limit
    items = rows[:limit]
    next_cursor = encode_cursor(items[-1].start_time, items[-1].id) if has_more else None
    return items, has_more, next_cursor


def _acquire_coverage_lock(db: Session) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": SCHEDULE_COVERAGE_LOCK_KEY},
    )


def _acquire_shared_coverage_lock(db: Session) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock_shared(:key)"),
        {"key": SCHEDULE_COVERAGE_LOCK_KEY},
    )


def _validate_non_overlapping_blocks(blocks: list[ShiftBlock]) -> list[ShiftBlock]:
    for start_min, end_min in blocks:
        if (
            start_min < 0
            or end_min > MINUTES_PER_DAY
            or start_min >= end_min
            or start_min % SLOT_DURATION_MINUTES != 0
            or end_min % SLOT_DURATION_MINUTES != 0
        ):
            raise RuleViolationError(
                "Shift blocks must be 30-minute aligned within 0..1440 with start < end"
            )
    ordered = sorted(blocks)
    for idx in range(1, len(ordered)):
        if ordered[idx - 1][1] > ordered[idx][0]:
            raise RuleViolationError("Shift blocks for the same doctor must not overlap")
    return ordered


def _verify_date_coverage(db: Session, clinic_date: date) -> None:
    """Verify every 30-minute slot on clinic_date has >= 1 on-shift doctor."""
    day_start, next_day_start = clinic_day_bounds(clinic_date)
    doctor_ids = db.execute(select(Doctor.id)).scalars().all()
    if not doctor_ids:
        raise ConflictError("Clinic has no doctors to maintain 24/7 coverage")

    overrides_by_doc: dict[uuid.UUID, list[ScheduleOverride]] = defaultdict(list)
    for row in (
        db.execute(select(ScheduleOverride).where(ScheduleOverride.override_date == clinic_date))
        .scalars()
        .all()
    ):
        overrides_by_doc[row.doctor_id].append(row)

    weekly_by_doc: dict[uuid.UUID, list[ShiftBlock]] = defaultdict(list)
    for row in (
        db.execute(select(WorkingHours).where(WorkingHours.weekday == clinic_date.weekday()))
        .scalars()
        .all()
    ):
        weekly_by_doc[row.doctor_id].append((row.start_minute, row.end_minute))

    time_off_by_doc: dict[uuid.UUID, list[tuple[datetime, datetime]]] = defaultdict(list)
    for row in (
        db.execute(
            select(DoctorTimeOff).where(
                DoctorTimeOff.start_time < next_day_start,
                DoctorTimeOff.end_time > day_start,
            )
        )
        .scalars()
        .all()
    ):
        time_off_by_doc[row.doctor_id].append((row.start_time, row.end_time))

    effective_by_doc: dict[uuid.UUID, list[ShiftBlock]] = {}
    for doc_id in doctor_ids:
        if doc_id in overrides_by_doc:
            effective_by_doc[doc_id] = [
                (r.start_minute, r.end_minute)
                for r in overrides_by_doc[doc_id]
                if r.start_minute is not None and r.end_minute is not None
            ]
        else:
            effective_by_doc[doc_id] = weekly_by_doc.get(doc_id, [])

    for slot_min in range(0, MINUTES_PER_DAY, SLOT_DURATION_MINUTES):
        slot_start = day_start + timedelta(minutes=slot_min)
        slot_end = slot_start + SLOT_DURATION
        covered = False
        for doc_id in doctor_ids:
            shifts = effective_by_doc[doc_id]
            if not any(s <= slot_min and slot_min + SLOT_DURATION_MINUTES <= e for s, e in shifts):
                continue
            if any(
                to_start < slot_end and to_end > slot_start
                for to_start, to_end in time_off_by_doc.get(doc_id, [])
            ):
                continue
            covered = True
            break
        if not covered:
            raise ConflictError(
                f"Schedule change would leave the clinic unstaffed at {slot_start.isoformat()}"
            )


def _dates_in_range(start_nairobi: datetime, end_nairobi: datetime) -> list[date]:
    last_instant = end_nairobi - timedelta(microseconds=1)
    start_date = start_nairobi.date()
    end_date = last_instant.date()
    days: list[date] = []
    curr = start_date
    while True:
        try:
            clinic_day_bounds(curr)
        except ValueError as exc:
            raise RuleViolationError(str(exc)) from exc
        days.append(curr)
        if curr == end_date:
            break
        try:
            curr += timedelta(days=1)
        except OverflowError as exc:
            raise RuleViolationError("Date range overflows supported calendar bounds") from exc
    return days


def _verify_recurring_week_coverage(db: Session) -> None:
    """Verify all 336 weekly slots and any dates with overrides or time off keep >= 1 doctor."""
    weekly_by_day: dict[int, list[ShiftBlock]] = defaultdict(list)
    for row in db.execute(select(WorkingHours)).scalars().all():
        weekly_by_day[row.weekday].append((row.start_minute, row.end_minute))

    for weekday in range(7):
        day_shifts = weekly_by_day.get(weekday, [])
        for slot_min in range(0, MINUTES_PER_DAY, SLOT_DURATION_MINUTES):
            if not any(
                s <= slot_min and slot_min + SLOT_DURATION_MINUTES <= e for s, e in day_shifts
            ):
                raise ConflictError(
                    f"Working hours change would leave weekday {weekday} "
                    f"minute {slot_min} unstaffed"
                )

    special_dates: set[date] = set(
        db.execute(select(ScheduleOverride.override_date).distinct()).scalars().all()
    )
    for to_start, to_end in db.execute(
        select(DoctorTimeOff.start_time, DoctorTimeOff.end_time)
    ).all():
        special_dates.update(_dates_in_range(to_nairobi(to_start), to_nairobi(to_end)))

    for special_date in sorted(special_dates):
        _verify_date_coverage(db, special_date)


def add_time_off(
    db: Session,
    doctor_id: uuid.UUID,
    start_time: datetime,
    end_time: datetime,
    reason: str,
) -> DoctorTimeOff:
    """Add a doctor time-off block while enforcing the 24/7 minimum-1-doctor invariant."""
    try:
        start_nairobi = to_nairobi(start_time)
        end_nairobi = to_nairobi(end_time)
    except ValueError as exc:
        raise RuleViolationError(str(exc)) from exc

    if start_nairobi >= end_nairobi:
        raise RuleViolationError("Time-off start_time must be before end_time")
    if "\x00" in reason or not reason.strip():
        raise RuleViolationError("Time-off reason must be non-empty")

    affected_dates = _dates_in_range(start_nairobi, end_nairobi)

    try:
        _acquire_coverage_lock(db)

        if db.get(Doctor, doctor_id) is None:
            raise NotFoundError("Doctor not found")

        overlap = db.execute(
            select(DoctorTimeOff.id)
            .where(
                DoctorTimeOff.doctor_id == doctor_id,
                DoctorTimeOff.start_time < end_nairobi,
                DoctorTimeOff.end_time > start_nairobi,
            )
            .limit(1)
        ).scalar_one_or_none()
        if overlap is not None:
            raise RuleViolationError("Time-off block overlaps an existing time-off block")

        time_off = DoctorTimeOff(
            doctor_id=doctor_id,
            start_time=start_nairobi,
            end_time=end_nairobi,
            reason=reason.strip(),
        )
        db.add(time_off)
        db.flush()

        for affected_date in affected_dates:
            _verify_date_coverage(db, affected_date)

        db.refresh(time_off)
        db.commit()
        return time_off
    except Exception:
        db.rollback()
        raise


def set_schedule_override(
    db: Session,
    doctor_id: uuid.UUID,
    override_date: date,
    shifts: list[ShiftBlock],
) -> list[ScheduleOverride]:
    """Replace a doctor's schedule for a specific date while enforcing 24/7 coverage."""
    try:
        clinic_day_bounds(override_date)
    except ValueError as exc:
        raise RuleViolationError(str(exc)) from exc

    ordered_shifts = _validate_non_overlapping_blocks(shifts) if shifts else []

    try:
        _acquire_coverage_lock(db)

        if db.get(Doctor, doctor_id) is None:
            raise NotFoundError("Doctor not found")

        db.execute(
            delete(ScheduleOverride).where(
                ScheduleOverride.doctor_id == doctor_id,
                ScheduleOverride.override_date == override_date,
            )
        )

        created: list[ScheduleOverride] = []
        if not ordered_shifts:
            row = ScheduleOverride(
                doctor_id=doctor_id,
                override_date=override_date,
                start_minute=None,
                end_minute=None,
            )
            db.add(row)
            created.append(row)
        else:
            for start_min, end_min in ordered_shifts:
                row = ScheduleOverride(
                    doctor_id=doctor_id,
                    override_date=override_date,
                    start_minute=start_min,
                    end_minute=end_min,
                )
                db.add(row)
                created.append(row)

        db.flush()
        _verify_date_coverage(db, override_date)
        for row in created:
            db.refresh(row)
        db.commit()
        return created
    except Exception:
        db.rollback()
        raise


def replace_working_hours(
    db: Session,
    doctor_id: uuid.UUID,
    shifts: list[tuple[int, int, int]],
) -> list[WorkingHours]:
    """Replace a doctor's recurring weekly working hours while enforcing 24/7 coverage."""
    grouped: dict[int, list[ShiftBlock]] = defaultdict(list)
    for weekday, start_min, end_min in shifts:
        if weekday < 0 or weekday > 6:
            raise RuleViolationError("Weekday must be between 0 (Monday) and 6 (Sunday)")
        grouped[weekday].append((start_min, end_min))

    validated: list[tuple[int, int, int]] = []
    for weekday in sorted(grouped):
        for start_min, end_min in _validate_non_overlapping_blocks(grouped[weekday]):
            validated.append((weekday, start_min, end_min))

    try:
        _acquire_coverage_lock(db)

        if db.get(Doctor, doctor_id) is None:
            raise NotFoundError("Doctor not found")

        db.execute(delete(WorkingHours).where(WorkingHours.doctor_id == doctor_id))

        created: list[WorkingHours] = []
        for weekday, start_min, end_min in validated:
            row = WorkingHours(
                doctor_id=doctor_id,
                weekday=weekday,
                start_minute=start_min,
                end_minute=end_min,
            )
            db.add(row)
            created.append(row)

        db.flush()
        _verify_recurring_week_coverage(db)
        for row in created:
            db.refresh(row)
        db.commit()
        return created
    except Exception:
        db.rollback()
        raise
