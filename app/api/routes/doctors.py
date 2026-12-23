from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.core.time import CLINIC_TIMEZONE_NAME
from app.schemas.availability import AvailabilitySlot, DoctorAvailabilityResponse
from app.schemas.common import SafeClinicDate
from app.schemas.doctor import (
    WEEKDAY_NAMES,
    DoctorResponse,
    DoctorTimeOffRequest,
    DoctorTimeOffResponse,
    WorkingHoursResponse,
    format_minutes_hhmm,
)
from app.schemas.errors import ErrorResponse, UnprocessableResponse
from app.services.booking import list_available_slots
from app.services.directory import list_doctors_with_working_hours
from app.services.schedule import add_time_off

router = APIRouter(prefix="/doctors", tags=["doctors"])


@router.get("", response_model=list[DoctorResponse])
def list_doctors(
    db: Annotated[Session, Depends(get_db)],
) -> list[DoctorResponse]:
    doctors = list_doctors_with_working_hours(db)
    return [
        DoctorResponse(
            id=doctor.id,
            name=doctor.name,
            specialty=doctor.specialty,
            created_at=doctor.created_at,
            working_hours=[
                WorkingHoursResponse(
                    weekday=wh.weekday,
                    weekday_name=WEEKDAY_NAMES[wh.weekday],
                    start_time=format_minutes_hhmm(wh.start_minute),
                    end_time=format_minutes_hhmm(wh.end_minute),
                )
                for wh in working_hours
            ],
        )
        for doctor, working_hours in doctors
    ]


@router.get(
    "/{doctor_id}/availability",
    response_model=DoctorAvailabilityResponse,
    responses={
        404: {"model": ErrorResponse, "description": "Doctor not found"},
        422: {
            "model": UnprocessableResponse,
            "description": "Invalid doctor ID or date parameter",
        },
    },
)
def get_doctor_availability(
    doctor_id: UUID,
    date: Annotated[
        SafeClinicDate,
        Query(description="Clinic date in YYYY-MM-DD (Africa/Nairobi)"),
    ],
    db: Annotated[Session, Depends(get_db)],
    now: Annotated[datetime, Depends(get_now)],
) -> DoctorAvailabilityResponse:
    slots = list_available_slots(db, doctor_id=doctor_id, clinic_date=date, now=now)
    return DoctorAvailabilityResponse(
        doctor_id=doctor_id,
        date=date,
        timezone=CLINIC_TIMEZONE_NAME,
        slots=[AvailabilitySlot(start_time=s, end_time=e) for s, e in slots],
    )


@router.post(
    "/{doctor_id}/time-off",
    response_model=DoctorTimeOffResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"model": ErrorResponse, "description": "Doctor not found"},
        409: {
            "model": ErrorResponse,
            "description": "Conflicts with active bookings or would leave the clinic unstaffed",
        },
        422: {
            "model": UnprocessableResponse,
            "description": "Validation or time-off rule violation",
        },
    },
)
def create_doctor_time_off(
    doctor_id: UUID,
    payload: DoctorTimeOffRequest,
    db: Annotated[Session, Depends(get_db)],
    now: Annotated[datetime, Depends(get_now)],
) -> DoctorTimeOffResponse:
    time_off = add_time_off(
        db,
        doctor_id=doctor_id,
        start_time=payload.start_time,
        end_time=payload.end_time,
        reason=payload.reason,
        now=now,
    )
    return DoctorTimeOffResponse.model_validate(time_off)
