import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.common import (
    EMAIL_PATTERN,
    NairobiDatetime,
    documented_text,
    require_max_length,
    require_storable_text,
)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class CreatePatientRequest(BaseModel):
    name: str = Field(json_schema_extra=documented_text(max_length=200))
    email: str = Field(
        json_schema_extra=documented_text(
            max_length=255,
            pattern=EMAIL_PATTERN,
        )
    )
    phone: str = Field(json_schema_extra=documented_text(max_length=50))

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        require_storable_text(value, "Name")
        require_max_length(value, 200, "Name")
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Name must not be empty or whitespace")
        return trimmed

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        require_storable_text(value, "Email")
        require_max_length(value, 255, "Email")
        trimmed = value.strip().lower()
        if not trimmed:
            raise ValueError("Email must not be empty or whitespace")
        if not _EMAIL_RE.fullmatch(trimmed):
            raise ValueError("Email must be a valid email address")
        return trimmed

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        require_storable_text(value, "Phone")
        require_max_length(value, 50, "Phone")
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Phone must not be empty or whitespace")
        return trimmed


class PatientResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    email: str
    phone: str
    created_at: NairobiDatetime
