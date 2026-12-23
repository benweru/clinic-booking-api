from datetime import date
from uuid import UUID

from pydantic import BaseModel

from app.schemas.common import NairobiDatetime


class AvailabilitySlot(BaseModel):
    start_time: NairobiDatetime
    end_time: NairobiDatetime


class DoctorAvailabilityResponse(BaseModel):
    doctor_id: UUID
    date: date
    timezone: str = "Africa/Nairobi"
    slots: list[AvailabilitySlot]
