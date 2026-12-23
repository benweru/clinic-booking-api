"""The migration gates must reject unsafe revisions, not just accept the current ones."""

import shutil
from pathlib import Path

import pytest
from sqlalchemy import make_url

from scripts.migration_gate import (
    REPO_ROOT,
    VERSIONS_DIR,
    GateError,
    MigrationPlan,
    build_plan,
    lint,
    require_test_database,
    upgrade_test,
)

BASE_VERSIONS = {path.name: path.read_bytes() for path in VERSIONS_DIR.glob("*.py")}
BASE_HEAD = build_plan(BASE_VERSIONS, VERSIONS_DIR).head


@pytest.fixture()
def versions_dir(tmp_path: Path) -> Path:
    return Path(shutil.copytree(VERSIONS_DIR, tmp_path / "versions"))


def _add_revision(
    versions_dir: Path, revision: str, body: str = "pass", parent: object = BASE_HEAD
) -> None:
    (versions_dir / f"{revision}.py").write_text(
        f"from alembic import op\nrevision = {revision!r}\ndown_revision = {parent!r}\n"
        f"def upgrade():\n    {body}\ndef downgrade():\n    pass\n"
    )


def test_plan_lists_new_revisions_in_order(versions_dir: Path) -> None:
    _add_revision(versions_dir, "first")
    _add_revision(versions_dir, "second", parent="first")
    assert build_plan(BASE_VERSIONS, versions_dir) == MigrationPlan(
        base_head=BASE_HEAD, head="second", new_revisions=("first", "second")
    )


def test_plan_rejects_an_edited_base_revision(versions_dir: Path) -> None:
    path = versions_dir / "0001_initial.py"
    path.write_text(path.read_text().replace("sa.Text()", "sa.String()", 1))
    with pytest.raises(GateError, match="0001_initial.py was edited"):
        build_plan(BASE_VERSIONS, versions_dir)


def test_plan_rejects_a_deleted_base_revision(versions_dir: Path) -> None:
    (versions_dir / "0003_patient_history_index.py").unlink()
    with pytest.raises(GateError, match="0003_patient_history_index.py was deleted"):
        build_plan(BASE_VERSIONS, versions_dir)


def test_plan_rejects_multiple_heads(versions_dir: Path) -> None:
    _add_revision(versions_dir, "left")
    _add_revision(versions_dir, "right")
    with pytest.raises(GateError, match="exactly one current head but found 2: left, right"):
        build_plan(BASE_VERSIONS, versions_dir)


def test_plan_rejects_a_branch_below_the_base_head(versions_dir: Path) -> None:
    _add_revision(versions_dir, "branch", parent="0002_idempotency_keys")
    _add_revision(versions_dir, "merge", parent=(BASE_HEAD, "branch"))
    with pytest.raises(GateError, match="merge is a merge revision"):
        build_plan(BASE_VERSIONS, versions_dir)


def test_plan_rejects_a_duplicate_revision_id(versions_dir: Path) -> None:
    _add_revision(versions_dir, "copy")
    shutil.copy(versions_dir / "copy.py", versions_dir / "copy_again.py")
    with pytest.raises(GateError, match="present more than once"):
        build_plan(BASE_VERSIONS, versions_dir)


@pytest.mark.parametrize(
    ("body", "rule"),
    [
        (
            "op.create_index('ix_unsafe', 'appointments', ['status'])",
            "require-concurrent-index-creation",
        ),
        ("op.drop_column('appointments', 'cancellation_reason')", "ban-drop-column"),
        (
            "op.create_index('ix_unsafe', 'appointments', ['status'],"
            " postgresql_concurrently=True)",
            "ban-concurrent-index-creation-in-transaction",
        ),
    ],
)
def test_lint_rejects_unsafe_sql(
    versions_dir: Path, capfd: pytest.CaptureFixture[str], body: str, rule: str
) -> None:
    _add_revision(versions_dir, "unsafe", body)
    with pytest.raises(GateError, match="Squawk rejected"):
        lint(build_plan(BASE_VERSIONS, versions_dir), versions_dir)
    assert rule in capfd.readouterr().out


def test_lint_accepts_a_concurrent_index_in_an_autocommit_block(versions_dir: Path) -> None:
    _add_revision(
        versions_dir,
        "safe",
        "with op.get_context().autocommit_block():\n"
        "        op.create_index('ix_safe', 'appointments', ['status'],"
        " postgresql_concurrently=True, if_not_exists=True)",
    )
    lint(build_plan(BASE_VERSIONS, versions_dir), versions_dir)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            "op.execute(\"DELETE FROM appointments WHERE status = 'cancelled'\")",
            "appointments lost or changed row",
        ),
        (
            "op.execute(\"UPDATE idempotency_keys SET response_body = '{}'\")",
            "idempotency_keys lost or changed row",
        ),
        (
            "op.drop_column('doctors', 'specialty')",
            "doctors lost columns: specialty",
        ),
        (
            "op.execute('CREATE UNIQUE INDEX uq_bad ON appointments (doctor_id, start_time)')",
            "failed on a database with rows in it",
        ),
        (
            "op.execute('ALTER TABLE appointments ADD COLUMN not_in_models int')",
            "models and migrations disagree",
        ),
        ("op.execute('ANALYZE appointments')", None),
    ],
)
def test_upgrade_test_accepts_only_revisions_that_preserve_rows(
    versions_dir: Path, test_db_url: str, body: str, message: str | None
) -> None:
    _add_revision(versions_dir, "candidate", body)
    plan = build_plan(BASE_VERSIONS, versions_dir)
    url = make_url(test_db_url).set(database="clinic_migration_gate_test")
    if message is None:
        upgrade_test(plan, versions_dir, url, REPO_ROOT)
    else:
        with pytest.raises(GateError, match=message):
            upgrade_test(plan, versions_dir, url, REPO_ROOT)


@pytest.mark.parametrize("name", ["clinic", "clinic_test_backup", ""])
def test_upgrade_test_refuses_other_databases(name: str) -> None:
    with pytest.raises(GateError, match="must end with '_test'"):
        require_test_database(f"postgresql://postgres@localhost:1/{name}")
