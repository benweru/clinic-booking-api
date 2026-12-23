from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.schemas.appointment import (
    AppointmentResponse,
    BookAppointmentRequest,
    CancelAppointmentRequest,
    RescheduleAppointmentRequest,
)
from app.services.booking import (
    book_appointment,
    cancel_appointment,
    reschedule_appointment,
)

router = APIRouter(prefix="/appointments", tags=["appointments"])
DbSession = Annotated[Session, Depends(get_db)]
CurrentTime = Annotated[datetime, Depends(get_now)]


@router.post("", response_model=AppointmentResponse, status_code=status.HTTP_201_CREATED)
def create_appointment(
    payload: BookAppointmentRequest,
    db: DbSession,
    now: CurrentTime,
) -> AppointmentResponse:
    appointment = book_appointment(
        db,
        doctor_id=payload.doctor_id,
        patient_id=payload.patient_id,
        start_time=payload.start_time,
        now=now,
    )
    return AppointmentResponse.model_validate(appointment)


@router.patch("/{appointment_id}/cancel", response_model=AppointmentResponse)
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


@router.patch("/{appointment_id}/reschedule", response_model=AppointmentResponse)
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
