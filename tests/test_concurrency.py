import threading
import time
import uuid
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_db, get_now
from app.core.errors import ConflictError, RuleViolationError
from app.core.time import NAIROBI_TZ
from app.db.seed import DOCTOR_B_ID, DOCTOR_E_ID, PATIENT_1_ID, PATIENT_2_ID
from app.main import create_app
from app.models.appointment import Appointment
from app.models.schedule import DoctorTimeOff
from app.services.booking import (
    book_appointment,
    cancel_appointment,
    reschedule_appointment,
)
from app.services.schedule import add_time_off
from tests.conftest import FROZEN_NOW


def test_simultaneous_booking_one_201_one_409(
    test_session_factory: sessionmaker[Session],
) -> None:
    barrier = threading.Barrier(2, timeout=10)
    target_slot_str = "2027-01-04T10:00:00+03:00"
    target_slot = datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ)

    def _before_flush(_session: Session, _flush_context, _instances) -> None:
        barrier.wait()

    def _worker(patient_id: uuid.UUID) -> int:
        app = create_app()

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
        with TestClient(app) as client:
            resp = client.post(
                "/appointments",
                json={
                    "doctor_id": str(DOCTOR_B_ID),
                    "patient_id": str(patient_id),
                    "start_time": target_slot_str,
                },
            )
            return resp.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, PATIENT_1_ID)
        f2 = pool.submit(_worker, PATIENT_2_ID)
        statuses = sorted([f1.result(timeout=15), f2.result(timeout=15)])

    assert statuses == [201, 409]
    with test_session_factory() as db:
        booked_count = db.execute(
            select(func.count())
            .select_from(Appointment)
            .where(
                Appointment.doctor_id == DOCTOR_B_ID,
                Appointment.start_time == target_slot,
                Appointment.status == "booked",
            )
        ).scalar_one()
        assert booked_count == 1


def test_concurrent_cancel_one_200_one_409(
    test_session_factory: sessionmaker[Session],
) -> None:
    with test_session_factory() as db:
        appt = book_appointment(
            db,
            doctor_id=DOCTOR_B_ID,
            patient_id=PATIENT_1_ID,
            start_time=datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ),
            now=FROZEN_NOW,
        )
        appt_id = appt.id

    barrier = threading.Barrier(2, timeout=10)

    def _worker(reason: str) -> tuple[int, str]:
        with test_session_factory() as db:
            barrier.wait()
            try:
                cancel_appointment(db, appointment_id=appt_id, reason=reason, now=FROZEN_NOW)
                return (200, reason)
            except ConflictError:
                return (409, reason)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, "Reason Alpha")
        f2 = pool.submit(_worker, "Reason Beta")
        results = [f1.result(timeout=15), f2.result(timeout=15)]

    statuses = sorted(r[0] for r in results)
    assert statuses == [200, 409]
    winner_reason = next(reason for code, reason in results if code == 200)

    with test_session_factory() as db:
        row = db.get(Appointment, appt_id)
        assert row is not None
        assert row.status == "cancelled"
        assert row.cancellation_reason == winner_reason


def test_concurrent_reschedule_same_target(
    test_session_factory: sessionmaker[Session],
) -> None:
    slot_a = datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ)
    slot_b = datetime(2027, 1, 4, 10, 30, tzinfo=NAIROBI_TZ)
    target = datetime(2027, 1, 4, 12, 0, tzinfo=NAIROBI_TZ)

    with test_session_factory() as db:
        appt1 = book_appointment(db, DOCTOR_B_ID, PATIENT_1_ID, slot_a, FROZEN_NOW)
        appt2 = book_appointment(db, DOCTOR_B_ID, PATIENT_2_ID, slot_b, FROZEN_NOW)
        id1, id2 = appt1.id, appt2.id

    barrier = threading.Barrier(2, timeout=10)

    def _worker(appt_id: uuid.UUID) -> tuple[int, uuid.UUID]:
        with test_session_factory() as db:
            barrier.wait()
            try:
                reschedule_appointment(db, appt_id, target, None, FROZEN_NOW)
                return (200, appt_id)
            except ConflictError:
                return (409, appt_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, id1)
        f2 = pool.submit(_worker, id2)
        results = [f1.result(timeout=15), f2.result(timeout=15)]

    assert sorted(code for code, _ in results) == [200, 409]
    loser_id = next(aid for code, aid in results if code == 409)
    expected_loser_slot = slot_a if loser_id == id1 else slot_b

    with test_session_factory() as db:
        loser = db.get(Appointment, loser_id)
        assert loser is not None
        assert loser.start_time.astimezone(NAIROBI_TZ) == expected_loser_slot


