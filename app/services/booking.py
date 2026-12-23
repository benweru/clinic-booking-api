import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import Select, func, select, tuple_
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, NotFoundError, RuleViolationError
from app.core.pagination import decode_cursor, encode_cursor
from app.core.time import (
    MIN_NOTICE,
    SLOT_DURATION,
    SLOT_DURATION_MINUTES,
    clinic_day_bounds,
    minute_of_day,
    to_nairobi,
)
from app.models.appointment import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.models.schedule import DoctorTimeOff
from app.services.schedule import (
    ShiftBlock,
    _acquire_shared_coverage_lock,
    get_effective_shifts,
)

__all__ = [
    "ShiftBlock",
    "_insert_booking",
    "_map_booking_conflict",
    "_patient_history_stmt",
    "book_appointment",
    "cancel_appointment",
    "get_appointment",
    "list_available_slots",
    "list_patient_appointments",
    "list_patient_history",
    "reschedule_appointment",
    "validate_slot",
]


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


def get_appointment(db: Session, appointment_id: uuid.UUID) -> Appointment:
    """Return a single appointment by ID or raise NotFoundError."""
    appointment = db.get(Appointment, appointment_id)
    if appointment is None:
        raise NotFoundError("Appointment not found")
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
        if to_nairobi(appointment.start_time) <= now_nairobi:
            raise ConflictError("Cannot cancel an appointment that has already started or passed.")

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
        if to_nairobi(appointment.start_time) <= now_nairobi:
            raise ConflictError(
                "Cannot reschedule an appointment that has already started or passed."
            )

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
