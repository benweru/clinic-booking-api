import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID, PATIENT_2_ID
from app.main import create_app
from app.models.appointment import Appointment


def _book(client: TestClient, start_time: str = "2027-01-04T10:00:00+03:00") -> dict:
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": start_time,
        },
    )
    assert resp.status_code == 201
    return resp.json()


def test_cancel_sets_reason_and_timestamp(client: TestClient) -> None:
    appt = _book(client)
    resp = client.patch(
        f"/appointments/{appt['id']}/cancel",
        json={"reason": "  Unable to travel  "},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "cancelled"
    assert body["cancellation_reason"] == "Unable to travel"
    assert body["cancelled_at"] == "2027-01-04T08:00:00+03:00"


@pytest.mark.parametrize("bad_reason", ["", "   ", "\t\n ", "valid\x00reason"])
def test_cancel_rejects_blank_whitespace_or_nul_reason(
    client: TestClient,
    bad_reason: str,
) -> None:
    appt = _book(client)
    resp = client.patch(
        f"/appointments/{appt['id']}/cancel",
        json={"reason": bad_reason},
    )
    assert resp.status_code == 422


def test_cancel_reason_length_boundary(client: TestClient) -> None:
    appt1 = _book(client, "2027-01-04T10:00:00+03:00")
    r_500 = client.patch(
        f"/appointments/{appt1['id']}/cancel",
        json={"reason": "a" * 500},
    )
    assert r_500.status_code == 200
    assert r_500.json()["cancellation_reason"] == "a" * 500

    appt2 = _book(client, "2027-01-04T10:30:00+03:00")
    r_501 = client.patch(
        f"/appointments/{appt2['id']}/cancel",
        json={"reason": "a" * 501},
    )
    assert r_501.status_code == 422

    r_500_padded = client.patch(
        f"/appointments/{appt2['id']}/cancel",
        json={"reason": "   " + ("b" * 500) + "   "},
    )
    assert r_500_padded.status_code == 422

    r_padded_within_limit = client.patch(
        f"/appointments/{appt2['id']}/cancel",
        json={"reason": "  " + ("b" * 496) + "  "},
    )
    assert r_padded_within_limit.status_code == 200
    assert r_padded_within_limit.json()["cancellation_reason"] == "b" * 496


def test_cancel_unknown_appointment_returns_404(client: TestClient) -> None:
    resp = client.patch(
        f"/appointments/{uuid.uuid4()}/cancel",
        json={"reason": "No longer needed"},
    )
    assert resp.status_code == 404


def test_repeat_cancel_returns_409_and_keeps_first_reason(
    client: TestClient,
    db_session: Session,
) -> None:
    appt = _book(client)
    r1 = client.patch(
        f"/appointments/{appt['id']}/cancel",
        json={"reason": "First reason"},
    )
    assert r1.status_code == 200
    first_cancelled_at = r1.json()["cancelled_at"]

    r2 = client.patch(
        f"/appointments/{appt['id']}/cancel",
        json={"reason": "Second reason"},
    )
    assert r2.status_code == 409

    # Re-query PostgreSQL directly to verify the row was not overwritten
    db_session.expire_all()
    row = db_session.get(Appointment, uuid.UUID(appt["id"]))
    assert row is not None
    assert row.status == "cancelled"
    assert row.cancellation_reason == "First reason"
    assert row.cancelled_at is not None
    assert row.cancelled_at.astimezone(NAIROBI_TZ) == datetime.fromisoformat(first_cancelled_at)

    # Verify via patient appointment history endpoint as well
    history = client.get(f"/patients/{PATIENT_1_ID}/appointments/history")
    assert history.status_code == 200
    items = history.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == appt["id"]
    assert items[0]["cancellation_reason"] == "First reason"
    assert items[0]["cancelled_at"] == first_cancelled_at


def test_cancel_started_or_past_appointment_returns_409(
    client: TestClient,
    db_session: Session,
    test_session_factory,
) -> None:
    appt = _book(client, "2027-01-04T10:00:00+03:00")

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

    # Exactly at start_time (10:00) -> 409, row stays booked
    with _client_at(datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ)) as c_at_start:
        r_start = c_at_start.patch(
            f"/appointments/{appt['id']}/cancel",
            json={"reason": "Too late"},
        )
    assert r_start.status_code == 409

    # After start_time (10:15) -> 409, row stays booked
    with _client_at(datetime(2027, 1, 4, 10, 15, tzinfo=NAIROBI_TZ)) as c_after:
        r_after = c_after.patch(
            f"/appointments/{appt['id']}/cancel",
            json={"reason": "Already passed"},
        )
    assert r_after.status_code == 409

    db_session.expire_all()
    row = db_session.get(Appointment, uuid.UUID(appt["id"]))
    assert row is not None
    assert row.status == "booked"
    assert row.cancellation_reason is None
    assert row.cancelled_at is None

    # 1 minute before start_time (09:59) -> 200
    with _client_at(datetime(2027, 1, 4, 9, 59, tzinfo=NAIROBI_TZ)) as c_before:
        r_before = c_before.patch(
            f"/appointments/{appt['id']}/cancel",
            json={"reason": "Last-minute emergency"},
        )
    assert r_before.status_code == 200
    assert r_before.json()["status"] == "cancelled"


def test_cancelled_slot_can_be_rebooked(client: TestClient) -> None:
    appt = _book(client, "2027-01-04T11:00:00+03:00")
    assert (
        client.patch(
            f"/appointments/{appt['id']}/cancel",
            json={"reason": "Freeing slot"},
        ).status_code
        == 200
    )

    rebook = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_2_ID),
            "start_time": "2027-01-04T11:00:00+03:00",
        },
    )
    assert rebook.status_code == 201
    assert rebook.json()["patient_id"] == str(PATIENT_2_ID)
