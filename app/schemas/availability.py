from datetime import date
from uuid import UUID

from pydantic import BaseModel

from app.core.time import CLINIC_TIMEZONE_NAME
from app.schemas.common import NairobiDatetime


class AvailabilitySlot(BaseModel):
    start_time: NairobiDatetime
    end_time: NairobiDatetime


class DoctorAvailabilityResponse(BaseModel):
    doctor_id: UUID
    date: date
    timezone: str = CLINIC_TIMEZONE_NAME
    slots: list[AvailabilitySlot]
