import uuid
from datetime import date, datetime

from fastapi.testclient import TestClient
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
from app.services.schedule import add_time_off, set_schedule_override
from tests.conftest import FROZEN_NOW


def test_availability_excludes_under_notice_booked_and_time_off(
    client: TestClient,
    db_session: Session,
) -> None:
    # Frozen now = Monday 2027-01-04 08:00+03:00 -> notice cutoff is 09:00+03:00
    # Dr. B works 08:00-16:00 on Monday -> 08:00 and 08:30 excluded by notice
    resp = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "2027-01-04"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["timezone"] == "Africa/Nairobi"
    starts = [s["start_time"] for s in body["slots"]]
    assert "2027-01-04T08:00:00+03:00" not in starts
    assert "2027-01-04T08:30:00+03:00" not in starts
    assert starts[0] == "2027-01-04T09:00:00+03:00"
    assert starts[-1] == "2027-01-04T15:30:00+03:00"
    assert len(starts) == 14

    # Book 10:00 -> disappears from availability
    book_resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
    )
    assert book_resp.status_code == 201
    appt_id = book_resp.json()["id"]

    resp_after_book = client.get(
        f"/doctors/{DOCTOR_B_ID}/availability",
        params={"date": "2027-01-04"},
    )
    starts_after_book = [s["start_time"] for s in resp_after_book.json()["slots"]]
    assert "2027-01-04T10:00:00+03:00" not in starts_after_book

    # Cancel 10:00 -> reappears immediately
    cancel_resp = client.patch(
        f"/appointments/{appt_id}/cancel",
        json={"reason": "Patient rescheduled"},
    )
    assert cancel_resp.status_code == 200
    resp_after_cancel = client.get(
        f"/doctors/{DOCTOR_B_ID}/availability",
        params={"date": "2027-01-04"},
    )
    starts_after_cancel = [s["start_time"] for s in resp_after_cancel.json()["slots"]]
    assert "2027-01-04T10:00:00+03:00" in starts_after_cancel

    # Add time off for Dr. B on Wednesday 2027-01-06 (Dr. E also covers 08:00-16:00)
    add_time_off(
        db_session,
        doctor_id=DOCTOR_B_ID,
        start_time=datetime(2027, 1, 6, 11, 0, tzinfo=NAIROBI_TZ),
        end_time=datetime(2027, 1, 6, 12, 0, tzinfo=NAIROBI_TZ),
        reason="Department meeting",
        now=FROZEN_NOW,
    )
    resp_wed = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "2027-01-06"})
    wed_starts = [s["start_time"] for s in resp_wed.json()["slots"]]
    assert "2027-01-06T11:00:00+03:00" not in wed_starts
    assert "2027-01-06T11:30:00+03:00" not in wed_starts
    assert "2027-01-06T12:00:00+03:00" in wed_starts


def test_availability_respects_overrides_null_day_off_and_split_shifts(
    client: TestClient,
    db_session: Session,
) -> None:
    # Wednesday 2027-01-06: Dr. B and Dr. E both work 08:00-16:00
    # Give Dr. B a NULL day-off override
    set_schedule_override(db_session, DOCTOR_B_ID, date(2027, 1, 6), [])
    resp_off = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "2027-01-06"})
    assert resp_off.status_code == 200
    assert resp_off.json()["slots"] == []

    # Give Dr. B a split shift override: 08:00-12:00 and 13:00-15:00
    set_schedule_override(db_session, DOCTOR_B_ID, date(2027, 1, 6), [(480, 720), (780, 900)])
    resp_split = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "2027-01-06"})
    assert resp_split.status_code == 200
    starts = [s["start_time"] for s in resp_split.json()["slots"]]
    assert "2027-01-06T11:30:00+03:00" in starts
    assert "2027-01-06T12:00:00+03:00" not in starts
    assert "2027-01-06T12:30:00+03:00" not in starts
    assert "2027-01-06T13:00:00+03:00" in starts
    assert "2027-01-06T14:30:00+03:00" in starts
    assert "2027-01-06T15:00:00+03:00" not in starts


def test_availability_nairobi_midnight_bounds(client: TestClient) -> None:
    # Book Dr. A at 2027-01-05 00:00+03:00 (which is 2027-01-04 21:00Z in UTC)
    # Book Dr. D at 2027-01-04 23:30+03:00
    r1 = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_A_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-05T00:00:00+03:00",
        },
    )
    assert r1.status_code == 201
    r2 = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_D_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T23:30:00+03:00",
        },
    )
    assert r2.status_code == 201

    # On 2027-01-05, Dr. A's 00:00 slot must be excluded while 00:30 remains open
    resp_a = client.get(f"/doctors/{DOCTOR_A_ID}/availability", params={"date": "2027-01-05"})
    starts_a = [s["start_time"] for s in resp_a.json()["slots"]]
    assert "2027-01-05T00:00:00+03:00" not in starts_a
    assert starts_a[0] == "2027-01-05T00:30:00+03:00"

    # On 2027-01-04, Dr. D's 23:30 slot must be excluded while 23:00 remains open
    resp_d = client.get(f"/doctors/{DOCTOR_D_ID}/availability", params={"date": "2027-01-04"})
    starts_d = [s["start_time"] for s in resp_d.json()["slots"]]
    assert "2027-01-04T23:30:00+03:00" not in starts_d
    assert starts_d[-1] == "2027-01-04T23:00:00+03:00"


def test_availability_booked_slot_is_scoped_to_that_doctor(client: TestClient) -> None:
    # Wednesday 2027-01-06: Dr. B and Dr. E both work 08:00-16:00.
    booked = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-06T10:00:00+03:00",
        },
    )
    assert booked.status_code == 201

    other = client.get(f"/doctors/{DOCTOR_E_ID}/availability", params={"date": "2027-01-06"})
    assert other.status_code == 200
    other_starts = [s["start_time"] for s in other.json()["slots"]]
    assert "2027-01-06T10:00:00+03:00" in other_starts

    booked_doctor = client.get(
        f"/doctors/{DOCTOR_B_ID}/availability",
        params={"date": "2027-01-06"},
    )
    booked_starts = [s["start_time"] for s in booked_doctor.json()["slots"]]
    assert "2027-01-06T10:00:00+03:00" not in booked_starts

    # The other doctor can still take that same clock time.
    still_free = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_E_ID),
            "patient_id": str(PATIENT_2_ID),
            "start_time": "2027-01-06T10:00:00+03:00",
        },
    )
    assert still_free.status_code == 201


def test_availability_past_date_invalid_date_unknown_doctor_and_holidays(
    client: TestClient,
) -> None:
    # Past date returns empty slots
    resp_past = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "2027-01-03"})
    assert resp_past.status_code == 200
    assert resp_past.json()["slots"] == []

    # Invalid date format and date.max overflow return 422
    bad_date = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "not-a-date"})
    assert bad_date.status_code == 422
    max_date = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "9999-12-31"})
    assert max_date.status_code == 422

    # Unknown doctor returns 404
    assert (
        client.get(
            f"/doctors/{uuid.uuid4()}/availability",
            params={"date": "2027-01-05"},
        ).status_code
        == 404
    )

    # Kenyan public holiday (Madaraka Day: 2027-06-01, Tuesday) does NOT close the clinic
    resp_holiday = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": "2027-06-01"})
    assert resp_holiday.status_code == 200
    assert len(resp_holiday.json()["slots"]) == 16
