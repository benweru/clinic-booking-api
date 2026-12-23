from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID
from app.models.appointment import Appointment
from tests.conftest import run_alembic


def test_migrations_upgrade_downgrade_upgrade_and_no_drift(test_db_url: str) -> None:
    run_alembic("downgrade", "base", test_db_url)
    run_alembic("upgrade", "head", test_db_url)
    run_alembic("check", "head", test_db_url)


def test_db_rejects_tab_only_cancellation_reason(db_session: Session) -> None:
    start = datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ)
    appt = Appointment(
        doctor_id=DOCTOR_B_ID,
        patient_id=PATIENT_1_ID,
        start_time=start,
        end_time=start + timedelta(minutes=30),
        status="cancelled",
        cancellation_reason="\t\n  ",
        cancelled_at=datetime(2027, 1, 4, 8, 30, tzinfo=NAIROBI_TZ),
    )
    db_session.add(appt)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_db_rejects_non_30_minute_duration(db_session: Session) -> None:
    start = datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ)
    appt = Appointment(
        doctor_id=DOCTOR_B_ID,
        patient_id=PATIENT_1_ID,
        start_time=start,
        end_time=start + timedelta(minutes=45),
        status="booked",
    )
    db_session.add(appt)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_only_lower_email_unique_remains(db_session: Session) -> None:
    constraints = (
        db_session.execute(
            text(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'patients'::regclass AND contype = 'u'"
            )
        )
        .scalars()
        .all()
    )
    assert "uq_patients_email" not in constraints

    unique_indexes = (
        db_session.execute(
            text(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'patients' AND indexdef ILIKE 'CREATE UNIQUE INDEX%'"
            )
        )
        .scalars()
        .all()
    )
    assert "uq_patients_email" not in unique_indexes
    assert "uq_patients_email_lower" in unique_indexes
