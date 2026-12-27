import threading
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_db, get_now
from app.core.errors import RuleViolationError
from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID, PATIENT_2_ID
from app.main import create_app
from app.models.appointment import Appointment
from app.models.idempotency import IdempotencyKey
from app.schemas.common import validate_idempotency_key
from tests.conftest import FROZEN_NOW


def test_idempotency_replay_returns_identical_201_and_header(
    client: TestClient,
    db_session: Session,
) -> None:
    payload = {
        "doctor_id": str(DOCTOR_B_ID),
        "patient_id": str(PATIENT_1_ID),
        "start_time": "2027-01-04T10:00:00+03:00",
    }
    headers = {"Idempotency-Key": "retry-key-1"}

    first = client.post("/appointments", json=payload, headers=headers)
    assert first.status_code == 201
    assert "Idempotency-Replayed" not in first.headers

    second = client.post("/appointments", json=payload, headers=headers)
    assert second.status_code == 201
    assert second.headers.get("Idempotency-Replayed") == "true"
    assert second.json() == first.json()

    count = db_session.execute(select(func.count()).select_from(Appointment)).scalar_one()
    assert count == 1


def test_idempotency_equivalent_timezone_offsets_replay(client: TestClient) -> None:
    headers = {"Idempotency-Key": "tz-equiv-key"}
    first = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
        headers=headers,
    )
    assert first.status_code == 201

    # 07:00:00Z is the exact same instant as 10:00:00+03:00
    second = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T07:00:00Z",
        },
        headers=headers,
    )
    assert second.status_code == 201
    assert second.headers.get("Idempotency-Replayed") == "true"
    assert second.json()["id"] == first.json()["id"]


def test_idempotency_replays_after_cancellation_and_past_notice_window(
    test_session_factory: sessionmaker[Session],
) -> None:
    current_now = [FROZEN_NOW]
    app = create_app()

    def _override_get_db() -> Generator[Session, None, None]:
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_now] = lambda: current_now[0]

    payload = {
        "doctor_id": str(DOCTOR_B_ID),
        "patient_id": str(PATIENT_1_ID),
        "start_time": "2027-01-04T10:00:00+03:00",
    }
    headers = {"Idempotency-Key": "replay-after-cancel-and-cutoff"}

    with TestClient(app) as local_client:
        first = local_client.post("/appointments", json=payload, headers=headers)
        assert first.status_code == 201
        appt_id = first.json()["id"]

        cancel = local_client.patch(
            f"/appointments/{appt_id}/cancel",
            json={"reason": "Patient cancelled"},
        )
        assert cancel.status_code == 200

        # Advance clock past the 1-hour notice window (and past the slot itself)
        current_now[0] = datetime(2027, 1, 4, 11, 0, tzinfo=NAIROBI_TZ)

        replay = local_client.post("/appointments", json=payload, headers=headers)
        assert replay.status_code == 201
        assert replay.headers.get("Idempotency-Replayed") == "true"
        assert replay.json() == first.json()


def test_idempotency_key_reused_with_different_payload_returns_409(client: TestClient) -> None:
    headers = {"Idempotency-Key": "reused-mismatch-key"}
    first = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
        headers=headers,
    )
    assert first.status_code == 201

    second = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:30:00+03:00",
        },
        headers=headers,
    )
    assert second.status_code == 409
    assert "different request payload" in second.json()["detail"].lower()


def test_idempotency_key_not_stored_on_failed_requests(
    client: TestClient,
    db_session: Session,
) -> None:
    key = "not-stored-on-failure"
    headers = {"Idempotency-Key": key}

    # 404 unknown doctor
    r_404 = client.post(
        "/appointments",
        json={
            "doctor_id": str(uuid.uuid4()),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
        headers=headers,
    )
    assert r_404.status_code == 404
    assert db_session.get(IdempotencyKey, key) is None

    # 422 misaligned slot
    r_422 = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:10:00+03:00",
        },
        headers=headers,
    )
    assert r_422.status_code == 422
    assert db_session.get(IdempotencyKey, key) is None

    # Pre-book the slot so next attempt fails with 409
    pre = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_2_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
    )
    assert pre.status_code == 201

    r_409 = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:00:00+03:00",
        },
        headers=headers,
    )
    assert r_409.status_code == 409
    assert db_session.get(IdempotencyKey, key) is None

    # Now reuse the same key on an open slot -> 201 (not replayed)
    r_ok = client.post(
        "/appointments",
        json={
            "doctor_id": str(DOCTOR_B_ID),
            "patient_id": str(PATIENT_1_ID),
            "start_time": "2027-01-04T10:30:00+03:00",
        },
        headers=headers,
    )
    assert r_ok.status_code == 201
    assert "Idempotency-Replayed" not in r_ok.headers


