import pytest

from app.core.config import Settings


def test_settings_ignores_legacy_clinic_timezone_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLINIC_TIMEZONE", "UTC")
    settings = Settings()
    assert not hasattr(settings, "clinic_timezone")
