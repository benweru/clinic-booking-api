"""add required doctor nickname without a default

Revision ID: 0005_doctor_nickname_required
Revises: 0004_drop_patient_email_unique
Create Date: 2026-12-24 21:05:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_doctor_nickname_required"
down_revision: str | Sequence[str] | None = "0004_drop_patient_email_unique"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("doctors", sa.Column("nickname", sa.Text(), nullable=False))


def downgrade() -> None:
    op.drop_column("doctors", "nickname")
