"""CI gates for Alembic revisions added since a base commit.

    python -m scripts.migration_gate lint --base origin/main
    python -m scripts.migration_gate upgrade-test --base origin/main

`lint` renders the new revisions as SQL and runs Squawk on it. `upgrade-test` recreates a
dedicated database, seeds it at the base revision, upgrades it and checks that every row survived.
Both first require the new revisions to be a straight line on top of the unedited base revisions.

A finding that has been reviewed and accepted can be suppressed in the migration itself, with
`-- squawk-ignore <rule>` above the statement inside op.execute().
"""

import argparse
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import warnings
from collections import Counter
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.script.revision import RevisionError
from alembic.util import CommandError
from sqlalchemy import URL, Connection, NullPool, create_engine, inspect, make_url, text
from sqlalchemy.exc import SQLAlchemyError

from alembic import command
from app.core.config import normalize_database_url

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSIONS_PATH = "alembic/versions"
VERSIONS_DIR = REPO_ROOT / VERSIONS_PATH
SQUAWK_CONFIG = REPO_ROOT / "scripts" / "squawk.toml"
DEFAULT_DATABASE_URL = "postgresql+psycopg://postgres:postgres@localhost:55432/clinic_upgrade_test"


class GateError(Exception):
    """A gate failed, or could not prove that the migrations are safe."""


@dataclass(frozen=True)
class MigrationPlan:
    base_head: str
    head: str
    new_revisions: tuple[str, ...]


@dataclass(frozen=True)
class TableSnapshot:
    columns: tuple[str, ...]
    rows: tuple[dict[str, Any], ...]


# --- Which revisions are new ---------------------------------------------------------------


def _git(*args: str) -> bytes:
    result = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, check=False)
    if result.returncode != 0:
        raise GateError(f"git {' '.join(args)} failed: {result.stderr.decode().strip()}")
    return result.stdout


def resolve_base_commit(base_ref: str) -> str:
    return _git("merge-base", "--end-of-options", base_ref, "HEAD").decode().strip()


def read_base_versions(base_commit: str) -> dict[str, bytes]:
    paths = _git("ls-tree", "--name-only", base_commit, f"{VERSIONS_PATH}/").decode().splitlines()
    return {
        Path(path).name: _git("show", f"{base_commit}:{path}")
        for path in paths
        if path.endswith(".py")
    }


def alembic_config(versions_dir: Path, output: io.StringIO | None = None) -> Config:
    config = Config(REPO_ROOT / "alembic.ini", output_buffer=output)
    config.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    config.set_main_option("prepend_sys_path", str(REPO_ROOT))
    config.set_main_option("version_locations", str(versions_dir))
    return config


def _load_single_head(versions_dir: Path, label: str) -> tuple[ScriptDirectory, str]:
    script = ScriptDirectory.from_config(alembic_config(versions_dir))
    try:
        with warnings.catch_warnings():
            # Alembic only warns about duplicate revision IDs and missing parents.
            warnings.simplefilter("error", UserWarning)
            heads = script.get_heads()
    except (CommandError, RevisionError, KeyError, UserWarning) as exc:
        raise GateError(f"Cannot load the {label} revisions: {exc}") from exc
    if len(heads) != 1:
        raise GateError(
            f"Expected exactly one {label} head but found {len(heads)}: "
            f"{', '.join(sorted(heads)) or 'none'}. Rebase the new revision onto the current head."
        )
    return script, heads[0]


def build_plan(base_versions: Mapping[str, bytes], versions_dir: Path) -> MigrationPlan:
    """Return the new revisions, or fail unless they extend the untouched base in a line."""
    problems = []
    for name, content in sorted(base_versions.items()):
        current = versions_dir / name
        if not current.is_file():
            problems.append(f"{name} was deleted or renamed")
        elif current.read_bytes() != content:
            problems.append(f"{name} was edited")
    if problems:
        raise GateError(
            f"Migrations on the base branch may already be applied: {'; '.join(problems)}. "
            "Restore them and put the change in a new revision."
        )

    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp)
        for name, content in base_versions.items():
            (base_dir / name).write_bytes(content)
        base_script, base_head = _load_single_head(base_dir, "base")
        base_revisions = {script.revision for script in base_script.walk_revisions()}

    script, head = _load_single_head(versions_dir, "current")
    added = {item.revision for item in script.walk_revisions()} - base_revisions

    chain: list[str] = []
    cursor: str | None = head
    while cursor is not None and cursor != base_head:
        chain.append(cursor)
        parent = script.get_revision(cursor).down_revision
        if parent is not None and not isinstance(parent, str):
            raise GateError(f"{cursor} is a merge revision; new revisions must form one line.")
        cursor = parent
    if cursor is None or set(chain) != added:
        raise GateError(
            f"New revisions ({', '.join(sorted(added))}) must all follow the base head {base_head}."
        )
    return MigrationPlan(base_head=base_head, head=head, new_revisions=tuple(reversed(chain)))


