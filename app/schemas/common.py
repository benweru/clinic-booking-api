import re
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator

from app.core.errors import RuleViolationError
from app.core.time import SLOT_DURATION, clinic_day_bounds, to_nairobi

_EXCESS_FRACTIONAL_SECONDS_RE = re.compile(r"[.,]\d{7,}")


def _parse_strict_iso_aware_datetime(value: Any) -> datetime:
    if isinstance(value, bool) or isinstance(value, (int, float)):
        raise ValueError("Datetime must be an ISO-8601 string with an explicit timezone offset")

    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        if _EXCESS_FRACTIONAL_SECONDS_RE.search(value):
            raise ValueError(
                "Datetime fractional seconds must not exceed 6 digits (microsecond precision)"
            )
        try:
            dt = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(
                "Datetime must be a valid ISO-8601 string with an explicit timezone offset"
            ) from exc
    else:
        raise ValueError("Datetime must be an ISO-8601 string with an explicit timezone offset")

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Datetime must include an explicit timezone offset (e.g. +03:00 or Z)")

    dt_nairobi = to_nairobi(dt)
    try:
        _ = dt_nairobi + SLOT_DURATION
    except OverflowError as exc:
        raise ValueError("Datetime overflows supported bounds") from exc

    clinic_day_bounds(dt_nairobi.date())
    return dt_nairobi


def _validate_calendar_date(value: date) -> date:
    clinic_day_bounds(value)
    return value


StrictAwareDatetime = Annotated[datetime, BeforeValidator(_parse_strict_iso_aware_datetime)]
NairobiDatetime = Annotated[datetime, AfterValidator(to_nairobi)]
SafeClinicDate = Annotated[date, AfterValidator(_validate_calendar_date)]


def validate_idempotency_key(value: str | None) -> str | None:
    """Validate optional Idempotency-Key header: trim, reject blank/NUL/>255 chars."""
    if value is None:
        return None
    if "\x00" in value:
        raise RuleViolationError("Idempotency-Key must not contain NUL characters")
    trimmed = value.strip()
    if not trimmed:
        raise RuleViolationError("Idempotency-Key must not be empty or whitespace")
    if len(trimmed) > 255:
        raise RuleViolationError("Idempotency-Key must not exceed 255 characters")
    return trimmed
