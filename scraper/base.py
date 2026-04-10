"""Clase base para scrapers de supermercados."""

from dataclasses import dataclass
from typing import AsyncIterator


@dataclass
class ProductSnapshot:
    """Producto con precio listo para persistir."""
    # ID global: "{supermarket}_{external_id}"
    product_id: str
    supermarket: str
    external_id: str
    name: str
    slug: str
    category_name: str
    subcategory_name: str
    price: float
    unit_price: float
    unit_size: str
    is_new: bool
    is_pack: bool
    thumbnail_url: str | None
    store_id: str  # warehouse en Mercadona, "online" en otros


class BaseScraper:
    """Interfaz común para todos los scrapers."""

    supermarket: str = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        raise NotImplementedError
        yield  # hace el método un generator
