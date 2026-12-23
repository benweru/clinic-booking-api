from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.core.pagination import MAX_CURSOR_LENGTH
from app.schemas.appointment import (
    AppointmentResponse,
    CursorPaginatedAppointmentsResponse,
    PaginatedAppointmentsResponse,
)
from app.schemas.errors import CONFLICT, MALFORMED_BODY, NOT_FOUND, RULE_VIOLATION
from app.schemas.patient import CreatePatientRequest, PatientResponse
from app.services.booking import list_patient_appointments, list_patient_history
from app.services.directory import create_patient

router = APIRouter(prefix="/patients", tags=["patients"])


@router.post(
    "",
    response_model=PatientResponse,
    status_code=status.HTTP_201_CREATED,
    responses={**MALFORMED_BODY, **CONFLICT, **RULE_VIOLATION},
)
def register_patient(
    payload: CreatePatientRequest,
    db: Annotated[Session, Depends(get_db)],
) -> PatientResponse:
    patient = create_patient(
        db,
        name=payload.name,
        email=payload.email,
        phone=payload.phone,
    )
    return PatientResponse.model_validate(patient)


@router.get(
    "/{patient_id}/appointments",
    response_model=PaginatedAppointmentsResponse,
    responses={**NOT_FOUND, **RULE_VIOLATION},
)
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


@router.get(
    "/{patient_id}/appointments/history",
    response_model=CursorPaginatedAppointmentsResponse,
    responses={**NOT_FOUND, **RULE_VIOLATION},
)
def get_patient_appointment_history(
    patient_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[
        str | None,
        Query(
            description="Opaque next_cursor from the previous page",
            json_schema_extra={
                "minLength": 1,
                "maxLength": MAX_CURSOR_LENGTH,
                "pattern": "^[A-Za-z0-9_-]+$",
            },
        ),
    ] = None,
    status_filter: Annotated[Literal["booked", "cancelled"] | None, Query(alias="status")] = None,
) -> CursorPaginatedAppointmentsResponse:
    items, has_more, next_cursor = list_patient_history(
        db,
        patient_id=patient_id,
        limit=limit,
        cursor=cursor,
        status_filter=status_filter,
    )
    return CursorPaginatedAppointmentsResponse(
        items=[AppointmentResponse.model_validate(item) for item in items],
        limit=limit,
        has_more=has_more,
        next_cursor=next_cursor,
    )