def test_idempotency_key_header_validation(client: TestClient) -> None:
    payload = {
        "doctor_id": str(DOCTOR_B_ID),
        "patient_id": str(PATIENT_1_ID),
        "start_time": "2027-01-04T10:00:00+03:00",
    }

    for bad_key in ("", "   ", "k" * 256, " " + "k" * 255):
        resp = client.post("/appointments", json=payload, headers={"Idempotency-Key": bad_key})
        assert resp.status_code == 422

    with pytest.raises(RuleViolationError):
        validate_idempotency_key("bad\x00key")


def test_concurrent_identical_idempotent_retries_both_return_201(
    test_session_factory: sessionmaker[Session],
) -> None:
    barrier = threading.Barrier(2, timeout=10)
    payload = {
        "doctor_id": str(DOCTOR_B_ID),
        "patient_id": str(PATIENT_1_ID),
        "start_time": "2027-01-04T10:00:00+03:00",
    }
    headers = {"Idempotency-Key": "concurrent-identical-retry"}

    def _worker() -> tuple[int, str | None, str]:
        app = create_app()

        def _before_flush(session: Session, _flush_context, _instances) -> None:
            if any(isinstance(obj, Appointment) for obj in session.new):
                barrier.wait()

        def _override_get_db() -> Generator[Session, None, None]:
            db = test_session_factory()
            event.listen(db, "before_flush", _before_flush)
            try:
                yield db
            finally:
                event.remove(db, "before_flush", _before_flush)
                db.close()

        app.dependency_overrides[get_db] = _override_get_db
        app.dependency_overrides[get_now] = lambda: FROZEN_NOW
        with TestClient(app) as local_client:
            resp = local_client.post("/appointments", json=payload, headers=headers)
            return resp.status_code, resp.headers.get("Idempotency-Replayed"), resp.json()["id"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker)
        f2 = pool.submit(_worker)
        results = [f1.result(timeout=15), f2.result(timeout=15)]

    assert [r[0] for r in results] == [201, 201]
    assert results[0][2] == results[1][2]
    assert sorted(r[1] or "" for r in results) == ["", "true"]

    with test_session_factory() as db:
        count = db.execute(select(func.count()).select_from(Appointment)).scalar_one()
        assert count == 1


def test_concurrent_same_key_different_slots_one_201_one_409(
    test_session_factory: sessionmaker[Session],
) -> None:
    barrier = threading.Barrier(2, timeout=10)
    headers = {"Idempotency-Key": "concurrent-different-slots"}

    def _worker(slot_str: str) -> int:
        app = create_app()

        def _before_flush(session: Session, _flush_context, _instances) -> None:
            if any(isinstance(obj, IdempotencyKey) for obj in session.new):
                barrier.wait()

        def _override_get_db() -> Generator[Session, None, None]:
            db = test_session_factory()
            event.listen(db, "before_flush", _before_flush)
            try:
                yield db
            finally:
                event.remove(db, "before_flush", _before_flush)
                db.close()

        app.dependency_overrides[get_db] = _override_get_db
        app.dependency_overrides[get_now] = lambda: FROZEN_NOW
        with TestClient(app) as local_client:
            resp = local_client.post(
                "/appointments",
                json={
                    "doctor_id": str(DOCTOR_B_ID),
                    "patient_id": str(PATIENT_1_ID),
                    "start_time": slot_str,
                },
                headers=headers,
            )
            return resp.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, "2027-01-04T10:00:00+03:00")
        f2 = pool.submit(_worker, "2027-01-04T10:30:00+03:00")
        statuses = sorted([f1.result(timeout=15), f2.result(timeout=15)])

    assert statuses == [201, 409]
    with test_session_factory() as db:
        count = db.execute(select(func.count()).select_from(Appointment)).scalar_one()
        assert count == 1
