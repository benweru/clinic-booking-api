import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.models.idempotency import IdempotencyKey
from app.schemas.appointment import AppointmentResponse
from app.services.booking import _insert_booking, _map_booking_conflict

_IDEMPOTENCY_RACE_CONSTRAINTS = frozenset(
    {
        "uq_doctor_slot_booked",
        "uq_patient_slot_booked",
        "pk_idempotency_keys",
    }
)


def compute_booking_request_hash(
    doctor_id: uuid.UUID,
    patient_id: uuid.UUID,
    start_time: datetime,
) -> str:
    """Return a canonical SHA-256 hash so equivalent instants (+03:00 vs Z) match."""
    canonical = json.dumps(
        [str(doctor_id), str(patient_id), start_time.astimezone(UTC).isoformat()],
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def book_appointment_idempotent(
    db: Session,
    doctor_id: uuid.UUID,
    patient_id: uuid.UUID,
    start_time: datetime,
    now: datetime,
    idempotency_key: str,
) -> tuple[int, dict[str, Any], bool]:
    """Book an appointment with Stripe-style idempotency key replay and conflict detection."""
    request_hash = compute_booking_request_hash(doctor_id, patient_id, start_time)

    existing = db.get(IdempotencyKey, idempotency_key)
    if existing is not None:
        if existing.request_hash == request_hash:
            return existing.status_code, existing.response_body, True
        raise ConflictError("Idempotency-Key reused with a different request payload.")

    try:
        appointment = _insert_booking(
            db,
            doctor_id=doctor_id,
            patient_id=patient_id,
            start_time=start_time,
            now=now,
        )
        body = AppointmentResponse.model_validate(appointment).model_dump(mode="json")
        record = IdempotencyKey(
            key=idempotency_key,
            request_hash=request_hash,
            status_code=201,
            response_body=body,
        )
        db.add(record)
        db.flush()
        db.commit()
        return 201, body, False
    except IntegrityError as exc:
        orig = exc.orig
        sqlstate = getattr(orig, "sqlstate", None)
        diag = getattr(orig, "diag", None)
        constraint_name = getattr(diag, "constraint_name", None)
        db.rollback()
        if sqlstate == "23505" and constraint_name in _IDEMPOTENCY_RACE_CONSTRAINTS:
            existing = db.get(IdempotencyKey, idempotency_key)
            if existing is not None:
                if existing.request_hash == request_hash:
                    return existing.status_code, existing.response_body, True
                raise ConflictError(
                    "Idempotency-Key reused with a different request payload."
                ) from exc
            _map_booking_conflict(exc)
        raise
    except Exception:
        db.rollback()
        raise
