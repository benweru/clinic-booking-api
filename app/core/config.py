from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

UNKNOWN_GIT_SHA = "unknown"


def normalize_database_url(url: str) -> str:
    """Normalize postgres:// and postgresql:// URLs to SQLAlchemy's psycopg3 driver."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:55432/clinic"
    direct_database_url: str | None = None
    # Baked into the image by the Dockerfile's GIT_SHA build arg. Deliberately not read from
    # platform variables such as RENDER_GIT_COMMIT, which describe the service, not the image.
    git_sha: str = UNKNOWN_GIT_SHA

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_database_url(cls, value: str) -> str:
        return normalize_database_url(value)

    @field_validator("direct_database_url", mode="before")
    @classmethod
    def _normalize_direct_database_url(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        return normalize_database_url(value)

    @field_validator("git_sha")
    @classmethod
    def _default_blank_git_sha(cls, value: str) -> str:
        return value.strip() or UNKNOWN_GIT_SHA

    @property
    def migration_database_url(self) -> str:
        return self.direct_database_url or self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
