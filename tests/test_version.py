from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.config import get_settings
from app.main import create_app

SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    monkeypatch.delenv("GIT_SHA", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def db_free_client() -> TestClient:
    app = create_app()

    def _no_db() -> Generator[Session, None, None]:
        raise AssertionError("/version must not touch the database")
        yield

    app.dependency_overrides[get_db] = _no_db
    return TestClient(app)


def test_version_returns_baked_commit_without_db(
    db_free_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_SHA", SHA)
    resp = db_free_client.get("/version")
    assert resp.status_code == 200
    assert resp.json() == {"commit": SHA}


@pytest.mark.parametrize("value", [None, "", "  "])
def test_version_is_unknown_when_not_baked(
    db_free_client: TestClient, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv("GIT_SHA", value)
    assert db_free_client.get("/version").json() == {"commit": "unknown"}


@pytest.mark.parametrize("baked", [SHA, None])
def test_version_ignores_platform_commit(
    db_free_client: TestClient, monkeypatch: pytest.MonkeyPatch, baked: str | None
) -> None:
    monkeypatch.setenv("RENDER_GIT_COMMIT", "f" * 40)
    if baked is not None:
        monkeypatch.setenv("GIT_SHA", baked)
    assert db_free_client.get("/version").json() == {"commit": baked or "unknown"}
