import re
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import AfterValidator, BeforeValidator, JsonValue

from app.core.errors import RuleViolationError
from app.core.time import SLOT_DURATION, clinic_day_bounds, to_nairobi

_EXCESS_FRACTIONAL_SECONDS_RE = re.compile(r"[.,]\d{7,}")
_CALENDAR_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


# Whitespace as str.strip() and Python's \s see it, spelled out because JSON Schema patterns use
# the ECMAScript \s, which leaves out these control characters. NUL is never allowed.
_BLANK = r"\s\u0000\u001c-\u001f\u0085"
TEXT_PATTERN = rf"^[^\u0000]*[^{_BLANK}][^\u0000]*$"
EMAIL_PATTERN = rf"^[^@{_BLANK}]+@[^@{_BLANK}]+\.[^@{_BLANK}]+$"


def documented_text(
    max_length: int | None = None, pattern: str = TEXT_PATTERN
) -> dict[str, JsonValue]:
    """Describe a trimmed, non-blank, NUL-free string in OpenAPI.

    maxLength applies to the request string as sent, matching JSON Schema. Validators reject
    over-length input before trimming, then store the trimmed value.
    """
    schema: dict[str, JsonValue] = {"minLength": 1, "pattern": pattern}
    if max_length is not None:
        schema["maxLength"] = max_length
    return schema


def require_max_length(value: str, max_length: int, label: str) -> None:
    """Reject a request string longer than the published maxLength, before trimming."""
    if len(value) > max_length:
        raise ValueError(f"{label} must not exceed {max_length} characters")


def require_storable_text(value: str, label: str) -> None:
    """Reject strings PostgreSQL cannot store: NULs and lone surrogates such as "\\ud800"."""
    if "\x00" in value:
        raise ValueError(f"{label} must not contain NUL characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} must be valid Unicode text") from exc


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


def _require_calendar_date_format(value: Any) -> Any:
    # Pydantic also reads numeric strings as Unix timestamps, so ?date=0 meant 1970-01-01.
    if isinstance(value, str) and _CALENDAR_DATE_RE.fullmatch(value) is None:
        raise ValueError("Date must be in YYYY-MM-DD format")
    return value


def _validate_calendar_date(value: date) -> date:
    clinic_day_bounds(value)
    return value


StrictAwareDatetime = Annotated[datetime, BeforeValidator(_parse_strict_iso_aware_datetime)]
NairobiDatetime = Annotated[datetime, AfterValidator(to_nairobi)]
SafeClinicDate = Annotated[
    date,
    BeforeValidator(_require_calendar_date_format),
    AfterValidator(_validate_calendar_date),
]


def validate_idempotency_key(value: str | None) -> str | None:
    """Validate optional Idempotency-Key header: trim, reject blank/NUL/>255 chars."""
    if value is None:
        return None
    if "\x00" in value:
        raise RuleViolationError("Idempotency-Key must not contain NUL characters")
    if len(value) > 255:
        raise RuleViolationError("Idempotency-Key must not exceed 255 characters")
    trimmed = value.strip()
    if not trimmed:
        raise RuleViolationError("Idempotency-Key must not be empty or whitespace")
    return trimmed
