import base64
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Select, insert, text
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql.base import Executable
from sqlalchemy.sql.elements import ClauseElement

from app.core.pagination import decode_cursor, encode_cursor
from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, PATIENT_1_ID, PATIENT_2_ID, PATIENT_3_ID
from app.models.appointment import Appointment
from app.services.booking import _patient_history_stmt
from tests.conftest import run_alembic

SAMPLE_UUID = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class _ExplainJson(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, stmt: Select[Any]) -> None:
        self.stmt = stmt


@compiles(_ExplainJson, "postgresql")
def _compile_explain_json(element: _ExplainJson, compiler: Any, **kw: Any) -> str:
    return "EXPLAIN (FORMAT JSON) " + compiler.process(element.stmt, **kw)


def _seed_appointment(
    db: Session,
    *,
    patient_id: uuid.UUID = PATIENT_1_ID,
    doctor_id: uuid.UUID = DOCTOR_B_ID,
    start_time: datetime,
    status: str = "booked",
    reason: str | None = None,
    appt_id: uuid.UUID | None = None,
) -> Appointment:
    appt = Appointment(
        id=appt_id or uuid.uuid4(),
        doctor_id=doctor_id,
        patient_id=patient_id,
        start_time=start_time,
        end_time=start_time + timedelta(minutes=30),
        status=status,
        cancellation_reason=(reason or "Cancelled") if status == "cancelled" else None,
        cancelled_at=datetime(2027, 1, 4, 8, 30, tzinfo=NAIROBI_TZ)
        if status == "cancelled"
        else None,
    )
    db.add(appt)
    return appt


def test_history_unknown_patient_returns_404(client: TestClient) -> None:
    missing_id = uuid.uuid4()
    resp = client.get(f"/patients/{missing_id}/appointments/history")
    assert resp.status_code == 404

    # 404 takes precedence over malformed cursor validation
    resp_bad_cursor = client.get(
        f"/patients/{missing_id}/appointments/history",
        params={"cursor": "not!valid"},
    )
    assert resp_bad_cursor.status_code == 404


def test_history_empty_returns_default_envelope(client: TestClient) -> None:
    resp = client.get(f"/patients/{PATIENT_1_ID}/appointments/history")
    assert resp.status_code == 200
    assert resp.json() == {
        "items": [],
        "limit": 20,
        "has_more": False,
        "next_cursor": None,
    }


def test_history_returns_past_upcoming_and_cancelled_in_desc_order(
    client: TestClient,
    db_session: Session,
) -> None:
    past_booked = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 2, 10, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    past_cancelled = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 3, 10, 0, tzinfo=NAIROBI_TZ),
        status="cancelled",
        reason="Missed visit",
    )
    future_booked = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 5, 11, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    future_cancelled = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 6, 12, 0, tzinfo=NAIROBI_TZ),
        status="cancelled",
        reason="Rescheduled elsewhere",
    )
    # Other patient's appointment must be excluded
    _seed_appointment(
        db_session,
        patient_id=PATIENT_2_ID,
        start_time=datetime(2027, 1, 7, 12, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    db_session.commit()

    resp = client.get(f"/patients/{PATIENT_1_ID}/appointments/history")
    assert resp.status_code == 200
    body = resp.json()
    assert body["has_more"] is False
    assert body["next_cursor"] is None
    assert [item["id"] for item in body["items"]] == [
        str(future_cancelled.id),
        str(future_booked.id),
        str(past_cancelled.id),
        str(past_booked.id),
    ]


def test_history_walks_pages_with_tied_start_times(
    client: TestClient,
    db_session: Session,
) -> None:
    tied_start = datetime(2027, 1, 5, 10, 0, tzinfo=NAIROBI_TZ)
    ids = sorted(uuid.uuid4() for _ in range(4))
    # 3 cancelled + 1 booked at the exact same start_time
    _seed_appointment(
        db_session,
        start_time=tied_start,
        status="cancelled",
        reason="Cancel 1",
        appt_id=ids[0],
    )
    _seed_appointment(
        db_session,
        start_time=tied_start,
        status="cancelled",
        reason="Cancel 2",
        appt_id=ids[1],
    )
    _seed_appointment(
        db_session,
        start_time=tied_start,
        status="booked",
        appt_id=ids[2],
    )
    _seed_appointment(
        db_session,
        start_time=tied_start,
        status="cancelled",
        reason="Cancel 3",
        appt_id=ids[3],
    )
    db_session.commit()

    expected_desc = [str(uid) for uid in reversed(ids)]

    page1 = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"limit": 2},
    )
    assert page1.status_code == 200
    body1 = page1.json()
    assert body1["limit"] == 2
    assert body1["has_more"] is True
    assert body1["next_cursor"] is not None
    assert [item["id"] for item in body1["items"]] == expected_desc[:2]

    page2 = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"limit": 2, "cursor": body1["next_cursor"]},
    )
    assert page2.status_code == 200
    body2 = page2.json()
    assert body2["limit"] == 2
    assert body2["has_more"] is False
    assert body2["next_cursor"] is None
    assert [item["id"] for item in body2["items"]] == expected_desc[2:]

    collected = [item["id"] for item in body1["items"] + body2["items"]]
    assert collected == expected_desc
    assert len(set(collected)) == 4


