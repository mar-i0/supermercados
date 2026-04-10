"""
Scraper de Dia España.

Estrategia:
  1. Obtiene session_id y cart_id del HTML de la homepage (inyectados por SSR)
  2. Pagina la API de búsqueda: GET /api/v1/search-back/search?q=de&pageSize=30&currentPage=N
  3. Extrae productos de search_items con precios completos

El endpoint requiere los headers session_id y cart_id de una sesión anónima
que se obtiene automáticamente al cargar la homepage.

~4500 productos, ~152 páginas, sin autenticación de usuario.
"""

import asyncio
import logging
import re
import json
from typing import AsyncIterator

import httpx

from .base import BaseScraper, ProductSnapshot

logger = logging.getLogger(__name__)

BASE_URL = "https://www.dia.es"
RATE_LIMIT_SECONDS = 0.5
PAGE_SIZE = 30
# Query con alta cobertura (~4500 de ~9800 en sitemap - el resto son variantes de pack)
SEARCH_QUERY = "de"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-ES,es;q=0.9",
    "Referer": "https://www.dia.es/",
    "x-locale": "es",
}


class DiaClient(BaseScraper):
    """
    Scraper asíncrono para Dia España.

    Obtiene sesión anónima de la homepage y luego pagina
    la API de búsqueda para extraer todo el catálogo.
    """

    supermarket = "dia"

    def __init__(self):
        self._client: httpx.AsyncClient | None = None
        self._session_id: str = ""
        self._cart_id: str = ""

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers=HEADERS,
            timeout=30.0,
            follow_redirects=True,
        )
        await self._init_session()
        return self

    async def __aexit__(self, *_):
        if self._client:
            await self._client.aclose()

    async def _init_session(self):
        """
        Carga la homepage para obtener session_id y cart_id del INITIAL_STATE
        inyectado por el SSR de Vike (vite-plugin-ssr).
        """
        resp = await self._client.get("/")
        html = resp.text

        # El INITIAL_STATE viene inyectado en un <script> como JSON
        # con valores "!undefined" que hay que limpiar
        scripts = re.findall(r'<script[^>]*>([\s\S]+?)</script>', html)
        for script in scripts:
            if "INITIAL_STATE" in script and "session_id" in script:
                cleaned = script.replace('"!undefined"', 'null').replace('!undefined', 'null')
                start = cleaned.find('{')
                if start == -1:
                    continue
                try:
                    data = json.loads(cleaned[start:])
                    state = data.get("INITIAL_STATE", {})
                    ssr_headers = state.get("config", {}).get("ssrHeaders", {})
                    self._session_id = ssr_headers.get("session_id", "")
                    self._cart_id = ssr_headers.get("cart_id", "")
                    logger.info(
                        "[dia] Sesión iniciada: session_id=%s...", self._session_id[:8]
                    )
                    return
                except (json.JSONDecodeError, KeyError):
                    continue

        logger.warning("[dia] No se pudo obtener session_id del HTML")

    def _api_headers(self) -> dict:
        return {
            "session_id": self._session_id,
            "cart_id": self._cart_id,
            "x-locale": "es",
        }

    def _parse_product(self, raw: dict) -> ProductSnapshot | None:
        try:
            prices = raw.get("prices", {})
            price = float(prices.get("price") or 0)
            unit_price = float(prices.get("price_per_unit") or price or 0)
            measure_unit = prices.get("measure_unit", "")
            external_id = str(raw["sku_id"])
            url = raw.get("url", "")

            # La URL tiene el formato: /{categoria}/{subcategoria}/p/{sku}
            parts = url.strip("/").split("/")
            category = parts[0].replace("-", " ").title() if len(parts) > 0 else ""
            subcategory = parts[1].replace("-", " ").title() if len(parts) > 1 else ""

            return ProductSnapshot(
                product_id=f"dia_{external_id}",
                supermarket="dia",
                external_id=external_id,
                name=raw.get("display_name", ""),
                slug=url,
                category_name=raw.get("l1_category_description") or category,
                subcategory_name=raw.get("l2_category_description") or subcategory,
                price=price,
                unit_price=unit_price,
                unit_size=measure_unit,
                is_new=False,
                is_pack="P" in external_id.upper() or raw.get("brand_type") == "pack",
                thumbnail_url=f"{BASE_URL}/product_images/{external_id}/{external_id}_ISO_0_ES.jpg",
                store_id="online",
            )
        except (KeyError, TypeError, ValueError) as e:
            logger.warning("[dia] Error parseando producto %s: %s", raw.get("sku_id"), e)
            return None

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        """Itera todo el catálogo paginando la API de búsqueda."""
        assert self._client, "Usar dentro de 'async with DiaClient()'"

        # Primera llamada para saber cuántas páginas hay
        first = await self._search_page(1)
        pagination = first.get("pagination", {})
        total_pages = pagination.get("total_pages", 1)
        total_items = first.get("total_items", 0)
        logger.info("[dia] %d productos en %d páginas", total_items, total_pages)

        for item in first.get("search_items", []):
            p = self._parse_product(item)
            if p:
                yield p

        for page in range(2, total_pages + 1):
            await asyncio.sleep(RATE_LIMIT_SECONDS)
            data = await self._search_page(page)
            for item in data.get("search_items", []):
                p = self._parse_product(item)
                if p:
                    yield p
            if page % 20 == 0:
                logger.info("[dia] Página %d/%d", page, total_pages)

    async def _search_page(self, page: int) -> dict:
        resp = await self._client.get(
            "/api/v1/search-back/search",
            params={"q": SEARCH_QUERY, "pageSize": PAGE_SIZE, "currentPage": page},
            headers=self._api_headers(),
        )
        resp.raise_for_status()
        return resp.json()
