from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.db.base import Base, TimestampMixin


class OfferVariant(Base, TimestampMixin):
    __tablename__ = "offer_variants"
    __table_args__ = (
        CheckConstraint("stock_mode IN ('OWN','PARENT','UNLIMITED','UNKNOWN')", name="ck_variant_stock_mode"),
        CheckConstraint("stock >= 0", name="ck_variant_stock"),
        CheckConstraint("price IS NULL OR price > 0", name="ck_variant_price"),
        CheckConstraint("status IN ('ACTIVE','PAUSED','OUT_OF_STOCK','ARCHIVED')", name="ck_variant_status"),
        CheckConstraint("status <> 'ACTIVE' OR (price IS NOT NULL AND stock_mode <> 'UNKNOWN')", name="ck_variant_active"),
        UniqueConstraint("offer_id", "id", name="uq_variant_offer_id"),
        Index("uq_active_variant_combination", "offer_id", "combination_key", unique=True, postgresql_where=text("status = 'ACTIVE'")),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    offer_id: Mapped[int] = mapped_column(ForeignKey("offers.id", ondelete="RESTRICT"), index=True)
    price: Mapped[float | None] = mapped_column(Numeric(12, 2))
    compare_price: Mapped[float | None] = mapped_column(Numeric(12, 2))
    sku: Mapped[str | None] = mapped_column(String(80))
    stock: Mapped[int] = mapped_column(Integer, server_default="0")
    stock_mode: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(16), server_default="PAUSED")
    combination_key: Mapped[str] = mapped_column(Text)
    offer = relationship("Offer", back_populates="variants")
    attribute_values = relationship("AttributeValue", secondary="offer_variant_attribute_values", viewonly=True)


class OfferVariantAttributeValue(Base):
    __tablename__ = "offer_variant_attribute_values"
    variant_id: Mapped[int] = mapped_column(ForeignKey("offer_variants.id", ondelete="CASCADE"), primary_key=True)
    attribute_value_id: Mapped[int] = mapped_column(ForeignKey("attribute_values.id", ondelete="RESTRICT"), primary_key=True)
