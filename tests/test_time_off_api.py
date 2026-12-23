import uuid

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.seed import DOCTOR_B_ID
from app.models.schedule import DoctorTimeOff


def test_create_time_off_201_removes_availability_slots(client: TestClient) -> None:
    # Wednesday 2027-01-06 08:00-16:00 is covered by both Dr. B and Dr. E.
    resp = client.post(
        f"/doctors/{DOCTOR_B_ID}/time-off",
        json={
            "start_time": "2027-01-06T08:00:00+03:00",
            "end_time": "2027-01-06T12:00:00+03:00",
            "reason": "  Medical conference  ",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["doctor_id"] == str(DOCTOR_B_ID)
    assert body["start_time"] == "2027-01-06T08:00:00+03:00"
    assert body["end_time"] == "2027-01-06T12:00:00+03:00"
    assert body["reason"] == "Medical conference"

    avail = client.get(f"/doctors/{DOCTOR_B_ID}/availability?date=2027-01-06")
    assert avail.status_code == 200
    slot_starts = [s["start_time"] for s in avail.json()["slots"]]
    assert "2027-01-06T08:00:00+03:00" not in slot_starts
    assert "2027-01-06T11:30:00+03:00" not in slot_starts
    assert "2027-01-06T12:00:00+03:00" in slot_starts


def test_create_time_off_409_when_clinic_would_be_unstaffed_and_rolls_back(
    client: TestClient,
    db_session: Session,
) -> None:
    # Monday 2027-01-04 08:00-16:00 has ONLY Dr. B on shift.
    resp = client.post(
        f"/doctors/{DOCTOR_B_ID}/time-off",
        json={
            "start_time": "2027-01-04T08:00:00+03:00",
            "end_time": "2027-01-04T12:00:00+03:00",
            "reason": "Day off",
        },
    )
    assert resp.status_code == 409
    assert "unstaffed" in resp.json()["detail"].lower()

    count = db_session.execute(select(func.count()).select_from(DoctorTimeOff)).scalar_one()
    assert count == 0


def test_create_time_off_validation_422_and_unknown_doctor_404(client: TestClient) -> None:
    # Naive datetime -> 422
    assert (
        client.post(
            f"/doctors/{DOCTOR_B_ID}/time-off",
            json={
                "start_time": "2027-01-06T08:00:00",
                "end_time": "2027-01-06T12:00:00+03:00",
                "reason": "Leave",
            },
        ).status_code
        == 422
    )

    # Reversed bounds -> 422
    assert (
        client.post(
            f"/doctors/{DOCTOR_B_ID}/time-off",
            json={
                "start_time": "2027-01-06T12:00:00+03:00",
                "end_time": "2027-01-06T08:00:00+03:00",
                "reason": "Leave",
            },
        ).status_code
        == 422
    )

    # Blank reason -> 422
    assert (
        client.post(
            f"/doctors/{DOCTOR_B_ID}/time-off",
            json={
                "start_time": "2027-01-06T08:00:00+03:00",
                "end_time": "2027-01-06T10:00:00+03:00",
                "reason": "   ",
            },
        ).status_code
        == 422
    )

    # Duration > 31 days -> 422
    assert (
        client.post(
            f"/doctors/{DOCTOR_B_ID}/time-off",
            json={
                "start_time": "2027-01-06T08:00:00+03:00",
                "end_time": "2027-02-07T08:00:00+03:00",
                "reason": "Extended sabbatical",
            },
        ).status_code
        == 422
    )

    # Unknown doctor -> 404
    assert (
        client.post(
            f"/doctors/{uuid.uuid4()}/time-off",
            json={
                "start_time": "2027-01-06T08:00:00+03:00",
                "end_time": "2027-01-06T10:00:00+03:00",
                "reason": "Leave",
            },
        ).status_code
        == 404
    )


def test_create_overlapping_time_off_returns_422(client: TestClient) -> None:
    first = client.post(
        f"/doctors/{DOCTOR_B_ID}/time-off",
        json={
            "start_time": "2027-01-06T08:00:00+03:00",
            "end_time": "2027-01-06T10:00:00+03:00",
            "reason": "Morning leave",
        },
    )
    assert first.status_code == 201

    overlapping = client.post(
        f"/doctors/{DOCTOR_B_ID}/time-off",
        json={
            "start_time": "2027-01-06T09:00:00+03:00",
            "end_time": "2027-01-06T11:00:00+03:00",
            "reason": "Overlapping leave",
        },
    )
    assert overlapping.status_code == 422
    assert "overlaps" in overlapping.json()["detail"].lower()
