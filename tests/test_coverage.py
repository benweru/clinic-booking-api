from datetime import date, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.core.time import NAIROBI_TZ
from app.db.seed import (
    DOCTOR_A_ID,
    DOCTOR_B_ID,
    DOCTOR_E_ID,
    seed_database,
)
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.models.schedule import ClinicHoliday, DoctorTimeOff
from app.models.working_hours import WorkingHours
from app.services.schedule import (
    _verify_date_coverage,
    _verify_recurring_week_coverage,
    add_time_off,
    replace_working_hours,
    set_schedule_override,
)
from tests.conftest import FROZEN_NOW


def test_seed_covers_all_336_weekly_slots_and_is_idempotent(db_session: Session) -> None:
    _verify_recurring_week_coverage(db_session)

    # Verify idempotency: running seed again does not duplicate rows
    before_doctors = db_session.execute(select(func.count()).select_from(Doctor)).scalar_one()
    before_wh = db_session.execute(select(func.count()).select_from(WorkingHours)).scalar_one()
    before_patients = db_session.execute(select(func.count()).select_from(Patient)).scalar_one()
    before_holidays = db_session.execute(
        select(func.count()).select_from(ClinicHoliday)
    ).scalar_one()

    seed_database(db_session, years=[2027, 2028])

    assert (
        db_session.execute(select(func.count()).select_from(Doctor)).scalar_one() == before_doctors
    )
    assert (
        db_session.execute(select(func.count()).select_from(WorkingHours)).scalar_one() == before_wh
    )
    assert (
        db_session.execute(select(func.count()).select_from(Patient)).scalar_one()
        == before_patients
    )
    assert (
        db_session.execute(select(func.count()).select_from(ClinicHoliday)).scalar_one()
        == before_holidays
    )
    assert before_doctors == 5
    assert before_patients == 3
    assert before_holidays > 0


def test_all_seeded_holidays_have_full_24_7_coverage(db_session: Session) -> None:
    holidays_list = db_session.execute(select(ClinicHoliday.holiday_date)).scalars().all()
    assert len(holidays_list) >= 10
    for holiday_date in holidays_list:
        _verify_date_coverage(db_session, holiday_date)


def test_sole_doctor_time_off_rejected_with_409_and_nothing_persisted(
    db_session: Session,
) -> None:
    # Monday 2027-01-04 08:00-16:00 is covered ONLY by Dr. B
    with pytest.raises(ConflictError):
        add_time_off(
            db_session,
            doctor_id=DOCTOR_B_ID,
            start_time=datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ),
            end_time=datetime(2027, 1, 4, 12, 0, tzinfo=NAIROBI_TZ),
            reason="Personal errand",
            now=FROZEN_NOW,
        )

    count = db_session.execute(select(func.count()).select_from(DoctorTimeOff)).scalar_one()
    assert count == 0


def test_recurring_coverage_still_checks_dates_that_already_have_time_off(
    db_session: Session,
) -> None:
    # Time-off dates are outside the weekly template, so coverage must re-check them.
    add_time_off(
        db_session,
        doctor_id=DOCTOR_B_ID,
        start_time=datetime(2027, 1, 6, 8, 0, tzinfo=NAIROBI_TZ),
        end_time=datetime(2027, 1, 6, 16, 0, tzinfo=NAIROBI_TZ),
        reason="Annual leave",
        now=FROZEN_NOW,
    )
    _verify_recurring_week_coverage(db_session)

    # Dr. E is now the only Wednesday 08:00-16:00 cover. Dropping that shift must fail.
    with pytest.raises(ConflictError):
        replace_working_hours(
            db_session,
            DOCTOR_E_ID,
            [(d, 480, 960) for d in (3, 4, 5, 6)],  # dropped Wednesday (weekday=2)
        )


def test_redundant_time_off_allowed_then_second_doctor_rejected(db_session: Session) -> None:
    # Wednesday 2027-01-06 08:00-16:00 is covered by BOTH Dr. B and Dr. E
    to = add_time_off(
        db_session,
        doctor_id=DOCTOR_B_ID,
        start_time=datetime(2027, 1, 6, 8, 0, tzinfo=NAIROBI_TZ),
        end_time=datetime(2027, 1, 6, 16, 0, tzinfo=NAIROBI_TZ),
        reason="Annual leave",
        now=FROZEN_NOW,
    )
    assert to.id is not None

    # Now Dr. E is the sole doctor on Wednesday 08:00-16:00 -> rejected with 409
    with pytest.raises(ConflictError):
        add_time_off(
            db_session,
            doctor_id=DOCTOR_E_ID,
            start_time=datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ),
            end_time=datetime(2027, 1, 6, 12, 0, tzinfo=NAIROBI_TZ),
            reason="Sick leave",
            now=FROZEN_NOW,
        )


def test_holiday_day_off_override_guarded(db_session: Session) -> None:
    # Madaraka Day 2027-06-01 is a Tuesday; Dr. B is the sole doctor for 08:00-16:00
    holiday = date(2027, 6, 1)
    with pytest.raises(ConflictError):
        set_schedule_override(db_session, DOCTOR_B_ID, holiday, [])


def test_reseed_preserves_existing_custom_working_hours(db_session: Session) -> None:
    # Customize Dr. B's Monday shift (keeping 24/7 coverage by adding extra shift on Saturday)
    custom_shifts = [(d, 480, 960) for d in range(0, 6)]
    replace_working_hours(db_session, DOCTOR_B_ID, custom_shifts)

    seed_database(db_session, years=[2027, 2028])

    rows = (
        db_session.execute(
            select(WorkingHours)
            .where(WorkingHours.doctor_id == DOCTOR_B_ID)
            .order_by(WorkingHours.weekday.asc())
        )
        .scalars()
        .all()
    )
    assert len(rows) == 6


def test_working_hours_reduction_guarded(db_session: Session) -> None:
    # Dr. A is the sole doctor covering 00:00-08:00 Mon-Fri; dropping Monday must fail with 409
    with pytest.raises(ConflictError):
        replace_working_hours(
            db_session,
            DOCTOR_A_ID,
            [(d, 0, 480) for d in range(1, 5)],  # dropped Monday (weekday=0)
        )
