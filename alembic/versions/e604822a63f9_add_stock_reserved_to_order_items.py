"""add stock reserved to order items

Revision ID: e604822a63f9
Revises: 03a6fb9dcd07
Create Date: 2026-12-12 22:22:57.891959

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e604822a63f9"
down_revision: Union[str, Sequence[str], None] = "03a6fb9dcd07"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "order_items",
        sa.Column(
            "stock_reserved",
            sa.Integer(),
            nullable=False,
        ),
    )

    op.create_check_constraint(
        "ck_order_items_stock_reserved",
        "order_items",
        "stock_reserved >= 0 AND stock_reserved <= quantity",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_order_items_stock_reserved",
        "order_items",
        type_="check",
    )

    op.drop_column(
        "order_items",
        "stock_reserved",
    )