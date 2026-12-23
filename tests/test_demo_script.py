import socket
import threading
import time
import uuid
from collections.abc import Generator
from typing import Any

import pytest
import uvicorn
from sqlalchemy.orm import Session, sessionmaker

import scripts.demo_concurrency as demo_mod
from app.api.deps import get_db
from app.main import create_app
from app.models.appointment import Appointment
from scripts.demo_concurrency import run_demo


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_demo_concurrency_script_end_to_end(
    test_session_factory: sessionmaker[Session],
) -> None:
    app = create_app()

    def _override_get_db() -> Generator[Session, None, None]:
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "Uvicorn test server failed to start"

        summary = run_demo(f"http://127.0.0.1:{port}", num_requests=5)
        assert summary["created_count"] == 1
        assert summary["conflict_count"] == 4
        assert summary["replay"]["status_code"] == 201
        assert summary["replay"]["idempotency_replayed"] == "true"
        assert summary["replay"]["matches_winner_id"] is True

        winner_id = uuid.UUID(summary["winner_appointment_id"])
        with test_session_factory() as db:
            appt = db.get(Appointment, winner_id)
            assert appt is not None
            assert appt.status == "cancelled"
            assert appt.cancellation_reason == "Concurrency demo cleanup"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_demo_concurrency_cancels_winner_on_worker_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    winner_id = str(uuid.uuid4())
    cancelled_ids: list[str] = []
    replayed_keys: list[str] = []
    lock = threading.Lock()
    post_calls = 0

    def _fake_http_json(
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
    ) -> tuple[int, dict[str, str], Any]:
        nonlocal post_calls
        if method == "GET" and url.endswith("/health"):
            return 200, {}, {"status": "ok"}
        if method == "GET" and url.endswith("/doctors"):
            return 200, {}, [{"id": "doc-1", "name": "Dr. Test"}]
        if method == "GET" and "/availability" in url:
            return 200, {}, {"slots": [{"start_time": "2027-01-05T10:00:00+03:00"}]}
        if method == "POST" and url.endswith("/patients"):
            return 201, {}, {"id": str(uuid.uuid4())}
        if method == "POST" and url.endswith("/appointments"):
            idem_key = (headers or {}).get("Idempotency-Key", "")
            with lock:
                post_calls += 1
                call_num = post_calls
            if call_num == 1:
                raise TimeoutError("simulated socket read timeout")
            if call_num == 2:
                return 201, {"x-request-id": "req-win"}, {"id": winner_id}
            if call_num == 3:
                return 409, {"x-request-id": "req-409"}, {"detail": "already booked"}
            # Reconciliation replay for the timed-out worker
            with lock:
                replayed_keys.append(idem_key)
            return 409, {"x-request-id": "req-rec"}, {"detail": "already booked"}
        if method == "PATCH" and url.endswith("/cancel"):
            appt_id = url.split("/appointments/")[1].split("/cancel")[0]
            with lock:
                cancelled_ids.append(appt_id)
            return 200, {}, {"id": appt_id, "status": "cancelled"}
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(demo_mod, "_http_json", _fake_http_json)

    with pytest.raises(RuntimeError, match="concurrent booking worker"):
        run_demo("http://example.test", num_requests=3)

    assert len(replayed_keys) == 1
    assert cancelled_ids == [winner_id]
