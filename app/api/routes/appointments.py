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
from app.schemas.common import validate_idempotency_key
from app.schemas.errors import ErrorResponse, UnprocessableResponse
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
    responses={
        404: {"model": ErrorResponse, "description": "Doctor or patient not found"},
        409: {
            "model": ErrorResponse,
            "description": "Slot already booked or Idempotency-Key payload mismatch",
        },
        422: {
            "model": UnprocessableResponse,
            "description": "Validation or scheduling rule violation",
        },
    },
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
    responses={
        404: {"model": ErrorResponse, "description": "Appointment not found"},
        422: {"model": UnprocessableResponse, "description": "Invalid appointment ID"},
    },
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
    responses={
        404: {"model": ErrorResponse, "description": "Appointment not found"},
        409: {
            "model": ErrorResponse,
            "description": "Appointment already cancelled or already started/passed",
        },
        422: {"model": UnprocessableResponse, "description": "Validation error"},
    },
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
    responses={
        404: {"model": ErrorResponse, "description": "Appointment or target doctor not found"},
        409: {
            "model": ErrorResponse,
            "description": "Appointment cancelled/past or target slot conflict",
        },
        422: {
            "model": UnprocessableResponse,
            "description": "Validation or scheduling rule violation",
        },
    },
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
