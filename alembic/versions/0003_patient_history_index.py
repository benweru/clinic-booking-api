"""add composite index for patient appointment history

Revision ID: 0003_patient_history_index
Revises: 0002_idempotency_keys
Create Date: 2026-12-23 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_patient_history_index"
down_revision: str | Sequence[str] | None = "0002_idempotency_keys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_appointments_patient_start_id",
        "appointments",
        ["patient_id", sa.text("start_time DESC"), sa.text("id DESC")],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_appointments_patient_start_id", table_name="appointments")
