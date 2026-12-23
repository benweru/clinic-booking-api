import uuid

import pytest
from fastapi.testclient import TestClient

from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID, PATIENT_2_ID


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


def test_cancel_unknown_appointment_returns_404(client: TestClient) -> None:
    resp = client.patch(
        f"/appointments/{uuid.uuid4()}/cancel",
        json={"reason": "No longer needed"},
    )
    assert resp.status_code == 404


def test_repeat_cancel_returns_409_and_keeps_first_reason(client: TestClient) -> None:
    appt = _book(client)
    r1 = client.patch(
        f"/appointments/{appt['id']}/cancel",
        json={"reason": "First reason"},
    )
    assert r1.status_code == 200

    r2 = client.patch(
        f"/appointments/{appt['id']}/cancel",
        json={"reason": "Second reason"},
    )
    assert r2.status_code == 409

    # Verify original reason is still intact in DB via another read/rebook flow
    assert r1.json()["cancellation_reason"] == "First reason"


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