def test_history_exact_limit_has_no_next_cursor(
    client: TestClient,
    db_session: Session,
) -> None:
    _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 5, 10, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 5, 11, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    db_session.commit()

    resp = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"limit": 2},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["items"]) == 2
    assert body["has_more"] is False
    assert body["next_cursor"] is None


def test_history_status_filter_across_pages(
    client: TestClient,
    db_session: Session,
) -> None:
    booked_1 = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 3, 10, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    cancelled_1 = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ),
        status="cancelled",
    )
    booked_2 = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 5, 10, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    cancelled_2 = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ),
        status="cancelled",
    )
    booked_3 = _seed_appointment(
        db_session,
        start_time=datetime(2027, 1, 7, 10, 0, tzinfo=NAIROBI_TZ),
        status="booked",
    )
    db_session.commit()

    # Walk booked pages (limit=2 -> 2 items then 1 item)
    b1 = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"status": "booked", "limit": 2},
    ).json()
    assert b1["has_more"] is True
    assert [i["id"] for i in b1["items"]] == [str(booked_3.id), str(booked_2.id)]

    b2 = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"status": "booked", "limit": 2, "cursor": b1["next_cursor"]},
    ).json()
    assert b2["has_more"] is False
    assert b2["next_cursor"] is None
    assert [i["id"] for i in b2["items"]] == [str(booked_1.id)]

    # Walk cancelled pages (limit=1 -> 1 item then 1 item)
    c1 = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"status": "cancelled", "limit": 1},
    ).json()
    assert c1["has_more"] is True
    assert [i["id"] for i in c1["items"]] == [str(cancelled_2.id)]

    c2 = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"status": "cancelled", "limit": 1, "cursor": c1["next_cursor"]},
    ).json()
    assert c2["has_more"] is False
    assert c2["next_cursor"] is None
    assert [i["id"] for i in c2["items"]] == [str(cancelled_1.id)]


def test_history_invalid_status_returns_422(client: TestClient) -> None:
    resp = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"status": "completed"},
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "",
        "not!valid",
        "café",
        "abcde",
        _b64(b"\xff\xfe\xfd"),
        _b64(b"not-json"),
        _b64(b'["a","b"]'),
        _b64(b'{"s":"2027-01-04T07:00:00+00:00"}'),
        _b64(f'{{"s":"2027-01-04T07:00:00+00:00","i":"{SAMPLE_UUID}","x":1}}'.encode()),
        _b64(f'{{"s":123,"i":"{SAMPLE_UUID}"}}'.encode()),
        _b64(f'{{"s":"2027-01-04T07:00:00","i":"{SAMPLE_UUID}"}}'.encode()),
        _b64(f'{{"s":"2027-01-04T07:00:00Z","i":"{SAMPLE_UUID}"}}'.encode()),
        _b64(f'{{"s":"2027-01-04T07:00:00.1234567+00:00","i":"{SAMPLE_UUID}"}}'.encode()),
        _b64(f'{{"s":"9999-12-31T23:59:59-05:00","i":"{SAMPLE_UUID}"}}'.encode()),
        _b64(b'{"s":"2027-01-04T07:00:00+00:00","i":"not-a-uuid"}'),
        _b64(f'{{"s":"2027-01-04T07:00:00+00:00","i":"{str(SAMPLE_UUID).upper()}"}}'.encode()),
        encode_cursor(datetime(2027, 1, 4, 7, 0, tzinfo=UTC), SAMPLE_UUID) + "==",
        _b64(
            f'{{"s":"2027-01-04T06:00:00+00:00","s":"2027-01-04T07:00:00+00:00","i":"{SAMPLE_UUID}"}}'.encode()
        ),
        "a" * 257,
    ],
)
def test_history_invalid_cursor_returns_422(client: TestClient, bad_cursor: str) -> None:
    resp = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"cursor": bad_cursor},
    )
    assert resp.status_code == 422
    assert resp.json() == {"detail": "Invalid cursor."}


