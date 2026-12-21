"""⚖️ Sylwetka: more circumferences in a measurement – shoulders, forearm, calf, neck and hips

Revision ID: 6a2d8f4c1e75
Revises: 8e4b2d6f1a93
Create Date: 2026-12-21 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6a2d8f4c1e75"
down_revision: str | None = "8e4b2d6f1a93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = ("shoulders", "forearm", "calf", "neck", "hips")


def upgrade() -> None:
    with op.batch_alter_table("body_check") as t:
        for c in COLUMNS:
            t.add_column(sa.Column(c, sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("body_check") as t:
        for c in COLUMNS:
            t.drop_column(c)
