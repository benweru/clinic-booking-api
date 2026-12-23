import os
from collections.abc import Generator
from datetime import datetime

import pytest
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app.api.deps import get_db, get_now
from app.core.config import normalize_database_url
from app.core.time import NAIROBI_TZ
from app.db.seed import seed_database
from app.db.session import create_db_engine
from app.main import create_app

DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://postgres:postgres@localhost:55432/clinic_test"
FROZEN_NOW = datetime(2027, 1, 4, 8, 0, 0, tzinfo=NAIROBI_TZ)  # Monday 2027-01-04 08:00+03:00


def get_test_database_url() -> str:
    raw = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    url = normalize_database_url(raw)
    db_name = make_url(url).database
    if not db_name or not db_name.endswith("_test"):
        raise RuntimeError(
            f"Refusing to run tests against database '{db_name}': "
            "TEST_DATABASE_URL database name must end with '_test'"
        )
    return url


def run_alembic(action: str, revision: str, db_url: str) -> None:
    alembic_cfg = AlembicConfig("alembic.ini")
    prev_db = os.environ.get("DATABASE_URL")
    prev_direct = os.environ.get("DIRECT_DATABASE_URL")
    os.environ["DATABASE_URL"] = db_url
    os.environ["DIRECT_DATABASE_URL"] = db_url
    try:
        if action == "upgrade":
            command.upgrade(alembic_cfg, revision)
        elif action == "downgrade":
            command.downgrade(alembic_cfg, revision)
        elif action == "check":
            command.check(alembic_cfg)
        else:
            raise ValueError(f"Unsupported alembic action: {action}")
    finally:
        if prev_db is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev_db
        if prev_direct is None:
            os.environ.pop("DIRECT_DATABASE_URL", None)
        else:
            os.environ["DIRECT_DATABASE_URL"] = prev_direct


@pytest.fixture(scope="session")
def test_db_url() -> str:
    return get_test_database_url()


def _assert_test_database_connection(eng: Engine) -> None:
    with eng.connect() as conn:
        current_db = conn.execute(text("SELECT current_database()")).scalar_one()
    if not current_db or not current_db.endswith("_test"):
        raise RuntimeError(
            f"Refusing to run tests against live PostgreSQL database '{current_db}': "
            "current_database() must end with '_test'"
        )


@pytest.fixture(scope="session")
def test_engine(test_db_url: str) -> Generator[Engine, None, None]:
    eng = create_db_engine(test_db_url)
    try:
        _assert_test_database_connection(eng)
        run_alembic("upgrade", "head", test_db_url)
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="session")
def test_session_factory(test_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=test_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(autouse=True)
def clean_db(test_engine: Engine, test_session_factory: sessionmaker[Session]) -> None:
    with test_engine.begin() as conn:
        current_db = conn.execute(text("SELECT current_database()")).scalar_one()
        if not current_db or not current_db.endswith("_test"):
            raise RuntimeError(
                f"Refusing to TRUNCATE database '{current_db}': must end with '_test'"
            )
        conn.execute(
            text(
                "TRUNCATE TABLE idempotency_keys, appointments, doctor_time_off, "
                "schedule_overrides, working_hours, clinic_holidays, patients, doctors "
                "RESTART IDENTITY CASCADE"
            )
        )
    with test_session_factory() as db:
        seed_database(db, years=[2027, 2028])


@pytest.fixture()
def db_session(test_session_factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    db = test_session_factory()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def frozen_now() -> datetime:
    return FROZEN_NOW


@pytest.fixture()
def client(
    test_session_factory: sessionmaker[Session],
    frozen_now: datetime,
) -> Generator[TestClient, None, None]:
    app = create_app()

    def _override_get_db() -> Generator[Session, None, None]:
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_now] = lambda: frozen_now
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
