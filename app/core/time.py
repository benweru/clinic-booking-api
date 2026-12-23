from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

CLINIC_TIMEZONE_NAME = "Africa/Nairobi"
NAIROBI_TZ = ZoneInfo(CLINIC_TIMEZONE_NAME)
SLOT_DURATION_MINUTES = 30
SLOT_DURATION = timedelta(minutes=SLOT_DURATION_MINUTES)
MIN_NOTICE = timedelta(hours=1)
MINUTES_PER_DAY = 1440


def to_nairobi(dt: datetime) -> datetime:
    """Convert a timezone-aware datetime to Africa/Nairobi, guarding against overflow."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Datetime must include an explicit timezone offset")
    try:
        return dt.astimezone(NAIROBI_TZ)
    except OverflowError as exc:
        raise ValueError("Datetime overflows Africa/Nairobi bounds") from exc


def clinic_day_bounds(clinic_date: date) -> tuple[datetime, datetime]:
    """Return half-open [day_start, next_day_start) bounds in Africa/Nairobi."""
    try:
        next_date = clinic_date + timedelta(days=1)
    except OverflowError as exc:
        raise ValueError("Date overflows supported calendar bounds") from exc

    day_start = datetime(
        clinic_date.year,
        clinic_date.month,
        clinic_date.day,
        tzinfo=NAIROBI_TZ,
    )
    next_day_start = datetime(
        next_date.year,
        next_date.month,
        next_date.day,
        tzinfo=NAIROBI_TZ,
    )
    return day_start, next_day_start


def minute_of_day(dt_nairobi: datetime) -> int:
    return dt_nairobi.hour * 60 + dt_nairobi.minute


def slot_start_from_minute(clinic_date: date, minute: int) -> datetime:
    day_start, _ = clinic_day_bounds(clinic_date)
    return day_start + timedelta(minutes=minute)
