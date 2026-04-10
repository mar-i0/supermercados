"""
Cliente de la API interna de Mercadona.

Mercadona usa una API JSON no documentada para su tienda online en
tienda.mercadona.es. No requiere autenticación.

Endpoints usados:
  GET /api/categories/?lang=es&wh={warehouse}
    → árbol completo de categorías

  GET /api/categories/{category_id}/?lang=es&wh={warehouse}
    → productos de esa categoría con precios

Warehouses válidos: bcn1, vlc1, mad1, sev1, bil1, alc1, mlg1, val1, zar1, gra1, mur1, pam1
"""

import asyncio
import logging
from typing import AsyncIterator

import httpx

from .base import BaseScraper, ProductSnapshot

logger = logging.getLogger(__name__)

BASE_URL = "https://tienda.mercadona.es/api"
DEFAULT_WAREHOUSE = "bcn1"
RATE_LIMIT_SECONDS = 0.5

WAREHOUSES = ["bcn1", "vlc1", "mad1", "sev1", "bil1", "alc1", "mlg1", "val1", "zar1", "gra1", "mur1", "pam1"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-ES,es;q=0.9",
    "Origin": "https://tienda.mercadona.es",
    "Referer": "https://tienda.mercadona.es/",
}


def _parse_product(
    raw: dict,
    category_name: str,
    subcategory_name: str,
    warehouse: str,
) -> ProductSnapshot | None:
    """Extrae los campos relevantes de un producto crudo de la API."""
    try:
        display = raw.get("display_data") or raw
        price_info = raw.get("price_instructions", {})

        price = float(price_info.get("unit_price") or price_info.get("bulk_price") or 0)
        unit_price = float(price_info.get("reference_price") or price or 0)
        unit_size = price_info.get("reference_format", "")

        photos = raw.get("photos", [])
        thumbnail = photos[0].get("zoom") if photos else None

        external_id = str(raw["id"])

        return ProductSnapshot(
            product_id=f"mercadona_{external_id}",
            supermarket="mercadona",
            external_id=external_id,
            name=raw["display_name"],
            slug=raw.get("slug", ""),
            category_name=category_name,
            subcategory_name=subcategory_name,
            price=price,
            unit_price=unit_price,
            unit_size=unit_size,
            is_new=bool(display.get("is_new")),
            is_pack=bool(raw.get("is_pack")),
            thumbnail_url=thumbnail,
            store_id=warehouse,
        )
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("Error parseando producto %s: %s", raw.get("id"), e)
        return None


class MercadonaClient(BaseScraper):
    """Cliente asíncrono para la API interna de Mercadona."""

    supermarket = "mercadona"

    def __init__(self, warehouse: str = DEFAULT_WAREHOUSE):
        self.warehouse = warehouse
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(headers=HEADERS, timeout=30.0)
        return self

    async def __aexit__(self, *_):
        if self._client:
            await self._client.aclose()

    def _params(self) -> dict:
        return {"lang": "es", "wh": self.warehouse}

    async def _get(self, path: str) -> dict:
        assert self._client, "Usar dentro de 'async with MercadonaClient()'"
        resp = await self._client.get(f"{BASE_URL}{path}", params=self._params())
        resp.raise_for_status()
        return resp.json()

    async def get_categories(self) -> list[dict]:
        data = await self._get("/categories/")
        return data.get("results", [])

    async def get_category_products(
        self, category_name: str, category: dict
    ) -> list[ProductSnapshot]:
        """
        La API tiene 3 niveles:
          super-categoría → categoría → sub-categoría (con products[])
        """
        await asyncio.sleep(RATE_LIMIT_SECONDS)
        try:
            data = await self._get(f"/categories/{category['id']}/")
        except httpx.HTTPError as e:
            logger.error("Error en categoría %s: %s", category["id"], e)
            return []

        products = []
        for subcat in data.get("categories", []):
            for raw in subcat.get("products", []):
                p = _parse_product(
                    raw,
                    category_name=category_name,
                    subcategory_name=subcat.get("name", ""),
                    warehouse=self.warehouse,
                )
                if p:
                    products.append(p)
        return products

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        categories = await self.get_categories()
        logger.info("[mercadona/%s] %d categorías", self.warehouse, len(categories))

        for cat in categories:
            cat_name = cat.get("name", "")
            logger.info("  '%s' (%d subcategorías)", cat_name, len(cat.get("categories", [])))
            for sub in cat.get("categories", []):
                for p in await self.get_category_products(cat_name, sub):
                    yield p