# --- Lint ----------------------------------------------------------------------------------


def render_sql(plan: MigrationPlan, versions_dir: Path) -> str:
    output = io.StringIO()
    command.upgrade(alembic_config(versions_dir, output), f"{plan.base_head}:{plan.head}", sql=True)
    return output.getvalue()


def lint(plan: MigrationPlan, versions_dir: Path) -> None:
    if not plan.new_revisions:
        print(f"No new revisions since {plan.base_head}; nothing to lint.")
        return

    print(f"Linting {', '.join(plan.new_revisions)}")
    sql = render_sql(plan, versions_dir)
    print(sql, flush=True)
    squawk = Path(sys.executable).parent / "squawk"
    with tempfile.TemporaryDirectory() as tmp:
        sql_file = Path(tmp) / "new-revisions.sql"
        sql_file.write_text(sql)
        result = subprocess.run([squawk, "--config", SQUAWK_CONFIG, sql_file], check=False)
    if result.returncode != 0:
        raise GateError(f"Squawk rejected the new migrations (exit code {result.returncode}).")


# --- Upgrade test --------------------------------------------------------------------------


def require_test_database(raw_url: str) -> URL:
    url = make_url(normalize_database_url(raw_url))
    if not url.database or not url.database.endswith("_test"):
        raise GateError(
            f"Refusing to recreate database '{url.database}': its name must end with '_test'"
        )
    return url


@contextmanager
def _connect(url: URL, *, autocommit: bool = False) -> Generator[Connection, None, None]:
    options = {"isolation_level": "AUTOCOMMIT"} if autocommit else {}
    engine = create_engine(url, poolclass=NullPool, **options)
    with engine.connect() as connection:
        yield connection


def recreate_database(url: URL) -> None:
    with _connect(url.set(database="postgres"), autocommit=True) as connection:
        name = connection.dialect.identifier_preparer.quote(str(url.database))
        connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        connection.execute(text(f"CREATE DATABASE {name}"))
    with _connect(url) as connection:
        actual = connection.execute(text("SELECT current_database()")).scalar_one()
    if actual != url.database:
        raise GateError(f"Refusing to migrate '{actual}': expected to reach '{url.database}'")


@contextmanager
def _database_environment(url: URL) -> Generator[None, None, None]:
    """Point alembic/env.py and the seed script at the dedicated database."""
    rendered = url.render_as_string(hide_password=False)
    names = ("DATABASE_URL", "DIRECT_DATABASE_URL")
    previous = {name: os.environ.get(name) for name in names}
    os.environ.update(dict.fromkeys(names, rendered))
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


# Plain SQL, because the ORM models describe the new schema and these rows go into the base one.
# If a merged migration adds a required column, add it here.
SEED_STATEMENTS = (
    # The same slot booked, cancelled and rebooked: only the partial unique index allows this.
    """
    INSERT INTO appointments (id, doctor_id, patient_id, start_time, end_time, status,
                              cancellation_reason, cancelled_at, created_at, updated_at)
    SELECT v.id::uuid, d.id, p.id, v.start_time::timestamptz,
           v.start_time::timestamptz + interval '30 minutes', v.status, v.reason,
           v.cancelled_at::timestamptz, '2026-01-02 03:04:05.678901+00', '2026-01-03 00:00+00'
    FROM (VALUES
        ('00000000-0000-4000-8000-000000000001', 0, 0, '2027-01-04 10:00+03', 'booked',
         NULL, NULL),
        ('00000000-0000-4000-8000-000000000002', 0, 1, '2027-01-04 10:00+03', 'cancelled',
         E'Patient''s request\\n– moved to Čtvrtek', '2027-01-03 09:15:30.123456+03'),
        ('00000000-0000-4000-8000-000000000003', 1, 1, '2027-01-04 10:30+03', 'booked',
         NULL, NULL),
        ('00000000-0000-4000-8000-000000000004', 1, 2, '2020-02-29 23:30+03', 'booked',
         NULL, NULL)
    ) AS v(id, doctor_offset, patient_offset, start_time, status, reason, cancelled_at)
    JOIN (SELECT id, row_number() OVER (ORDER BY id) - 1 AS n FROM doctors) d
        ON d.n = v.doctor_offset
    JOIN (SELECT id, row_number() OVER (ORDER BY id) - 1 AS n FROM patients) p
        ON p.n = v.patient_offset
    """,
    """
    INSERT INTO idempotency_keys (key, request_hash, status_code, response_body, created_at)
    SELECT 'upgrade-test-' || a.status || '-' || a.id, repeat('ab', 32), 201,
           to_jsonb(a) || '{"nested": {"list": [1, null, "é"]}}', a.created_at
    FROM appointments a
    """,
    """
    INSERT INTO doctor_time_off (id, doctor_id, start_time, end_time, reason)
    SELECT gen_random_uuid(), min(id::text)::uuid, '2027-03-01 08:00+03', '2027-03-02 08:00+03',
           'Annual leave'
    FROM doctors
    """,
    """
    INSERT INTO schedule_overrides (id, doctor_id, override_date, start_minute, end_minute)
    SELECT gen_random_uuid(), min(id::text)::uuid, date '2027-03-05', NULL::int, NULL::int
    FROM doctors
    UNION ALL
    SELECT gen_random_uuid(), min(id::text)::uuid, date '2027-03-06', 480, 960
    FROM doctors
    """,
)


