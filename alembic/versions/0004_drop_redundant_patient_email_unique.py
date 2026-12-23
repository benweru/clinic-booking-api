"""drop redundant case-sensitive patient email unique constraint

Revision ID: 0004_drop_patient_email_unique
Revises: 0003_patient_history_index
Create Date: 2026-12-23 23:15:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004_drop_patient_email_unique"
down_revision: str | Sequence[str] | None = "0003_patient_history_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_patients_email", "patients", type_="unique")


def downgrade() -> None:
    op.create_unique_constraint("uq_patients_email", "patients", ["email"])