def test_reschedule_swap_never_500(
    test_session_factory: sessionmaker[Session],
) -> None:
    slot_a = datetime(2027, 1, 4, 10, 0, tzinfo=NAIROBI_TZ)
    slot_b = datetime(2027, 1, 4, 10, 30, tzinfo=NAIROBI_TZ)

    with test_session_factory() as db:
        appt1 = book_appointment(db, DOCTOR_B_ID, PATIENT_1_ID, slot_a, FROZEN_NOW)
        appt2 = book_appointment(db, DOCTOR_B_ID, PATIENT_2_ID, slot_b, FROZEN_NOW)
        id1, id2 = appt1.id, appt2.id

    # Synchronize AFTER each thread has acquired its SELECT ... FOR UPDATE row lock
    # and right before flushing the UPDATE, forcing PostgreSQL deadlock/unique-index conflict.
    barrier = threading.Barrier(2, timeout=10)

    def _before_flush(_session: Session, _flush_context, _instances) -> None:
        barrier.wait()

    def _worker(appt_id: uuid.UUID, dest: datetime) -> int:
        with test_session_factory() as db:
            event.listen(db, "before_flush", _before_flush)
            try:
                reschedule_appointment(db, appt_id, dest, None, FROZEN_NOW)
                return 200
            except ConflictError:
                return 409
            finally:
                event.remove(db, "before_flush", _before_flush)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, id1, slot_b)
        f2 = pool.submit(_worker, id2, slot_a)
        statuses = [f1.result(timeout=15), f2.result(timeout=15)]

    # Neither request may raise an unhandled 500/deadlock; at least one gets 409.
    assert all(code in (200, 409) for code in statuses)
    assert 409 in statuses


def test_concurrent_time_off_keeps_one_doctor(
    test_session_factory: sessionmaker[Session],
) -> None:
    # Wednesday 2027-01-06 08:00-16:00 has both Dr. B and Dr. E on shift.
    # Both request time off simultaneously -> advisory lock ensures exactly one succeeds.
    start = datetime(2027, 1, 6, 8, 0, tzinfo=NAIROBI_TZ)
    end = datetime(2027, 1, 6, 16, 0, tzinfo=NAIROBI_TZ)
    barrier = threading.Barrier(2, timeout=10)

    def _worker(doctor_id: uuid.UUID) -> int:
        with test_session_factory() as db:
            barrier.wait()
            try:
                add_time_off(db, doctor_id, start, end, "Concurrent leave request", now=FROZEN_NOW)
                return 200
            except ConflictError:
                return 409

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_worker, DOCTOR_B_ID)
        f2 = pool.submit(_worker, DOCTOR_E_ID)
        statuses = sorted([f1.result(timeout=15), f2.result(timeout=15)])

    assert statuses == [200, 409]
    with test_session_factory() as db:
        count = db.execute(select(func.count()).select_from(DoctorTimeOff)).scalar_one()
        assert count == 1


