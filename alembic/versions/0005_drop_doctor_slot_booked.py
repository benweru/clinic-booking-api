"""drop the doctor slot unique index

Revision ID: 0005_drop_doctor_slot_booked
Revises: 0004_drop_patient_email_unique
Create Date: 2026-12-24 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_drop_doctor_slot_booked"
down_revision: str | Sequence[str] | None = "0004_drop_patient_email_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("uq_doctor_slot_booked", table_name="appointments")


def downgrade() -> None:
    op.create_index(
        "uq_doctor_slot_booked",
        "appointments",
        ["doctor_id", "start_time"],
        unique=True,
        postgresql_where=sa.text("status = 'booked'"),
    )
