from datetime import timedelta
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import (
    NairobiDatetime,
    StrictAwareDatetime,
    documented_text,
    require_storable_text,
)

WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
MAX_TIME_OFF_DURATION = timedelta(days=31)


def format_minutes_hhmm(minutes: int) -> str:
    """Format local clinic minutes (0..1440) as HH:MM without using datetime.time."""
    hours, mins = divmod(minutes, 60)
    return f"{hours:02d}:{mins:02d}"


class WorkingHoursResponse(BaseModel):
    weekday: int
    weekday_name: str
    start_time: str
    end_time: str


class DoctorResponse(BaseModel):
    id: UUID
    name: str
    specialty: str
    created_at: NairobiDatetime
    working_hours: list[WorkingHoursResponse]


class DoctorTimeOffRequest(BaseModel):
    start_time: StrictAwareDatetime
    end_time: StrictAwareDatetime
    reason: str = Field(json_schema_extra=documented_text(max_length=500))

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        require_storable_text(value, "Time-off reason")
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Time-off reason must not be empty or whitespace")
        if len(trimmed) > 500:
            raise ValueError("Time-off reason must not exceed 500 characters")
        return trimmed

    @model_validator(mode="after")
    def _validate_bounds(self) -> "DoctorTimeOffRequest":
        if self.end_time <= self.start_time:
            raise ValueError("Time-off end_time must be after start_time")
        if self.end_time - self.start_time > MAX_TIME_OFF_DURATION:
            raise ValueError("Time-off duration must not exceed 31 days")
        return self


class DoctorTimeOffResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    doctor_id: UUID
    start_time: NairobiDatetime
    end_time: NairobiDatetime
    reason: str
