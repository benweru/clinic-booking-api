import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.time import NAIROBI_TZ
from app.db.seed import (
    DOCTOR_A_ID,
    DOCTOR_B_ID,
    DOCTOR_D_ID,
    DOCTOR_E_ID,
    PATIENT_1_ID,
    PATIENT_2_ID,
)
from app.services.booking import book_appointment
from app.services.schedule import add_time_off
from tests.conftest import FROZEN_NOW


def test_book_appointment_returns_201_in_nairobi_offset(client: TestClient) -> None:
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["doctor_id"] == str(DOCTOR_B_ID)
    assert body["patient_id"] == str(PATIENT_1_ID)
    assert body["start_time"] == "2027-01-04T10:00:00+03:00"
    assert body["end_time"] == "2027-01-04T10:30:00+03:00"
    assert body["status"] == "booked"
    assert body["cancellation_reason"] is None
    assert body["cancelled_at"] is None


def test_book_utc_timestamp_converts_to_nairobi_weekday(client: TestClient) -> None:
    # 2027-01-04T22:00:00Z is 2027-01-05T01:00:00+03:00 (Tuesday), when Dr. A works 00:00-08:00
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_A_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T22:00:00Z",
        },
    )
    assert resp.status_code == 201
    assert resp.json()["start_time"] == "2027-01-05T01:00:00+03:00"
    assert resp.json()["end_time"] == "2027-01-05T01:30:00+03:00"


@pytest.mark.parametrize(
    "bad_start_time",
    [
        "2027-01-04T10:00:00",  # naive datetime
        1799046000,  # integer unix timestamp
        1799046000.5,  # float unix timestamp
        "1799046000",  # numeric string
        "9999-12-31T23:30:00Z",  # overflows Nairobi conversion
    ],
)
def test_book_rejects_naive_numeric_and_overflow_datetimes(
    client: TestClient,
    bad_start_time: object,
) -> None:
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": bad_start_time,
        },
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "bad_slot",
    [
        "2027-01-04T09:10:00+03:00",  # misaligned minutes
        "2027-01-04T09:00:15+03:00",  # non-zero seconds
        "2027-01-04T09:00:00.123000+03:00",  # non-zero microseconds
        "2027-01-04T10:00:00.0000001+03:00",  # sub-microsecond (>6 fractional digits)
    ],
)
def test_book_rejects_misaligned_or_subminute_slots(client: TestClient, bad_slot: str) -> None:
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": bad_slot,
        },
    )
    assert resp.status_code == 422


def test_book_rejects_slot_outside_doctor_shift(client: TestClient) -> None:
    # Dr. B works 08:00-16:00 Mon-Fri; 16:00 would end at 16:30 (outside shift)
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T16:00:00+03:00",
        },
    )
    assert resp.status_code == 422


def test_book_rejects_slot_during_doctor_time_off(
    client: TestClient,
    db_session: Session,
) -> None:
    # On Wednesday 2027-01-06, both Dr. B and Dr. E work 08:00-16:00, so Dr. B can take time off
    add_time_off(
        db_session,
        doctor_id=DOCTOR_B_ID,
        start_time=datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ),
        end_time=datetime(2027, 1, 6, 12, 0, tzinfo=NAIROBI_TZ),
        reason="Medical conference",
        now=FROZEN_NOW,
    )
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-06T10:30:00+03:00",
        },
    )
    assert resp.status_code == 422


def test_book_notice_boundary_exact_60m_vs_59m59s(
    client: TestClient,
    test_session_factory,
) -> None:
    # Frozen now is 08:00:00+03:00 -> 09:00:00+03:00 is exactly 60:00 notice -> 201
    resp_ok = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T09:00:00+03:00",
        },
    )
    assert resp_ok.status_code == 201

    # With now = 08:00:01+03:00, 09:00:00+03:00 is 59m59s notice -> 422
    from app.api.deps import get_db, get_now
    from app.main import create_app

    app = create_app()

    def _get_db():
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_now] = lambda: datetime(2027, 1, 4, 8, 0, 1, tzinfo=NAIROBI_TZ)
    with TestClient(app) as c2:
        resp_fail = c2.post(
            "/appointments",
            json={
                "doctor_id": str(DOCTOR_B_ID),
                "patient_id": str(PATIENT_2_ID),
                "start_time": "2027-01-04T09:00:00+03:00",
            },
        )
    assert resp_fail.status_code == 422


def test_book_2330_slot_ends_at_midnight_next_day(client: TestClient) -> None:
    # Dr. D works 16:00-24:00 on Monday (2027-01-04)
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_D_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T23:30:00+03:00",
        },
    )
    assert resp.status_code == 201
    assert resp.json()["start_time"] == "2027-01-04T23:30:00+03:00"
    assert resp.json()["end_time"] == "2027-01-05T00:00:00+03:00"


def test_book_unknown_doctor_or_patient_returns_404(client: TestClient) -> None:
    resp_doc = client.post(
        "/appointments",
        json={
            "doctor_id": str(uuid.uuid4()),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
    )
    assert resp_doc.status_code == 404

    resp_pat = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(uuid.uuid4()),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
    )
    assert resp_pat.status_code == 404


def test_book_doctor_conflict_and_patient_conflict_return_409(client: TestClient) -> None:
    # Wednesday 2027-01-06 10:00 -> both Dr. B and Dr. E work 08:00-16:00
    r1 = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-06T10:00:00+03:00",
        },
    )
    assert r1.status_code == 201

    # Same doctor, different patient -> 409 (uq_doctor_slot_booked)
    r_doc_conflict = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_2_ID),
            "start_time": "2027-01-06T10:00:00+03:00",
        },
    )
    assert r_doc_conflict.status_code == 409
    assert "doctor" in r_doc_conflict.json()["detail"].lower()

    # Same patient, different doctor -> 409 (uq_patient_slot_booked)
    r_pat_conflict = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_E_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-06T10:00:00+03:00",
        },
    )
    assert r_pat_conflict.status_code == 409
    assert "patient" in r_pat_conflict.json()["detail"].lower()


def test_non_booking_integrity_error_is_not_mapped_to_409(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify non-booking IntegrityErrors (e.g. CHECK/FK) are re-raised, not mapped to 409."""
    from app.services import booking as booking_service

    # Force a CHECK constraint violation (wrong end_time duration)
    def _bad_validate(_db, _doctor_id, start_time, _now):
        return start_time, start_time + timedelta(minutes=15)

    monkeypatch.setattr(booking_service, "validate_slot", _bad_validate)

    with pytest.raises(IntegrityError):
        book_appointment(
            db_session,
            doctor_id=DOCTOR_B_ID,
            patient_id=PATIENT_1_ID,
            start_time=datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ),
            now=datetime(2027, 1, 4, 8, 0, tzinfo=NAIROBI_TZ),
        )
