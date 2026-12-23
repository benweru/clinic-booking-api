from datetime import date as calendar_date
from uuid import UUID

from pydantic import BaseModel


class HolidayResponse(BaseModel):
    id: UUID
    date: calendar_date
    name: str


class ClinicHolidaysResponse(BaseModel):
    year: int
    holidays: list[HolidayResponse]
