from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.schemas.appointment import AppointmentResponse, PaginatedAppointmentsResponse
from app.services.booking import list_patient_appointments

router = APIRouter(prefix="/patients", tags=["patients"])


@router.get("/{patient_id}/appointments", response_model=PaginatedAppointmentsResponse)
def get_patient_appointments(
    patient_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    now: Annotated[datetime, Depends(get_now)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> PaginatedAppointmentsResponse:
    items, total = list_patient_appointments(
        db,
        patient_id=patient_id,
        now=now,
        limit=limit,
        offset=offset,
    )
    return PaginatedAppointmentsResponse(
        items=[AppointmentResponse.model_validate(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )
