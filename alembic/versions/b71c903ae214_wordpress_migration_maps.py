"""Create persistent WordPress migration maps.

Revision ID: b71c903ae214
Revises: e604822a63f9
"""

from alembic import op
import sqlalchemy as sa


revision = "b71c903ae214"
down_revision = "e604822a63f9"
branch_labels = None
depends_on = None


MAPS = (
    ("wordpress_user_map", "user_id", "users"),
    ("wordpress_store_map", "store_id", "stores"),
    ("wordpress_category_map", "category_id", "categories"),
    ("wordpress_brand_map", "brand_id", "brands"),
    ("wordpress_product_map", "product_id", "products"),
    ("wordpress_offer_map", "offer_id", "offers"),
)


def upgrade():
    for table, column, target in MAPS:

        op.execute(sa.text(f"""
            CREATE TABLE IF NOT EXISTS {table} (
                wordpress_id BIGINT PRIMARY KEY,
                {column} INTEGER NOT NULL UNIQUE
                    REFERENCES {target}(id)
                    ON DELETE RESTRICT,
                migrated_at TIMESTAMPTZ
                    NOT NULL DEFAULT now()
            )
        """))

    op.create_table(
        "wordpress_catalog_issues",

        sa.Column(
            "wordpress_id",
            sa.BigInteger(),
            nullable=False,
        ),

        sa.Column(
            "issue_code",
            sa.String(80),
            nullable=False,
        ),

        sa.Column(
            "details",
            sa.Text(),
            nullable=True,
        ),

        sa.Column(
            "resolved",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),

        sa.PrimaryKeyConstraint(
            "wordpress_id",
            "issue_code",
        ),
    )


def downgrade():
    connection = op.get_bind()

    tables = [
        "wordpress_catalog_issues",
        *[table for table, _, _ in MAPS],
    ]

    for table in tables:
        count = connection.execute(
            sa.text(f"SELECT COUNT(*) FROM {table}")
        ).scalar_one()

        if count:
            raise RuntimeError(
                f"Cannot downgrade: {table} "
                f"contains migration records."
            )

    op.drop_table("wordpress_catalog_issues")

    for table, _, _ in reversed(MAPS):
        op.drop_table(table)