def seed(url: URL, app_root: Path) -> None:
    """Run app_root's own seed script, then add the rows that it does not create."""
    result = subprocess.run(
        [sys.executable, "-m", "app.db.seed"],
        cwd=app_root,
        env={**os.environ, "PYTHONPATH": str(app_root)},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GateError(f"Seeding the base schema failed:\n{result.stderr}")
    with _connect(url) as connection:
        for statement in SEED_STATEMENTS:
            if connection.exec_driver_sql(statement).rowcount < 1:
                raise GateError(f"A seed statement inserted no rows:\n{statement}")
        connection.commit()


def take_snapshot(url: URL) -> dict[str, TableSnapshot]:
    with _connect(url) as connection:
        inspector = inspect(connection)
        quote = connection.dialect.identifier_preparer.quote
        return {
            table: TableSnapshot(
                columns=tuple(column["name"] for column in inspector.get_columns(table)),
                rows=tuple(
                    connection.execute(text(f"SELECT to_jsonb(t) FROM {quote(table)} t")).scalars()
                ),
            )
            for table in inspector.get_table_names()
            if table != "alembic_version"
        }


def find_data_loss(
    before: Mapping[str, TableSnapshot], after: Mapping[str, TableSnapshot]
) -> list[str]:
    """List every base table, column or row that is missing or different after the upgrade."""
    problems = []
    for table, old in sorted(before.items()):
        new = after.get(table)
        if new is None:
            problems.append(f"table {table} is gone ({len(old.rows)} rows)")
            continue
        missing_columns = [name for name in old.columns if name not in new.columns]
        if missing_columns:
            problems.append(f"{table} lost columns: {', '.join(missing_columns)}")
        # New columns are fine, so compare only the columns that exist on both sides.
        shared = [name for name in old.columns if name in new.columns]
        lost = Counter(_row_key(row, shared) for row in old.rows)
        lost.subtract(_row_key(row, shared) for row in new.rows)
        for row, count in sorted(lost.items()):
            if count > 0:
                problems.append(f"{table} lost or changed row: {row}")
    return problems


def _row_key(row: Mapping[str, Any], columns: list[str]) -> str:
    return json.dumps({name: row[name] for name in columns}, sort_keys=True, ensure_ascii=False)


def upgrade_test(plan: MigrationPlan, versions_dir: Path, url: URL, base_app_root: Path) -> None:
    config = alembic_config(versions_dir)
    recreate_database(url)
    with _database_environment(url):
        print(f"Migrating {url.database} to the base head {plan.base_head}", flush=True)
        command.upgrade(config, plan.base_head)
        seed(url, base_app_root)
        before = take_snapshot(url)
        print("Seeded " + ", ".join(f"{name}={len(t.rows)}" for name, t in sorted(before.items())))

        print(f"Upgrading through: {', '.join(plan.new_revisions) or 'no new revisions'}")
        sys.stdout.flush()
        try:
            command.upgrade(config, plan.head)
        except SQLAlchemyError as exc:
            raise GateError(f"The upgrade failed on a database with rows in it: {exc}") from exc

        problems = find_data_loss(before, take_snapshot(url))
        if problems:
            raise GateError("The upgrade destroyed or changed data:\n  " + "\n  ".join(problems))
        try:
            command.check(config)
        except CommandError as exc:
            raise GateError(f"The models and migrations disagree: {exc}") from exc
    print("Every seeded row survived and the schema matches the models.")


def _extract_app(base_commit: str, destination: Path) -> None:
    archive = _git("archive", "--format=tar", base_commit, "app")
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(destination, filter="data")


# --- Command line --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("gate", choices=["lint", "upgrade-test"])
    parser.add_argument(
        "--base",
        default=os.environ.get("MIGRATION_BASE", "origin/main"),
        help="commit to compare with (default: $MIGRATION_BASE or origin/main)",
    )
    args = parser.parse_args()

    try:
        base_commit = resolve_base_commit(args.base)
        print(f"Base commit: {base_commit} (from {args.base})", flush=True)
        plan = build_plan(read_base_versions(base_commit), VERSIONS_DIR)
        if args.gate == "lint":
            lint(plan, VERSIONS_DIR)
        else:
            url = require_test_database(
                os.environ.get("UPGRADE_TEST_DATABASE_URL", DEFAULT_DATABASE_URL)
            )
            with tempfile.TemporaryDirectory() as tmp:
                _extract_app(base_commit, Path(tmp))
                upgrade_test(plan, VERSIONS_DIR, url, Path(tmp))
    except GateError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
