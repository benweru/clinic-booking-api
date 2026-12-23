from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.schemas.availability import AvailabilitySlot, DoctorAvailabilityResponse
from app.schemas.common import SafeClinicDate
from app.services.booking import list_available_slots

router = APIRouter(prefix="/doctors", tags=["doctors"])


@router.get("/{doctor_id}/availability", response_model=DoctorAvailabilityResponse)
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
        timezone="Africa/Nairobi",
        slots=[AvailabilitySlot(start_time=s, end_time=e) for s, e in slots],
    )
