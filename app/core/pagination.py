import base64
import binascii
import json
import re
from datetime import UTC, datetime
from uuid import UUID

from app.core.errors import RuleViolationError

_MAX_CURSOR_LENGTH = 256
_URLSAFE_B64_NO_PAD_RE = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)


def encode_cursor(start_time: datetime, appointment_id: UUID) -> str:
    """Encode a (start_time, appointment_id) keyset position into a compact opaque cursor."""
    if start_time.tzinfo is None or start_time.utcoffset() is None:
        raise ValueError("start_time must be timezone-aware")
    utc_iso = start_time.astimezone(UTC).isoformat()
    payload = json.dumps({"s": utc_iso, "i": str(appointment_id)}, separators=(",", ":")).encode(
        "utf-8"
    )
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(raw: str) -> tuple[datetime, UUID]:
    """Strictly decode and canonical-verify an opaque keyset cursor."""
    if (
        not raw
        or len(raw) > _MAX_CURSOR_LENGTH
        or len(raw) % 4 == 1
        or _URLSAFE_B64_NO_PAD_RE.fullmatch(raw) is None
    ):
        raise RuleViolationError("Invalid cursor.")

    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded_bytes = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        data = json.loads(decoded_bytes.decode("utf-8"))
        if not isinstance(data, dict) or set(data.keys()) != {"s", "i"}:
            raise RuleViolationError("Invalid cursor.")

        raw_start = data["s"]
        raw_id = data["i"]
        if not isinstance(raw_start, str) or not isinstance(raw_id, str):
            raise RuleViolationError("Invalid cursor.")

        parsed_dt = datetime.fromisoformat(raw_start)
        if parsed_dt.tzinfo is None or parsed_dt.utcoffset() is None:
            raise RuleViolationError("Invalid cursor.")

        parsed_utc = parsed_dt.astimezone(UTC)
        if raw_start != parsed_utc.isoformat():
            raise RuleViolationError("Invalid cursor.")

        parsed_uuid = UUID(raw_id)
        if encode_cursor(parsed_utc, parsed_uuid) != raw:
            raise RuleViolationError("Invalid cursor.")

        return parsed_utc, parsed_uuid
    except RuleViolationError:
        raise
    except (ValueError, TypeError, OverflowError, UnicodeDecodeError, binascii.Error) as exc:
        raise RuleViolationError("Invalid cursor.") from exc