@pytest.mark.parametrize("bad_limit", [0, 101])
def test_history_limit_bounds_return_422(client: TestClient, bad_limit: int) -> None:
    resp = client.get(
        f"/patients/{PATIENT_1_ID}/appointments/history",
        params={"limit": bad_limit},
    )
    assert resp.status_code == 422


def test_cursor_round_trip_preserves_microseconds() -> None:
    ts = datetime(2027, 1, 4, 10, 30, 15, 123456, tzinfo=NAIROBI_TZ)
    uid = uuid.uuid4()
    encoded = encode_cursor(ts, uid)
    decoded_ts, decoded_uid = decode_cursor(encoded)
    assert decoded_ts == ts.astimezone(UTC)
    assert decoded_ts.microsecond == 123456
    assert decoded_uid == uid


def _walk_plan_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = [node]
    for child in node.get("Plans", []):
        nodes.extend(_walk_plan_nodes(child))
    return nodes


def test_history_explain_uses_composite_index(db_session: Session) -> None:
    base_start = datetime(2027, 1, 5, 8, 0, tzinfo=NAIROBI_TZ)
    cancelled_at = datetime(2027, 1, 4, 8, 30, tzinfo=NAIROBI_TZ)
    patient_cycle = [PATIENT_1_ID, PATIENT_2_ID, PATIENT_3_ID]
    rows_to_insert: list[dict[str, Any]] = []
    patient1_anchors: list[tuple[datetime, uuid.UUID]] = []

    for idx in range(600):
        pid = patient_cycle[idx % len(patient_cycle)]
        start = base_start + timedelta(minutes=30 * idx)
        appt_id = uuid.uuid4()
        rows_to_insert.append(
            {
                "id": appt_id,
                "doctor_id": DOCTOR_B_ID,
                "patient_id": pid,
                "start_time": start,
                "end_time": start + timedelta(minutes=30),
                "status": "cancelled",
                "cancellation_reason": f"History row {idx}",
                "cancelled_at": cancelled_at,
            }
        )
        if pid == PATIENT_1_ID:
            patient1_anchors.append((start, appt_id))
    db_session.execute(insert(Appointment), rows_to_insert)
    db_session.commit()
    db_session.execute(text("ANALYZE appointments"))
    db_session.commit()

    # Verify under default PostgreSQL planner settings (no enable_* overrides)
    page1_stmt = _patient_history_stmt(patient_id=PATIENT_1_ID, limit=20)
    plan1 = db_session.execute(_ExplainJson(page1_stmt)).scalar_one()
    nodes1 = _walk_plan_nodes(plan1[0]["Plan"])
    assert all(n.get("Node Type") != "Sort" for n in nodes1)
    idx_nodes1 = [
        n
        for n in nodes1
        if n.get("Node Type") in {"Index Scan", "Index Only Scan"}
        and n.get("Index Name") == "ix_appointments_patient_start_id"
    ]
    assert idx_nodes1

    cursor_start, cursor_id = patient1_anchors[-20]
    page2_stmt = _patient_history_stmt(
        patient_id=PATIENT_1_ID,
        limit=20,
        cursor_pos=(cursor_start, cursor_id),
    )
    plan2 = db_session.execute(_ExplainJson(page2_stmt)).scalar_one()
    nodes2 = _walk_plan_nodes(plan2[0]["Plan"])
    assert all(n.get("Node Type") != "Sort" for n in nodes2)
    idx_nodes2 = [
        n
        for n in nodes2
        if n.get("Node Type") in {"Index Scan", "Index Only Scan"}
        and n.get("Index Name") == "ix_appointments_patient_start_id"
    ]
    assert idx_nodes2
    index_cond = idx_nodes2[0].get("Index Cond", "")
    assert "start_time" in index_cond
    assert "id" in index_cond


def test_history_index_migration_round_trip(test_db_url: str, db_session: Session) -> None:
    index_query = text(
        "SELECT indexdef FROM pg_indexes "
        "WHERE tablename = 'appointments' AND indexname = 'ix_appointments_patient_start_id'"
    )
    indexdef = db_session.execute(index_query).scalar_one_or_none()
    assert indexdef is not None
    assert "(patient_id, start_time DESC, id DESC)" in indexdef
    db_session.rollback()

    try:
        run_alembic("downgrade", "0002_idempotency_keys", test_db_url)
        absent = db_session.execute(index_query).scalar_one_or_none()
        assert absent is None
        db_session.rollback()
    finally:
        run_alembic("upgrade", "head", test_db_url)

    restored = db_session.execute(index_query).scalar_one_or_none()
    assert restored is not None
    assert "(patient_id, start_time DESC, id DESC)" in restored
