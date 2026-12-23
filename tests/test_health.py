from collections.abc import Generator

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.main import create_app


def test_health_returns_200(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_docs_returns_200(client: TestClient) -> None:
    resp = client.get("/docs")
    assert resp.status_code == 200
    assert "Swagger UI" in resp.text or "openapi" in resp.text.lower()


def test_health_ready_returns_200(client: TestClient) -> None:
    resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "database": "ok"}


def test_health_ready_returns_503_when_db_unreachable() -> None:
    app = create_app()

    class _BrokenSession:
        def execute(self, *_args, **_kwargs):
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    def _broken_db() -> Generator[Session, None, None]:
        yield _BrokenSession()  # type: ignore[misc]

    app.dependency_overrides[get_db] = _broken_db
    with TestClient(app) as local_client:
        liveness = local_client.get("/health")
        assert liveness.status_code == 200
        assert liveness.json() == {"status": "ok"}

        readiness = local_client.get("/health/ready")
        assert readiness.status_code == 503
        assert readiness.json() == {"status": "unavailable", "database": "error"}
