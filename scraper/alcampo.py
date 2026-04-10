"""
Scraper de Alcampo España (compraonline.alcampo.es).

Estrategia:
  API REST pública sin autenticación en compraonline.alcampo.es/api/.
  No requiere Playwright ni cookies especiales.

Endpoint principal:
  GET /api/webproductpagews/v5/product-pages
    ?decoratedOnly=true
    &limit=50
    &offset=N
    &regionId=ac90d761-9d58-4918-a37d-dd14e1ce384a   ← región Madrid (default)
    &categoryId={categoryId}

Nota sobre el límite:
  La API devuelve un máximo de 300 productos por categoría.
  Se obtienen las 28 categorías top-level de la propia API y se pagina
  cada una con offset. La deduplicación por productId elimina solapamientos
  entre categorías.

Estructura de producto:
  {
    "productId": "b26033aa-...",
    "product": {
      "retailerProductId": "50743",
      "name": "ESMIAGUA Agua mineral botella 1.5L pack 6",
      "brand": "ESMIAGUA",
      "price": {"amount": "1.80", "currency": "EUR"},
      "unitPrice": {"price": {"amount": "0.20"}, "unit": "fop.price.per.litre"},
      "image": {"src": "https://www.compraonline.alcampo.es/images-v3/.../300x300.jpg"},
      "packSizeDescription": "9000ml"
    }
  }
"""

import asyncio
import logging
from typing import AsyncIterator

import httpx

from .base import BaseScraper, ProductSnapshot

logger = logging.getLogger(__name__)

BASE_URL = "https://www.compraonline.alcampo.es"
API_BASE = f"{BASE_URL}/api"
REGION_ID = "ac90d761-9d58-4918-a37d-dd14e1ce384a"  # Madrid/default
PAGE_SIZE = 50
MAX_PER_CATEGORY = 300  # límite duro de la API
RATE_LIMIT_SECONDS = 0.3

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "es-ES,es;q=0.9",
    "Origin": BASE_URL,
    "Referer": BASE_URL + "/",
}


def _parse_unit(unit_str: str) -> str:
    """Limpia 'fop.price.per.litre' → 'l'"""
    mapping = {
        "litre": "l",
        "kg": "kg",
        "100g": "100g",
        "100ml": "100ml",
        "unit": "ud",
    }
    key = unit_str.split(".")[-1] if "." in unit_str else unit_str
    return mapping.get(key, key)


def _parse_product(raw: dict, category_name: str) -> ProductSnapshot | None:
    """Convierte un item crudo de la API de Alcampo en ProductSnapshot."""
    try:
        p = raw.get("product") or raw
        external_id = str(p.get("retailerProductId") or p.get("productId") or "")
        name = str(p.get("name") or "")
        if not external_id or not name:
            return None

        price_obj = p.get("price") or {}
        price = float(price_obj.get("amount") or 0)

        unit_p = p.get("unitPrice") or {}
        unit_price_obj = unit_p.get("price") or {}
        unit_price = float(unit_price_obj.get("amount") or 0) or price
        unit_size = _parse_unit(unit_p.get("unit") or "")

        img = p.get("image") or {}
        thumbnail = img.get("src")

        return ProductSnapshot(
            product_id=f"alcampo_{external_id}",
            supermarket="alcampo",
            external_id=external_id,
            name=name,
            slug=f"/p/{external_id}",
            category_name=category_name,
            subcategory_name="",
            price=price,
            unit_price=unit_price,
            unit_size=unit_size,
            is_new=False,
            is_pack=bool(p.get("packSizeDescription")),
            thumbnail_url=thumbnail,
            store_id="online",
        )
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("[alcampo] Error parseando producto %s: %s", raw.get("productId"), e)
        return None


class AlcampoClient(BaseScraper):
    """Scraper asíncrono para Alcampo España."""

    supermarket = "alcampo"

    def __init__(self):
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers=HEADERS,
            timeout=30.0,
            follow_redirects=True,
        )
        return self

    async def __aexit__(self, *_):
        if self._client:
            await self._client.aclose()

    async def _get(self, path: str, params: dict) -> dict:
        resp = await self._client.get(f"/api{path}", params=params)
        resp.raise_for_status()
        return resp.json()

    async def _get_categories(self) -> list[dict]:
        """Obtiene las categorías top-level de la propia API."""
        data = await self._get(
            "/webproductpagews/v5/product-pages",
            {"decoratedOnly": "true", "limit": 1, "regionId": REGION_ID},
        )
        return data.get("categories", [])

    async def _fetch_page(self, category_id: str, offset: int) -> dict:
        return await self._get(
            "/webproductpagews/v5/product-pages",
            {
                "decoratedOnly": "true",
                "limit": PAGE_SIZE,
                "offset": offset,
                "regionId": REGION_ID,
                "categoryId": category_id,
            },
        )

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        assert self._client, "Usar dentro de 'async with AlcampoClient()'"

        categories = await self._get_categories()
        logger.info("[alcampo] %d categorías encontradas", len(categories))

        seen: set[str] = set()
        total_count = 0

        for cat in categories:
            cat_name = cat.get("name", "")
            cat_id = cat.get("categoryId", "")
            if not cat_id:
                continue

            # Primera página
            data = await self._fetch_page(cat_id, 0)
            total = min(data.get("totalProducts") or 0, MAX_PER_CATEGORY)
            pages = (total + PAGE_SIZE - 1) // PAGE_SIZE if total > 0 else 0

            if total == 0:
                continue

            logger.info("[alcampo] %s: %d productos", cat_name, total)

            def yield_from(d: dict):
                nonlocal total_count
                for group in d.get("productGroups") or []:
                    for raw in group.get("products") or []:
                        pid = str((raw.get("product") or raw).get("retailerProductId") or "")
                        if pid and pid not in seen:
                            seen.add(pid)
                            p = _parse_product(raw, cat_name)
                            if p:
                                total_count += 1
                                return p
                return None

            # Primera página
            for group in data.get("productGroups") or []:
                for raw in group.get("products") or []:
                    pid = str((raw.get("product") or raw).get("retailerProductId") or "")
                    if pid and pid not in seen:
                        seen.add(pid)
                        p = _parse_product(raw, cat_name)
                        if p:
                            total_count += 1
                            yield p

            # Páginas siguientes
            for page_idx in range(1, pages):
                await asyncio.sleep(RATE_LIMIT_SECONDS)
                offset = page_idx * PAGE_SIZE
                try:
                    page_data = await self._fetch_page(cat_id, offset)
                    for group in page_data.get("productGroups") or []:
                        for raw in group.get("products") or []:
                            pid = str((raw.get("product") or raw).get("retailerProductId") or "")
                            if pid and pid not in seen:
                                seen.add(pid)
                                p = _parse_product(raw, cat_name)
                                if p:
                                    total_count += 1
                                    yield p
                except httpx.HTTPError as e:
                    logger.error("[alcampo] Error cat=%s offset=%d: %s", cat_name, offset, e)
                    continue

        logger.info("[alcampo] Total: %d productos únicos", total_count)
