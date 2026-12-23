import uuid
from datetime import datetime

from fastapi.testclient import TestClient

from app.api.deps import get_db, get_now
from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID
from app.main import create_app


def test_get_appointment_200_404_422(client: TestClient, test_session_factory) -> None:
    created = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
    )
    assert created.status_code == 201
    appt = created.json()

    # 200 for active booked appointment
    r_booked = client.get(f"/appointments/{appt['id']}")
    assert r_booked.status_code == 200
    assert r_booked.json() == appt

    # 200 for past appointment
    app = create_app()

    def _get_db():
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_now] = lambda: datetime(2027, 1, 5, 12, 0, tzinfo=NAIROBI_TZ)
    with TestClient(app) as c_future:
        r_past = c_future.get(f"/appointments/{appt['id']}")
    assert r_past.status_code == 200
    assert r_past.json()["id"] == appt["id"]
    assert r_past.json()["status"] == "booked"

    # 200 for cancelled appointment (retaining reason & timestamp)
    r_cancel = client.patch(
        f"/appointments/{appt['id']}/cancel",
        json={"reason": "Patient request"},
    )
    assert r_cancel.status_code == 200
    r_cancelled = client.get(f"/appointments/{appt['id']}")
    assert r_cancelled.status_code == 200
    assert r_cancelled.json()["status"] == "cancelled"
    assert r_cancelled.json()["cancellation_reason"] == "Patient request"
    assert r_cancelled.json()["cancelled_at"] is not None

    # 404 for unknown UUID
    r_missing = client.get(f"/appointments/{uuid.uuid4()}")
    assert r_missing.status_code == 404
    assert r_missing.json() == {"detail": "Appointment not found"}

    # 422 for invalid UUID
    r_invalid = client.get("/appointments/not-a-uuid")
    assert r_invalid.status_code == 422
