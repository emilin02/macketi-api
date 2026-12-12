
"""add order number sequence

Revision ID: 03a6fb9dcd07
Revises: 8e0eafeec0a0
"""

from typing import Sequence, Union

from alembic import op


revision: str = "03a6fb9dcd07"

down_revision: Union[str, Sequence[str], None] = "8e0eafeec0a0"

branch_labels: Union[str, Sequence[str], None] = None

depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Crear secuencia de números de pedidos."""

    op.execute("""
        CREATE SEQUENCE order_number_seq
        START WITH 1
        INCREMENT BY 1
        NO CYCLE;
    """)


def downgrade() -> None:
    """Eliminar secuencia de números de pedidos."""

    op.execute("""
        DROP SEQUENCE IF EXISTS order_number_seq;
    """)
