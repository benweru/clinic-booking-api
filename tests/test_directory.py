from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.seed import DOCTOR_C_ID
from app.models.patient import Patient


def test_list_doctors_returns_ordered_roster_with_24_00_end_time(client: TestClient) -> None:
    resp = client.get("/doctors")
    assert resp.status_code == 200
    doctors = resp.json()
    assert len(doctors) == 5

    names = [d["name"] for d in doctors]
    assert names == sorted(names)

    dr_c = next(d for d in doctors if d["id"] == str(DOCTOR_C_ID))
    assert len(dr_c["working_hours"]) == 5
    # Verify (weekday, start_time) ordering and "24:00" formatting
    weekdays = [wh["weekday"] for wh in dr_c["working_hours"]]
    assert weekdays == sorted(weekdays)
    assert all(
        wh["start_time"] == "16:00" and wh["end_time"] == "24:00" for wh in dr_c["working_hours"]
    )
    assert dr_c["working_hours"][0]["weekday_name"] == "Wednesday"


def test_create_patient_success_and_case_insensitive_duplicate_409(client: TestClient) -> None:
    resp = client.post(
        "/patients",
        json={
            "name": "  Amani Wambui  ",
            "email": "  Amani.Wambui@Example.COM ",
            "phone": " +254700123456 ",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "Amani Wambui"
    assert body["email"] == "amani.wambui@example.com"
    assert body["phone"] == "+254700123456"
    assert body["created_at"].endswith("+03:00")

    dup = client.post(
        "/patients",
        json={
            "name": "Amani Duplicate",
            "email": "AMANI.WAMBUI@example.com",
            "phone": "+254700999999",
        },
    )
    assert dup.status_code == 409
    assert "already exists" in dup.json()["detail"].lower()


def test_create_patient_conflicts_with_legacy_mixed_case_email_row(
    client: TestClient,
    db_session: Session,
) -> None:
    db_session.add(
        Patient(
            name="Legacy Alice",
            email="Alice@Example.com",
            phone="+254700000111",
        )
    )
    db_session.commit()

    resp = client.post(
        "/patients",
        json={
            "name": "New Alice",
            "email": "alice@example.com",
            "phone": "+254700000222",
        },
    )
    assert resp.status_code == 409
    assert "already exists" in resp.json()["detail"].lower()


def test_create_patient_validation_422(client: TestClient) -> None:
    invalid_payloads = [
        {"name": "   ", "email": "a@example.com", "phone": "+254700000001"},
        {"name": "Test", "email": "not-an-email", "phone": "+254700000001"},
        {"name": "Test", "email": "a@example.com", "phone": "   "},
        {"name": "Bad\x00Name", "email": "a@example.com", "phone": "+254700000001"},
        {"name": "x" * 201, "email": "a@example.com", "phone": "+254700000001"},
        {"name": "Test", "email": f"{'a' * 250}@b.com", "phone": "+254700000001"},
        {"name": "Test", "email": "a@example.com", "phone": "1" * 51},
    ]
    for payload in invalid_payloads:
        resp = client.post("/patients", json=payload)
        assert resp.status_code == 422, f"Expected 422 for {payload}, got {resp.status_code}"


def test_list_clinic_holidays_default_filtered_empty_and_invalid(client: TestClient) -> None:
    # Default year is FROZEN_NOW.year (2027)
    default_resp = client.get("/clinic/holidays")
    assert default_resp.status_code == 200
    default_body = default_resp.json()
    assert default_body["year"] == 2027
    assert len(default_body["holidays"]) > 0
    dates = [h["date"] for h in default_body["holidays"]]
    assert dates == sorted(dates)
    assert all(d.startswith("2027-") for d in dates)

    # Filtered year 2028
    resp_2028 = client.get("/clinic/holidays?year=2028")
    assert resp_2028.status_code == 200
    body_2028 = resp_2028.json()
    assert body_2028["year"] == 2028
    assert len(body_2028["holidays"]) > 0
    assert all(h["date"].startswith("2028-") for h in body_2028["holidays"])

    # Empty year (not seeded)
    resp_empty = client.get("/clinic/holidays?year=2035")
    assert resp_empty.status_code == 200
    assert resp_empty.json() == {"year": 2035, "holidays": []}

    # Invalid years
    assert client.get("/clinic/holidays?year=0").status_code == 422
    assert client.get("/clinic/holidays?year=9999").status_code == 422
