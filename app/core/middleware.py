import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import configure_request_logging, log_request

_VALID_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_INTERNAL_ERROR_BODY = b'{"detail":"Internal server error"}'


def _resolve_request_id(scope: Scope) -> str:
    for header_name, header_value in scope.get("headers", []):
        if header_name.lower() == b"x-request-id":
            try:
                candidate: str = header_value.decode("latin-1").strip()
            except Exception:
                break
            if _VALID_REQUEST_ID_RE.fullmatch(candidate):
                return candidate
            break
    return str(uuid.uuid4())


class RequestContextMiddleware:
    """Pure ASGI middleware for X-Request-ID propagation and structured JSON request logs."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.request_logger = configure_request_logging()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _resolve_request_id(scope)
        method = scope.get("method", "")
        path = scope.get("path", "")
        start = time.perf_counter()
        status_code = 500
        response_started = False
        error_type: str | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"
                ]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            status_code = 500
            error_type = type(exc).__name__
            if not response_started:
                await send_wrapper(
                    {
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(_INTERNAL_ERROR_BODY)).encode("ascii")),
                        ],
                    }
                )
                await send_wrapper(
                    {
                        "type": "http.response.body",
                        "body": _INTERNAL_ERROR_BODY,
                        "more_body": False,
                    }
                )
            else:
                raise
        finally:
            duration_ms = (time.perf_counter() - start) * 1000.0
            log_request(
                self.request_logger,
                request_id=request_id,
                method=method,
                path=path,
                status_code=status_code,
                duration_ms=duration_ms,
                error_type=error_type,
            )
