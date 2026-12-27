"""Regressions for bugs and OpenAPI gaps found by fuzzing the API with Schemathesis."""

import pytest
from fastapi.testclient import TestClient

from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID

JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("NaN", id="nan"),
        pytest.param("-Infinity", id="infinity"),
        pytest.param('"\\ud800"', id="lone-surrogate"),
        pytest.param("[" * 5000 + "]" * 5000, id="deeply-nested"),
    ],
)
def test_unserializable_input_is_422_not_500(client: TestClient, name: str) -> None:
    body = f'{{"name": {name}, "email": "a@example.com", "phone": "1"}}'
    resp = client.post("/patients", content=body, headers=JSON)
    assert resp.status_code == 422
    [error] = resp.json()["detail"]
    assert error["loc"] == ["body", "name"]
    assert "input" not in error


def test_ordinary_validation_errors_still_echo_the_input(client: TestClient) -> None:
    resp = client.post("/patients", json={"name": 5, "email": "a@example.com", "phone": "1"})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["input"] == 5


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/patients", '{"name": "A", "email": "a@example.com", "phone": "\\udfff"}'),
        ("POST", "/patients", '{"name": "A", "email": "\\ud800@example.com", "phone": "1"}'),
        ("PATCH", f"/appointments/{DOCTOR_B_ID}/cancel", '{"reason": "\\ud800"}'),
        (
            "POST",
            f"/doctors/{DOCTOR_B_ID}/time-off",
            '{"start_time": "2027-01-10T09:00:00+03:00", '
            '"end_time": "2027-01-10T10:00:00+03:00", "reason": "\\ud800"}',
        ),
    ],
    ids=["phone", "email", "cancel-reason", "time-off-reason"],
)
def test_text_postgres_cannot_store_is_422(
    client: TestClient, method: str, path: str, body: str
) -> None:
    resp = client.request(method, path, content=body, headers=JSON)
    assert resp.status_code == 422
    assert "valid Unicode" in resp.json()["detail"][0]["msg"]


@pytest.mark.parametrize("value", ["0", "86400", "-86400", "2027-01-05T00:00:00", "20270105"])
def test_availability_rejects_dates_not_in_documented_format(
    client: TestClient, value: str
) -> None:
    resp = client.get(f"/doctors/{DOCTOR_B_ID}/availability", params={"date": value})
    assert resp.status_code == 422
    assert "YYYY-MM-DD" in resp.json()["detail"][0]["msg"]


def test_padded_text_within_max_length_is_trimmed_and_accepted(client: TestClient) -> None:
    resp = client.post(
        "/patients",
        json={"name": "  " + "x" * 196 + "  ", "email": " A@Example.com ", "phone": " 1 "},
    )
    assert resp.status_code == 201
    assert resp.json()["name"] == "x" * 196


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        (
            {"name": " " * 10 + "x" * 200, "email": "a@example.com", "phone": "1"},
            "name",
        ),
        (
            {"name": "A", "email": " a@example.com" + "x" * 250, "phone": "1"},
            "email",
        ),
        (
            {"name": "A", "email": "a@example.com", "phone": " " + "1" * 50},
            "phone",
        ),
    ],
    ids=["name", "email", "phone"],
)
def test_padded_patient_text_over_max_length_is_rejected(
    client: TestClient, payload: dict[str, str], field: str
) -> None:
    resp = client.post("/patients", json=payload)
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", field]


def test_padded_cancel_reason_over_max_length_is_rejected(client: TestClient) -> None:
    booked = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
    )
    assert booked.status_code == 201
    resp = client.patch(
        f"/appointments/{booked.json()['id']}/cancel",
        json={"reason": "   " + ("b" * 500) + "   "},
    )
    assert resp.status_code == 422


def test_padded_time_off_reason_over_max_length_is_rejected(client: TestClient) -> None:
    resp = client.post(
        f"/doctors/{DOCTOR_B_ID}/time-off",
        json={
            "start_time": "2027-01-10T09:00:00+03:00",
            "end_time": "2027-01-10T10:00:00+03:00",
            "reason": "   " + ("b" * 500) + "   ",
        },
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("method", "path", "statuses"),
    [
        ("get", "/version", {"200"}),
        ("get", "/health/ready", {"200", "503"}),
        ("get", "/clinic/holidays", {"200", "422"}),
        ("get", "/doctors/{doctor_id}/availability", {"200", "404", "422"}),
        ("post", "/doctors/{doctor_id}/time-off", {"201", "400", "404", "409", "422"}),
        ("post", "/patients", {"201", "400", "409", "422"}),
        ("get", "/patients/{patient_id}/appointments", {"200", "404", "422"}),
        ("get", "/patients/{patient_id}/appointments/history", {"200", "404", "422"}),
        ("post", "/appointments", {"201", "400", "404", "409", "422"}),
        ("get", "/appointments/{appointment_id}", {"200", "404", "422"}),
        ("patch", "/appointments/{appointment_id}/cancel", {"200", "400", "404", "409", "422"}),
        (
            "patch",
            "/appointments/{appointment_id}/reschedule",
            {"200", "400", "404", "409", "422"},
        ),
    ],
)
def test_openapi_documents_every_status_the_endpoint_returns(
    client: TestClient, method: str, path: str, statuses: set[str]
) -> None:
    operation = client.get("/openapi.json").json()["paths"][path][method]
    assert set(operation["responses"]) == statuses


def test_rule_violation_body_matches_documented_schema(client: TestClient) -> None:
    resp = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-05T10:15:00+03:00",
        },
    )
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)

    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    documented = schemas["RuleViolationResponse"]["properties"]["detail"]["anyOf"]
    assert {option["type"] for option in documented} == {"string", "array"}


def test_undecodable_body_is_400(client: TestClient) -> None:
    resp = client.post("/patients", content=b"\xff", headers=JSON)
    assert resp.status_code == 400
    assert resp.json() == {"detail": "There was an error parsing the body"}
