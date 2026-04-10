"""
Modelos SQLAlchemy.

products         → catálogo de productos (id global = "{supermarket}_{external_id}")
price_snapshots  → histórico de precios por tienda y fecha de captura
"""

from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class Product(Base):
    __tablename__ = "products"

    # ID global: "{supermarket}_{external_id}", e.g. "mercadona_12345"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    supermarket: Mapped[str] = mapped_column(String, nullable=False, index=True)
    external_id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    slug: Mapped[str] = mapped_column(String, default="")
    category_name: Mapped[str] = mapped_column(String, nullable=False)
    subcategory_name: Mapped[str] = mapped_column(String, nullable=False)
    unit_size: Mapped[str] = mapped_column(String, default="")
    is_new: Mapped[bool] = mapped_column(Boolean, default=False)
    is_pack: Mapped[bool] = mapped_column(Boolean, default=False)
    thumbnail_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    snapshots: Mapped[List["PriceSnapshot"]] = relationship(
        back_populates="product", lazy="select"
    )


class PriceSnapshot(Base):
    __tablename__ = "price_snapshots"
    __table_args__ = (
        # Un snapshot por (producto, tienda, día)
        UniqueConstraint("product_id", "store_id", "captured_date", name="uq_snapshot"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[str] = mapped_column(
        String, ForeignKey("products.id"), nullable=False, index=True
    )
    # store_id: para Mercadona es el warehouse (bcn1, mad1…),
    # para otros supermercados puede ser "online" o el código de tienda
    store_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    unit_price: Mapped[float] = mapped_column(Float, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    captured_date: Mapped[str] = mapped_column(String, nullable=False, index=True)

    product: Mapped["Product"] = relationship(back_populates="snapshots")  # type: ignore[assignment]
