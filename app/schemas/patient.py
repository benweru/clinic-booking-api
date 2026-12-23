import re
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator

from app.schemas.common import NairobiDatetime

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class CreatePatientRequest(BaseModel):
    name: str
    email: str
    phone: str

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Name must not contain NUL characters")
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Name must not be empty or whitespace")
        if len(trimmed) > 200:
            raise ValueError("Name must not exceed 200 characters")
        return trimmed

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Email must not contain NUL characters")
        trimmed = value.strip().lower()
        if not trimmed:
            raise ValueError("Email must not be empty or whitespace")
        if len(trimmed) > 255:
            raise ValueError("Email must not exceed 255 characters")
        if not _EMAIL_RE.fullmatch(trimmed):
            raise ValueError("Email must be a valid email address")
        return trimmed

    @field_validator("phone")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Phone must not contain NUL characters")
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Phone must not be empty or whitespace")
        if len(trimmed) > 50:
            raise ValueError("Phone must not exceed 50 characters")
        return trimmed


class PatientResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    email: str
    phone: str
    created_at: NairobiDatetime
