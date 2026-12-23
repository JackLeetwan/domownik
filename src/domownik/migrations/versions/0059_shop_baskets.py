"""🛍 Zakupy: temporary baskets per shop (Lidl, Rossmann…) that positions of the list are dragged between

Revision ID: 3f7c1b9e5d28
Revises: 6a2d8f4c1e75
Create Date: 2026-12-23 23:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f7c1b9e5d28"
down_revision: str | None = "6a2d8f4c1e75"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "shopping_basket",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    with op.batch_alter_table("shopping_item") as b:
        b.add_column(sa.Column("basket_id", sa.Integer(), nullable=True))
        b.create_foreign_key(
            "fk_shopping_item_basket_id", "shopping_basket", ["basket_id"], ["id"], ondelete="SET NULL"
        )


def downgrade() -> None:
    with op.batch_alter_table("shopping_item") as b:
        b.drop_constraint("fk_shopping_item_basket_id", type_="foreignkey")
        b.drop_column("basket_id")
    op.drop_table("shopping_basket")
