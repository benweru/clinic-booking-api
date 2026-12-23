import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, NotFoundError, RuleViolationError
from app.core.time import (
    MINUTES_PER_DAY,
    SLOT_DURATION,
    SLOT_DURATION_MINUTES,
    clinic_day_bounds,
    to_nairobi,
)
from app.models.appointment import Appointment
from app.models.doctor import Doctor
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
    for override in (
        db.execute(select(ScheduleOverride).where(ScheduleOverride.override_date == clinic_date))
        .scalars()
        .all()
    ):
        overrides_by_doc[override.doctor_id].append(override)

    weekly_by_doc: dict[uuid.UUID, list[ShiftBlock]] = defaultdict(list)
    for shift in (
        db.execute(select(WorkingHours).where(WorkingHours.weekday == clinic_date.weekday()))
        .scalars()
        .all()
    ):
        weekly_by_doc[shift.doctor_id].append((shift.start_minute, shift.end_minute))

    time_off_by_doc: dict[uuid.UUID, list[tuple[datetime, datetime]]] = defaultdict(list)
    for time_off in (
        db.execute(
            select(DoctorTimeOff).where(
                DoctorTimeOff.start_time < next_day_start,
                DoctorTimeOff.end_time > day_start,
            )
        )
        .scalars()
        .all()
    ):
        time_off_by_doc[time_off.doctor_id].append((time_off.start_time, time_off.end_time))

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
    *,
    now: datetime,
) -> DoctorTimeOff:
    """Add a doctor time-off block while enforcing 24/7 coverage and active-booking checks."""
    try:
        start_nairobi = to_nairobi(start_time)
        end_nairobi = to_nairobi(end_time)
        now_nairobi = to_nairobi(now)
    except ValueError as exc:
        raise RuleViolationError(str(exc)) from exc

    if start_nairobi >= end_nairobi:
        raise RuleViolationError("Time-off start_time must be before end_time")
    if end_nairobi <= now_nairobi:
        raise RuleViolationError("Time off cannot end in the past.")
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

        conflicting_starts = (
            db.execute(
                select(Appointment.start_time)
                .where(
                    Appointment.doctor_id == doctor_id,
                    Appointment.status == "booked",
                    Appointment.start_time < end_nairobi,
                    Appointment.end_time > start_nairobi,
                    Appointment.end_time > now_nairobi,
                )
                .order_by(Appointment.start_time.asc())
            )
            .scalars()
            .all()
        )
        if conflicting_starts:
            first_start = to_nairobi(conflicting_starts[0]).isoformat()
            count = len(conflicting_starts)
            noun = "appointment" if count == 1 else "appointments"
            raise ConflictError(
                f"Doctor has {count} active booked {noun} overlapping this time-off window "
                f"(earliest at {first_start}); cancel or reschedule them first."
            )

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
