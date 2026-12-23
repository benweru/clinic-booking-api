"""Error bodies the API returns, declared so the OpenAPI document matches real responses."""

from typing import Any

from pydantic import BaseModel

Responses = dict[int | str, dict[str, Any]]


class ErrorResponse(BaseModel):
    detail: str


class ValidationErrorDetail(BaseModel):
    type: str
    loc: list[str | int]
    msg: str


class RuleViolationResponse(BaseModel):
    """422 body: a message for a broken booking rule, or a list for invalid request fields."""

    detail: str | list[ValidationErrorDetail]


MALFORMED_BODY: Responses = {
    400: {"model": ErrorResponse, "description": "Request body is not decodable JSON"}
}
NOT_FOUND: Responses = {
    404: {"model": ErrorResponse, "description": "Referenced resource does not exist"}
}
CONFLICT: Responses = {
    409: {"model": ErrorResponse, "description": "Conflicts with the current state"}
}
RULE_VIOLATION: Responses = {
    422: {"model": RuleViolationResponse, "description": "Invalid input or broken booking rule"}
}
