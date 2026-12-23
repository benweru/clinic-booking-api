import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

REQUEST_LOGGER_NAME = "app.request"


def configure_request_logging() -> logging.Logger:
    """Configure dedicated single-line JSON request logger without duplicating handlers."""
    logger = logging.getLogger(REQUEST_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not any(getattr(h, "_is_clinic_request_handler", False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler._is_clinic_request_handler = True  # type: ignore[attr-defined]
        logger.addHandler(handler)

    return logger


def log_request(
    logger: logging.Logger,
    *,
    request_id: str,
    method: str,
    path: str,
    status_code: int,
    duration_ms: float,
    error_type: str | None = None,
) -> None:
    """Emit a single structured JSON log line for an HTTP request."""
    level_name = "ERROR" if status_code >= 500 else "INFO"
    level_no = logging.ERROR if status_code >= 500 else logging.INFO
    payload: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "level": level_name,
        "request_id": request_id,
        "method": method,
        "path": path,
        "status_code": status_code,
        "duration_ms": round(duration_ms, 2),
    }
    if error_type is not None:
        payload["error_type"] = error_type
    logger.log(level_no, json.dumps(payload, separators=(",", ":")))
