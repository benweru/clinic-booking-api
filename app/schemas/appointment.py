from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.common import (
    NairobiDatetime,
    StrictAwareDatetime,
    documented_text,
    require_storable_text,
)


class BookAppointmentRequest(BaseModel):
    doctor_id: UUID
    patient_id: UUID
    start_time: StrictAwareDatetime


class CancelAppointmentRequest(BaseModel):
    reason: str = Field(json_schema_extra=documented_text(max_length=500))

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        require_storable_text(value, "Cancellation reason")
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Cancellation reason must not be empty or whitespace")
        if len(trimmed) > 500:
            raise ValueError("reason must be at most 500 characters")
        return trimmed


class RescheduleAppointmentRequest(BaseModel):
    start_time: StrictAwareDatetime
    doctor_id: UUID | None = None


class AppointmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    doctor_id: UUID
    patient_id: UUID
    start_time: NairobiDatetime
    end_time: NairobiDatetime
    status: str
    cancellation_reason: str | None
    cancelled_at: NairobiDatetime | None
    created_at: NairobiDatetime
    updated_at: NairobiDatetime


class PaginatedAppointmentsResponse(BaseModel):
    items: list[AppointmentResponse]
    total: int
    limit: int
    offset: int


class CursorPaginatedAppointmentsResponse(BaseModel):
    items: list[AppointmentResponse]
    limit: int
    has_more: bool
    next_cursor: str | None
