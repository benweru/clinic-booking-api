import uuid
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, DOCTOR_E_ID, PATIENT_1_ID, PATIENT_2_ID
from app.main import create_app
from app.models.appointment import Appointment


def _book(
    client: TestClient,
    doctor_id: uuid.UUID = DOCTOR_B_ID,
    patient_id: uuid.UUID = PATIENT_1_ID,
    start_time: str = "2027-01-06T10:00:00+03:00",
) -> dict:
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(doctor_id),
            "patient_id": str(patient_id),
            "start_time": start_time,
        },
    )
    assert resp.status_code == 201
    return resp.json()


def test_reschedule_moves_time_and_optionally_doctor(client: TestClient) -> None:
    appt = _book(client, DOCTOR_B_ID, PATIENT_1_ID, "2027-01-06T10:00:00+03:00")

    # Move time only (same doctor)
    r1 = client.patch(
        f"/appointments/{appt['id']}/reschedule",
        json={"start_time": "2027-01-06T11:00:00+03:00"},
    )
    assert r1.status_code == 200
    assert r1.json()["doctor_id"] == str(DOCTOR_B_ID)
    assert r1.json()["start_time"] == "2027-01-06T11:00:00+03:00"
    assert r1.json()["end_time"] == "2027-01-06T11:30:00+03:00"

    # Move time and switch doctor to Dr. E (also works 08:00-16:00 on Wednesday)
    r2 = client.patch(
        f"/appointments/{appt['id']}/reschedule",
        json={
            "start_time": "2027-01-06T12:00:00+03:00",
            "doctor_id": str(DOCTOR_E_ID),
        },
    )
    assert r2.status_code == 200
    assert r2.json()["doctor_id"] == str(DOCTOR_E_ID)
    assert r2.json()["start_time"] == "2027-01-06T12:00:00+03:00"


def test_reschedule_same_slot_noop_returns_200_and_enforces_notice(
    client: TestClient,
    test_session_factory,
) -> None:
    appt = _book(client, DOCTOR_B_ID, PATIENT_1_ID, "2027-01-04T09:00:00+03:00")

    # Frozen now = 08:00 -> 09:00 has 60m notice -> same-slot no-op returns 200
    r_ok = client.patch(
        f"/appointments/{appt['id']}/reschedule",
        json={"start_time": "2027-01-04T09:00:00+03:00"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["start_time"] == "2027-01-04T09:00:00+03:00"

    # Advance clock to 08:30 -> 09:00 is under 1h notice -> even same-slot no-op returns 422
    app = create_app()

    def _get_db():
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_now] = lambda: datetime(2027, 1, 4, 8, 30, tzinfo=NAIROBI_TZ)
    with TestClient(app) as c2:
        r_late = c2.patch(
            f"/appointments/{appt['id']}/reschedule",
            json={"start_time": "2027-01-04T09:00:00+03:00"},
        )
    assert r_late.status_code == 422


def test_reschedule_cancelled_and_unknown_return_409_and_404(client: TestClient) -> None:
    appt = _book(client, DOCTOR_B_ID, PATIENT_1_ID, "2027-01-06T10:00:00+03:00")
    assert (
        client.patch(
            f"/appointments/{appt['id']}/cancel",
            json={"reason": "Cancelled"},
        ).status_code
        == 200
    )

    assert (
        client.patch(
            f"/appointments/{appt['id']}/reschedule",
            json={"start_time": "2027-01-06T11:00:00+03:00"},
        ).status_code
        == 409
    )

    # Unknown appointment -> 404
    assert (
        client.patch(
            f"/appointments/{uuid.uuid4()}/reschedule",
            json={"start_time": "2027-01-06T11:00:00+03:00"},
        ).status_code
        == 404
    )

    # Unknown target doctor -> 404
    appt2 = _book(client, DOCTOR_B_ID, PATIENT_1_ID, "2027-01-06T10:30:00+03:00")
    assert (
        client.patch(
            f"/appointments/{appt2['id']}/reschedule",
            json={
                "start_time": "2027-01-06T11:00:00+03:00",
                "doctor_id": str(uuid.uuid4()),
            },
        ).status_code
        == 404
    )


def test_failed_reschedule_preserves_original(
    client: TestClient,
    db_session: Session,
) -> None:
    appt1 = _book(client, DOCTOR_B_ID, PATIENT_1_ID, "2027-01-06T10:00:00+03:00")
    _book(client, DOCTOR_B_ID, PATIENT_2_ID, "2027-01-06T11:00:00+03:00")

    # 422 failure (misaligned slot) preserves original booking
    r_422 = client.patch(
        f"/appointments/{appt1['id']}/reschedule",
        json={"start_time": "2027-01-06T11:15:00+03:00"},
    )
    assert r_422.status_code == 422

    # 422 failure (sub-microsecond fractional seconds >6 digits) preserves original booking
    r_sub_us = client.patch(
        f"/appointments/{appt1['id']}/reschedule",
        json={"start_time": "2027-01-06T12:00:00.0000001+03:00"},
    )
    assert r_sub_us.status_code == 422

    # 409 failure (target slot occupied by patient 2) preserves original booking
    r_409 = client.patch(
        f"/appointments/{appt1['id']}/reschedule",
        json={"start_time": "2027-01-06T11:00:00+03:00"},
    )
    assert r_409.status_code == 409

    db_session.expire_all()
    row = db_session.get(Appointment, uuid.UUID(appt1["id"]))
    assert row is not None
    assert row.status == "booked"
    assert row.doctor_id == DOCTOR_B_ID
    assert row.start_time.astimezone(NAIROBI_TZ) == datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ)


def test_reschedule_past_appointment_returns_409(
    client: TestClient,
    db_session: Session,
    test_session_factory,
) -> None:
    appt = _book(client, DOCTOR_B_ID, PATIENT_1_ID, "2027-01-06T10:00:00+03:00")

    def _client_at(now_dt: datetime) -> TestClient:
        app = create_app()

        def _get_db():
            db = test_session_factory()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _get_db
        app.dependency_overrides[get_now] = lambda: now_dt
        return TestClient(app)

    # At start_time (10:00) -> 409 even for a valid future slot (or invalid slot)
    with _client_at(datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ)) as c_start:
        r_start = c_start.patch(
            f"/appointments/{appt['id']}/reschedule",
            json={"start_time": "2027-01-06T14:00:00+03:00"},
        )
    assert r_start.status_code == 409

    # After start_time (11:00) -> 409 checked BEFORE target slot validation
    with _client_at(datetime(2027, 1, 6, 11, 0, tzinfo=NAIROBI_TZ)) as c_after:
        r_after = c_after.patch(
            f"/appointments/{appt['id']}/reschedule",
            json={"start_time": "2027-01-06T11:15:00+03:00"},
        )
    assert r_after.status_code == 409

    db_session.expire_all()
    row = db_session.get(Appointment, uuid.UUID(appt["id"]))
    assert row is not None
    assert row.status == "booked"
    assert row.doctor_id == DOCTOR_B_ID
    assert row.start_time.astimezone(NAIROBI_TZ) == datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ)
