from fastapi import FastAPI, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class DomainError(Exception):
    status_code: int = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class NotFoundError(DomainError):
    status_code = 404


class RuleViolationError(DomainError):
    status_code = 422


class ConflictError(DomainError):
    status_code = 409


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(DomainError)
    def handle_domain_error(_request: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # FastAPI echoes the rejected input. Python's JSON parser accepts NaN, Infinity, lone
        # surrogates and very deep nesting that cannot be written back out, so echoing them
        # turned a 422 into a 500. Drop the echo when it cannot be serialized.
        try:
            return await request_validation_exception_handler(request, exc)
        except (ValueError, RecursionError):
            errors = [{key: err[key] for key in ("type", "loc", "msg")} for err in exc.errors()]
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={"detail": errors},
            )
