from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_now
from app.core.time import to_nairobi
from app.schemas.clinic import ClinicHolidaysResponse, HolidayResponse
from app.schemas.errors import UnprocessableResponse
from app.services.directory import list_clinic_holidays

router = APIRouter(prefix="/clinic", tags=["clinic"])


@router.get(
    "/holidays",
    response_model=ClinicHolidaysResponse,
    responses={
        422: {"model": UnprocessableResponse, "description": "Invalid year query parameter"},
    },
)
def get_clinic_holidays(
    db: Annotated[Session, Depends(get_db)],
    now: Annotated[datetime, Depends(get_now)],
    year: Annotated[
        int | None,
        Query(ge=1, le=9998, description="Calendar year (defaults to current Nairobi year)"),
    ] = None,
) -> ClinicHolidaysResponse:
    target_year = year if year is not None else to_nairobi(now).year
    holidays = list_clinic_holidays(db, year=target_year)
    return ClinicHolidaysResponse(
        year=target_year,
        holidays=[HolidayResponse(id=h.id, date=h.holiday_date, name=h.name) for h in holidays],
    )
