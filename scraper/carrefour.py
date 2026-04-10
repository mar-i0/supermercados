"""
Scraper de Carrefour España.

Estrategia (descubierta por interceptación de red):
  1. Playwright lanza Google Chrome real (channel="chrome") en headless.
     Chromium sin canal falla ante el WAF de Cloudflare.
  2. Se navega a la homepage del supermercado para que Cloudflare emita cookies.
  3. Para cada categoría, se navega a su URL con ?offset=N para paginar.
     Los productos vienen inyectados por SSR en window.__INITIAL_STATE__
     (Nuxt.js), por lo que NO hacen falta llamadas extra a la API.
  4. Se extrae productCardList.results.items de __INITIAL_STATE__.

URL de categoría:
  https://www.carrefour.es/supermercado/{slug}/{cat_id}/c?offset={offset}

Estructura de producto (campo por campo de la API real):
  {
    "product_id": "520661336",          # ID externo único
    "sku_id": "1895370000",
    "name": "Cerveza Mahou clásica lata 50 cl.",
    "price": "1,24 €",                  # string → float
    "price_per_unit": "2,48 €",
    "measure_unit": "l",
    "brand": "MAHOU",
    "images": {"desktop": "https://...", "mobile": "..."},
    "url": "/supermercado/.../R-520661336/p"
  }

Requiere: pip install playwright && playwright install chrome
  (o que Google Chrome esté instalado en el sistema)
"""

import asyncio
import logging
import re
from typing import AsyncIterator

from .base import BaseScraper, ProductSnapshot

logger = logging.getLogger(__name__)

BASE_URL = "https://www.carrefour.es"
PAGE_SIZE = 24
RATE_LIMIT_SECONDS = 1.0  # entre páginas de la misma categoría

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Categorías principales del supermercado Carrefour
# Formato: (nombre_legible, slug_url, cat_id)
CATEGORIES = [
    ("Frescos",               "frescos",               "cat20002"),
    ("La Despensa",           "la-despensa",           "cat20001"),
    ("Bebidas",               "bebidas",               "cat20003"),
    ("Droguería y Limpieza",  "drogueria-y-limpieza",  "cat20005"),
    ("Perfumería e Higiene",  "perfumeria-e-higiene",  "cat20004"),
    ("Congelados",            "congelados",            "cat21449123"),
    ("Bebé",                  "bebe",                  "cat20006"),
    ("Mascotas",              "mascotas",              "cat20007"),
    ("Parafarmacia",          "parafarmacia",          "cat20008"),
]

# JS que extrae productos y paginación del estado SSR
_EXTRACT_JS = """() => {
    const s = window.__INITIAL_STATE__ || {};
    const results = (s.productCardList || {}).results || {};
    const items = results.items || [];
    const pag = results.pagination || {};
    return {
        items: items,
        total_results: results.total_results || pag.total_results || 0,
        page_size: pag.page_size || 24,
        offset: pag.offset || 0
    };
}"""


def _parse_price(price_str: str) -> float:
    """Convierte '1,24 €' → 1.24"""
    if not price_str:
        return 0.0
    cleaned = re.sub(r"[€\s\xa0]", "", str(price_str)).replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _parse_product(
    raw: dict, category_name: str
) -> ProductSnapshot | None:
    """Convierte un item crudo del INITIAL_STATE en ProductSnapshot."""
    try:
        external_id = str(raw.get("product_id") or raw.get("sku_id") or "")
        name = str(raw.get("name") or "")
        if not external_id or not name:
            return None

        price = _parse_price(raw.get("price") or raw.get("app_price"))
        unit_price = _parse_price(raw.get("price_per_unit") or raw.get("app_price_per_unit")) or price
        unit_size = str(raw.get("measure_unit") or "")

        images = raw.get("images") or {}
        thumbnail = images.get("desktop") or images.get("mobile")

        return ProductSnapshot(
            product_id=f"carrefour_{external_id}",
            supermarket="carrefour",
            external_id=external_id,
            name=name,
            slug=raw.get("url") or f"/p/{external_id}",
            category_name=category_name,
            subcategory_name="",
            price=price,
            unit_price=unit_price,
            unit_size=unit_size,
            is_new=False,
            is_pack=int(raw.get("sell_pack_unit") or 1) > 1,
            thumbnail_url=thumbnail,
            store_id="online",
        )
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("[carrefour] Error parseando producto %s: %s", raw.get("product_id"), e)
        return None


