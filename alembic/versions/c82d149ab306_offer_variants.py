"""Add offer variants and order snapshots.

Revision ID: c82d149ab306
Revises: b71c903ae214
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = 'c82d149ab306'
down_revision = 'b71c903ae214'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('offers', sa.Column('requires_variant', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table('offer_variants',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('offer_id', sa.Integer(), sa.ForeignKey('offers.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('price', sa.Numeric(12,2), nullable=True),
        sa.Column('compare_price', sa.Numeric(12,2)),
        sa.Column('sku', sa.String(80)),
        sa.Column('stock', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('stock_mode', sa.String(12), nullable=False),
        sa.Column('status', sa.String(16), nullable=False, server_default='PAUSED'),
        sa.Column('combination_key', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("stock_mode IN ('OWN','PARENT','UNLIMITED','UNKNOWN')", name='ck_variant_stock_mode'),
        sa.CheckConstraint('stock >= 0', name='ck_variant_stock'),
        sa.CheckConstraint('price IS NULL OR price > 0', name='ck_variant_price'),
        sa.CheckConstraint("status IN ('ACTIVE','PAUSED','OUT_OF_STOCK','ARCHIVED')", name='ck_variant_status'),
        sa.CheckConstraint("status <> 'ACTIVE' OR (price IS NOT NULL AND stock_mode <> 'UNKNOWN')", name='ck_variant_active'),
        sa.UniqueConstraint('offer_id','id', name='uq_variant_offer_id'))
    op.create_index('ix_offer_variants_offer_id','offer_variants',['offer_id'])
    op.create_index('uq_active_variant_combination','offer_variants',['offer_id','combination_key'],unique=True,postgresql_where=sa.text("status = 'ACTIVE'"))
    op.create_table('offer_variant_attribute_values',
        sa.Column('variant_id', sa.Integer(), sa.ForeignKey('offer_variants.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('attribute_value_id',sa.Integer(),sa.ForeignKey('attribute_values.id',ondelete='RESTRICT'),primary_key=True))
    op.create_table('wordpress_variation_map',
        sa.Column('wordpress_id',sa.BigInteger(),primary_key=True),
        sa.Column('variant_id',sa.Integer(),sa.ForeignKey('offer_variants.id',ondelete='RESTRICT'),nullable=False,unique=True),
        sa.Column('migrated_at',sa.DateTime(timezone=True),nullable=False,server_default=sa.func.now()))
    op.add_column('order_items',sa.Column('variant_id',sa.Integer(),nullable=True))
    op.add_column('order_items',sa.Column('variant_attributes',postgresql.JSONB(),nullable=True))
    op.add_column('order_items',sa.Column('stock_reserved_from',sa.String(12),nullable=False,server_default='OFFER'))
    op.create_check_constraint('ck_order_items_stock_source','order_items',"stock_reserved_from IN ('OFFER','VARIANT') AND (stock_reserved_from <> 'VARIANT' OR variant_id IS NOT NULL)")
    op.create_foreign_key('fk_order_items_offer_variant','order_items','offer_variants',['offer_id','variant_id'],['offer_id','id'],ondelete='RESTRICT')
    op.create_index('ix_order_items_variant_id','order_items',['variant_id'])


def downgrade():
    c=op.get_bind()
    if c.execute(sa.text('SELECT count(*) FROM offer_variants')).scalar_one() or c.execute(sa.text('SELECT count(*) FROM offers WHERE requires_variant')).scalar_one():
        raise RuntimeError('Cannot downgrade while variant data exists')
    op.drop_index('ix_order_items_variant_id',table_name='order_items')
    op.drop_constraint('fk_order_items_offer_variant','order_items',type_='foreignkey')
    op.drop_constraint('ck_order_items_stock_source','order_items',type_='check')
    for col in ('stock_reserved_from','variant_attributes','variant_id'):
        op.drop_column('order_items',col)
    op.drop_table('wordpress_variation_map')
    op.drop_table('offer_variant_attribute_values')
    op.drop_table('offer_variants')
    op.drop_column('offers','requires_variant')
