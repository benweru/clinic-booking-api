import uuid
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID
from app.models.appointment import Appointment


def test_patient_appointments_future_booked_sorted_and_paginated(
    client: TestClient,
    db_session: Session,
) -> None:
    # Seed a past booked appointment directly in DB (must be excluded)
    past_start = datetime(2027, 1, 3, 10, 0, tzinfo=NAIROBI_TZ)
    db_session.add(
        Appointment(
            doctor_id=DOCTOR_B_ID,
            patient_id=PATIENT_1_ID,
            start_time=past_start,
            end_time=past_start + timedelta(minutes=30),
            status="booked",
        )
    )
    db_session.commit()

    # Book 3 future appointments out of order + 1 cancelled future appointment
    times = [
        "2027-01-05T14:00:00+03:00",
        "2027-01-04T10:00:00+03:00",
        "2027-01-04T12:00:00+03:00",
    ]
    for ts in times:
        r = client.post(
            "/appointments",
            json={
                "doctor_id": str(DOCTOR_B_ID),
                "patient_id": str(PATIENT_1_ID),
                "start_time": ts,
            },
        )
        assert r.status_code == 201

    cancelled = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T11:00:00+03:00",
        },
    ).json()
    assert (
        client.patch(
            f"/appointments/{cancelled['id']}/cancel",
            json={"reason": "Not needed"},
        ).status_code
        == 200
    )

    # Full list -> 3 future booked appointments sorted ASC
    resp_all = client.get(f"/patients/{PATIENT_1_ID}/appointments")
    assert resp_all.status_code == 200
    body = resp_all.json()
    assert body["total"] == 3
    assert body["limit"] == 20
    assert body["offset"] == 0
    assert [item["start_time"] for item in body["items"]] == [
        "2027-01-04T10:00:00+03:00",
        "2027-01-04T12:00:00+03:00",
        "2027-01-05T14:00:00+03:00",
    ]

    # Paginated slice
    resp_page = client.get(
        f"/patients/{PATIENT_1_ID}/appointments",
        params={"limit": 2, "offset": 1},
    )
    assert resp_page.status_code == 200
    page_body = resp_page.json()
    assert page_body["total"] == 3
    assert page_body["limit"] == 2
    assert page_body["offset"] == 1
    assert [item["start_time"] for item in page_body["items"]] == [
        "2027-01-04T12:00:00+03:00",
        "2027-01-05T14:00:00+03:00",
    ]


def test_patient_appointments_pagination_validation_and_unknown_patient(
    client: TestClient,
) -> None:
    assert (
        client.get(f"/patients/{PATIENT_1_ID}/appointments", params={"limit": 101}).status_code
        == 422
    )
    assert (
        client.get(f"/patients/{PATIENT_1_ID}/appointments", params={"limit": 0}).status_code == 422
    )
    assert (
        client.get(f"/patients/{PATIENT_1_ID}/appointments", params={"offset": -1}).status_code
        == 422
    )
    assert client.get(f"/patients/{uuid.uuid4()}/appointments").status_code == 404