class CarrefourClient(BaseScraper):
    """
    Scraper asíncrono para Carrefour España.

    Usa Google Chrome (headless) para pasar el WAF de Cloudflare y extrae
    productos del estado SSR inyectado por Nuxt.js en cada página de categoría.

    Requiere Google Chrome instalado en el sistema.
    """

    supermarket = "carrefour"

    def __init__(self, headless: bool = True):
        self._headless = headless
        self._playwright = None
        self._browser = None
        self._page = None

    async def __aenter__(self):
        try:
            from playwright.async_api import async_playwright  # noqa: F401
        except ImportError:
            raise RuntimeError(
                "playwright no está instalado. "
                "Ejecuta: pip install playwright && playwright install chrome"
            )

        from playwright.async_api import async_playwright

        logger.info("[carrefour] Iniciando Chrome (headless=%s)...", self._headless)
        self._playwright = await async_playwright().start()

        # channel="chrome" usa Google Chrome instalado en el sistema.
        # Chromium sin canal es detectado como bot por Cloudflare.
        self._browser = await self._playwright.chromium.launch(
            channel="chrome",
            headless=self._headless,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = await self._browser.new_context(
            user_agent=USER_AGENT,
            locale="es-ES",
            extra_http_headers={"Accept-Language": "es-ES,es;q=0.9"},
        )
        # Eliminar la señal de webdriver que delata a los bots
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )

        self._page = await context.new_page()

        logger.info("[carrefour] Cargando homepage para inicializar sesión...")
        await self._page.goto(
            f"{BASE_URL}/supermercado",
            wait_until="domcontentloaded",
            timeout=60_000,
        )
        await self._page.wait_for_timeout(2_000)
        logger.info("[carrefour] Sesión lista.")
        return self

    async def __aexit__(self, *_):
        if self._page:
            await self._page.context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    async def _load_page(self, url: str) -> dict:
        """Carga una URL de categoría y extrae los datos del estado SSR."""
        await self._page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await self._page.wait_for_timeout(2_000)
        return await self._page.evaluate(_EXTRACT_JS)

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        assert self._page, "Usar dentro de 'async with CarrefourClient()'"

        seen: set[str] = set()
        total_count = 0

        for cat_name, cat_slug, cat_id in CATEGORIES:
            cat_url = f"{BASE_URL}/supermercado/{cat_slug}/{cat_id}/c"
            logger.info("[carrefour] Categoría: %s (%s)", cat_name, cat_id)

            # Primera página (SSR sin offset)
            data = await self._load_page(cat_url)
            total = data.get("total_results") or 0
            ps = data.get("page_size") or PAGE_SIZE
            pages = (total + ps - 1) // ps if total > 0 else 1

            logger.info(
                "[carrefour]   %d productos en %d páginas", total, pages
            )

            for raw in data.get("items") or []:
                p = _parse_product(raw, cat_name)
                if p and p.external_id not in seen:
                    seen.add(p.external_id)
                    total_count += 1
                    yield p

            # Páginas 2 en adelante
            for page_idx in range(1, pages):
                await asyncio.sleep(RATE_LIMIT_SECONDS)
                offset = page_idx * ps
                data = await self._load_page(f"{cat_url}?offset={offset}")
                for raw in data.get("items") or []:
                    p = _parse_product(raw, cat_name)
                    if p and p.external_id not in seen:
                        seen.add(p.external_id)
                        total_count += 1
                        yield p
                if page_idx % 10 == 0:
                    logger.info(
                        "[carrefour]   Página %d/%d — %d productos únicos acumulados",
                        page_idx, pages, total_count,
                    )

        logger.info("[carrefour] Total: %d productos únicos", total_count)
