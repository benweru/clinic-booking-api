import json
import logging
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.logging import REQUEST_LOGGER_NAME
from app.main import create_app


def test_request_id_echoed_generated_and_sanitized(client: TestClient) -> None:
    # Valid incoming X-Request-ID is echoed back
    echoed = client.get("/health", headers={"X-Request-ID": "req-abc_123.45"})
    assert echoed.status_code == 200
    assert echoed.headers.get("X-Request-ID") == "req-abc_123.45"

    # Missing X-Request-ID generates a valid UUID
    generated = client.get("/health")
    assert generated.status_code == 200
    gen_id = generated.headers.get("X-Request-ID")
    assert gen_id is not None
    uuid.UUID(gen_id)

    # Invalid X-Request-ID (spaces or >128 chars) is replaced with a fresh UUID
    for bad in ("invalid id with spaces", "a" * 129, "bad/slash"):
        sanitized = client.get("/health", headers={"X-Request-ID": bad})
        assert sanitized.status_code == 200
        new_id = sanitized.headers.get("X-Request-ID")
        assert new_id is not None and new_id != bad
        uuid.UUID(new_id)


def test_request_id_present_on_404_422_and_unhandled_500(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    r_404 = client.get(
        f"/doctors/{uuid.uuid4()}/availability?date=2027-01-04",
        headers={"X-Request-ID": "trace-404"},
    )
    assert r_404.status_code == 404
    assert r_404.headers.get("X-Request-ID") == "trace-404"

    r_422 = client.get(
        "/clinic/holidays?year=9999",
        headers={"X-Request-ID": "trace-422"},
    )
    assert r_422.status_code == 422
    assert r_422.headers.get("X-Request-ID") == "trace-422"

    # Unhandled 500 still gets X-Request-ID and emits exactly 1 JSON log line
    # without leaking exception details or re-raising to TestClient(app)
    app = create_app()

    @app.get("/_test_boom")
    def _boom() -> dict[str, str]:
        raise RuntimeError("secret-sql-bind-param@example.com")

    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger=REQUEST_LOGGER_NAME),
        TestClient(app) as local_client,
    ):
        r_500 = local_client.get("/_test_boom", headers={"X-Request-ID": "trace-500"})

    assert r_500.status_code == 500
    assert r_500.json() == {"detail": "Internal server error"}
    assert r_500.headers.get("X-Request-ID") == "trace-500"

    request_records = [r for r in caplog.records if r.name == REQUEST_LOGGER_NAME]
    assert len(request_records) == 1
    raw_500_msg = request_records[0].getMessage()
    assert "secret-sql-bind-param@example.com" not in raw_500_msg
    entry = json.loads(raw_500_msg)
    assert entry["request_id"] == "trace-500"
    assert entry["status_code"] == 500
    assert entry["level"] == "ERROR"
    assert entry["error_type"] == "RuntimeError"
    assert entry["path"] == "/_test_boom"


def test_structured_json_logging_emits_one_line_without_query_or_secrets(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger=REQUEST_LOGGER_NAME):
        resp = client.get(
            "/clinic/holidays?year=2027&secret=should_not_appear",
            headers={
                "X-Request-ID": "log-check-1",
                "Idempotency-Key": "super-secret-idem-key",
            },
        )
    assert resp.status_code == 200

    request_records = [r for r in caplog.records if r.name == REQUEST_LOGGER_NAME]
    assert len(request_records) == 1
    raw_msg = request_records[0].getMessage()
    assert "\n" not in raw_msg
    assert "should_not_appear" not in raw_msg
    assert "super-secret-idem-key" not in raw_msg

    entry = json.loads(raw_msg)
    assert entry["level"] == "INFO"
    assert entry["request_id"] == "log-check-1"
    assert entry["method"] == "GET"
    assert entry["path"] == "/clinic/holidays"
    assert entry["status_code"] == 200
    assert isinstance(entry["duration_ms"], (int, float))
    assert "timestamp" in entry
