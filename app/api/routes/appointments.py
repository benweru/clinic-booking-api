from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.schemas.appointment import (
    AppointmentResponse,
    BookAppointmentRequest,
    CancelAppointmentRequest,
    RescheduleAppointmentRequest,
)
from app.schemas.common import documented_text, validate_idempotency_key
from app.schemas.errors import CONFLICT, MALFORMED_BODY, NOT_FOUND, RULE_VIOLATION
from app.services.booking import (
    book_appointment,
    cancel_appointment,
    get_appointment,
    reschedule_appointment,
)
from app.services.idempotency import book_appointment_idempotent

router = APIRouter(prefix="/appointments", tags=["appointments"])
DbSession = Annotated[Session, Depends(get_db)]
CurrentTime = Annotated[datetime, Depends(get_now)]


@router.post(
    "",
    response_model=AppointmentResponse,
    status_code=status.HTTP_201_CREATED,
    responses={**MALFORMED_BODY, **NOT_FOUND, **CONFLICT, **RULE_VIOLATION},
)
def create_appointment(
    payload: BookAppointmentRequest,
    db: DbSession,
    now: CurrentTime,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Optional idempotency key for safe retries (max 255 chars)",
            json_schema_extra=documented_text(max_length=255),
        ),
    ] = None,
) -> AppointmentResponse | JSONResponse:
    validated_key = validate_idempotency_key(idempotency_key)
    if validated_key is None:
        appointment = book_appointment(
            db,
            doctor_id=payload.doctor_id,
            patient_id=payload.patient_id,
            start_time=payload.start_time,
            now=now,
        )
        return AppointmentResponse.model_validate(appointment)

    status_code, body, replayed = book_appointment_idempotent(
        db,
        doctor_id=payload.doctor_id,
        patient_id=payload.patient_id,
        start_time=payload.start_time,
        now=now,
        idempotency_key=validated_key,
    )
    return JSONResponse(
        status_code=status_code,
        content=body,
        headers={"Idempotency-Replayed": "true"} if replayed else None,
    )


@router.get(
    "/{appointment_id}",
    response_model=AppointmentResponse,
    responses={**NOT_FOUND, **RULE_VIOLATION},
)
def get_appointment_endpoint(
    appointment_id: UUID,
    db: DbSession,
) -> AppointmentResponse:
    appointment = get_appointment(db, appointment_id=appointment_id)
    return AppointmentResponse.model_validate(appointment)


@router.patch(
    "/{appointment_id}/cancel",
    response_model=AppointmentResponse,
    responses={**MALFORMED_BODY, **NOT_FOUND, **CONFLICT, **RULE_VIOLATION},
)
def cancel_appointment_endpoint(
    appointment_id: UUID,
    payload: CancelAppointmentRequest,
    db: DbSession,
    now: CurrentTime,
) -> AppointmentResponse:
    appointment = cancel_appointment(
        db,
        appointment_id=appointment_id,
        reason=payload.reason,
        now=now,
    )
    return AppointmentResponse.model_validate(appointment)


@router.patch(
    "/{appointment_id}/reschedule",
    response_model=AppointmentResponse,
    responses={**MALFORMED_BODY, **NOT_FOUND, **CONFLICT, **RULE_VIOLATION},
)
def reschedule_appointment_endpoint(
    appointment_id: UUID,
    payload: RescheduleAppointmentRequest,
    db: DbSession,
    now: CurrentTime,
) -> AppointmentResponse:
    appointment = reschedule_appointment(
        db,
        appointment_id=appointment_id,
        new_start_time=payload.start_time,
        new_doctor_id=payload.doctor_id,
        now=now,
    )
    return AppointmentResponse.model_validate(appointment)