def test_concurrent_booking_and_time_off_serialize_cleanly(
    test_session_factory: sessionmaker[Session],
) -> None:
    # Wednesday 2027-01-06 08:00-12:00 has both Dr. B and Dr. E on shift, so Dr. B's
    # time off is allowed. Hold the exclusive advisory lock inside add_time_off while
    # book_appointment starts; pg_advisory_xact_lock_shared must block the booking until
    # add_time_off commits, so validate_slot sees the time off and returns 422.
    slot_start = datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ)
    to_start = datetime(2027, 1, 6, 8, 0, tzinfo=NAIROBI_TZ)
    to_end = datetime(2027, 1, 6, 12, 0, tzinfo=NAIROBI_TZ)
    time_off_locked = threading.Event()

    def _time_off_before_flush(session: Session, _flush_context, _instances) -> None:
        if any(isinstance(obj, DoctorTimeOff) for obj in session.new):
            time_off_locked.set()
            time.sleep(0.15)

    def _time_off_worker() -> int:
        with test_session_factory() as db:
            event.listen(db, "before_flush", _time_off_before_flush)
            try:
                add_time_off(db, DOCTOR_B_ID, to_start, to_end, "Approved leave", now=FROZEN_NOW)
                return 201
            finally:
                event.remove(db, "before_flush", _time_off_before_flush)

    def _booking_worker() -> int:
        assert time_off_locked.wait(timeout=10)
        with test_session_factory() as db:
            try:
                book_appointment(db, DOCTOR_B_ID, PATIENT_1_ID, slot_start, FROZEN_NOW)
                return 201
            except RuleViolationError:
                return 422

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_time_off = pool.submit(_time_off_worker)
        f_booking = pool.submit(_booking_worker)
        time_off_status = f_time_off.result(timeout=15)
        booking_status = f_booking.result(timeout=15)

    assert time_off_status == 201
    assert booking_status == 422
    with test_session_factory() as db:
        booked_count = db.execute(select(func.count()).select_from(Appointment)).scalar_one()
        assert booked_count == 0


def test_booking_first_then_time_off_returns_409(
    test_session_factory: sessionmaker[Session],
) -> None:
    # Reverse serialization order: booking holds the shared advisory lock first and
    # commits, then add_time_off acquires the exclusive lock, sees the committed booking,
    # and rejects with 409 while preserving the booking and persisting no time off.
    slot_start = datetime(2027, 1, 6, 10, 0, tzinfo=NAIROBI_TZ)
    to_start = datetime(2027, 1, 6, 8, 0, tzinfo=NAIROBI_TZ)
    to_end = datetime(2027, 1, 6, 12, 0, tzinfo=NAIROBI_TZ)
    booking_locked = threading.Event()

    def _booking_before_flush(session: Session, _flush_context, _instances) -> None:
        if any(isinstance(obj, Appointment) for obj in session.new):
            booking_locked.set()
            time.sleep(0.15)

    def _booking_worker() -> int:
        with test_session_factory() as db:
            event.listen(db, "before_flush", _booking_before_flush)
            try:
                book_appointment(db, DOCTOR_B_ID, PATIENT_1_ID, slot_start, FROZEN_NOW)
                return 201
            finally:
                event.remove(db, "before_flush", _booking_before_flush)

    def _time_off_worker() -> int:
        assert booking_locked.wait(timeout=10)
        with test_session_factory() as db:
            try:
                add_time_off(db, DOCTOR_B_ID, to_start, to_end, "Late leave", now=FROZEN_NOW)
                return 201
            except ConflictError:
                return 409

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_booking = pool.submit(_booking_worker)
        f_time_off = pool.submit(_time_off_worker)
        booking_status = f_booking.result(timeout=15)
        time_off_status = f_time_off.result(timeout=15)

    assert booking_status == 201
    assert time_off_status == 409
    with test_session_factory() as db:
        booked_count = db.execute(select(func.count()).select_from(Appointment)).scalar_one()
        time_off_count = db.execute(select(func.count()).select_from(DoctorTimeOff)).scalar_one()
        assert booked_count == 1
        assert time_off_count == 0
