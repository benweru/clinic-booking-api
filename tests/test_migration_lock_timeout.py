import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from alembic import command
from scripts.migration_gate import VERSIONS_DIR, alembic_config

# Generous for a slow runner, but far below "waits until the other transaction ends".
FAIL_FAST_SECONDS = 15

RunMigration = Callable[[str], None]


@pytest.fixture()
def run_migration(
    tmp_path: Path, test_db_url: str, test_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Generator[RunMigration, None, None]:
    """Run an upgrade() body as a temporary revision on top of the real head."""
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    monkeypatch.setenv("DIRECT_DATABASE_URL", test_db_url)
    config = alembic_config(VERSIONS_DIR)
    head = ScriptDirectory.from_config(config).get_current_head()
    config.set_main_option("version_locations", f"{VERSIONS_DIR}:{tmp_path}")
    config.set_main_option("path_separator", ":")

    def _run(body: str) -> None:
        (tmp_path / "temporary.py").write_text(
            f"from alembic import op\nrevision = 'temporary'\ndown_revision = {head!r}\n"
            f"def upgrade():\n{body}\ndef downgrade():\n    pass\n"
        )
        command.upgrade(config, "head")

    yield _run

    with test_engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS lock_timeout_probe"))
        conn.execute(text("ALTER TABLE appointments DROP COLUMN IF EXISTS probe"))
        conn.execute(text("UPDATE alembic_version SET version_num = :head"), {"head": head})


@contextmanager
def _open_booking_transaction(engine: Engine) -> Generator[None, None, None]:
    """Hold the lock that any in-flight booking holds, which conflicts with ALTER TABLE."""
    with engine.connect() as conn:
        conn.execute(text("LOCK TABLE appointments IN ROW EXCLUSIVE MODE"))
        yield


def _assert_fails_fast(engine: Engine, migrate: Callable[[], None]) -> None:
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as pool, _open_booking_transaction(engine):
        # The timeout releases the lock if the migration hangs, so a regression cannot hang CI.
        error = pool.submit(migrate).exception(timeout=FAIL_FAST_SECONDS)
    assert isinstance(error, OperationalError)
    assert getattr(error.orig, "sqlstate", None) == "55P03"  # lock_not_available
    assert time.monotonic() - started >= 4  # It waited for the timeout, not for some other error.


def test_blocked_migration_fails_fast_and_rolls_back(
    test_engine: Engine, run_migration: RunMigration
) -> None:
    _assert_fails_fast(
        test_engine,
        lambda: run_migration(
            "    op.execute('CREATE TABLE lock_timeout_probe (id int)')\n"
            "    op.execute('ALTER TABLE appointments ADD COLUMN probe int')"
        ),
    )
    with test_engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('lock_timeout_probe')")).scalar() is None
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert version != "temporary"


def test_lock_timeout_still_applies_after_an_autocommit_block(
    test_engine: Engine, run_migration: RunMigration
) -> None:
    _assert_fails_fast(
        test_engine,
        lambda: run_migration(
            "    with op.get_context().autocommit_block():\n"
            "        op.execute('SELECT 1')\n"
            "    op.execute('ALTER TABLE appointments ADD COLUMN probe int')"
        ),
    )


def test_lock_timeout_is_scoped_to_migration_transactions(
    test_engine: Engine, run_migration: RunMigration
) -> None:
    """The setting must be transaction-local, so a PgBouncer server connection stays clean."""
    run_migration(
        "    def show():\n"
        "        return op.get_bind().exec_driver_sql('SHOW lock_timeout').scalar()\n"
        "    assert show() == '5s'\n"
        "    with op.get_context().autocommit_block():\n"
        "        assert show() == '0'\n"
        "    assert show() == '5s'"
    )
