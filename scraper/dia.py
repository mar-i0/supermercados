"""
Scraper de Dia España.

Estrategia (descubierta por interceptación de red):
  1. Playwright lanza Google Chrome real (channel="chrome") en headless.
  2. Se navega a la homepage para inicializar la sesión.
  3. Para cada página de búsqueda (/search?q=de&page=N), los productos
     vienen inyectados por SSR (Vike) en el HTML — no se necesitan
     llamadas adicionales a la API ni gestión manual de sesión.
  4. Se extraen productos del DOM con el selector .search-product-card.

URL de búsqueda:
  https://www.dia.es/search?q=de&page=N

Estructura de producto (DOM):
  href  → /{cat}/{subcat}/p/{sku_id}   (categoría + ID)
  .search-product-card__product-name   → nombre
  .search-product-card__active-price   → "3,95 €"
  .search-product-card__price-per-unit → "(5,27 €/100 ML.)"
  img[src]                             → /product_images/{id}/{id}_ISO_0_ES.jpg

~4500 productos, ~153 páginas.
Requiere: pip install playwright && playwright install chrome
"""

import asyncio
import logging
import re
from typing import AsyncIterator

from .base import BaseScraper, ProductSnapshot

logger = logging.getLogger(__name__)

BASE_URL = "https://www.dia.es"
SEARCH_QUERY = "de"
RATE_LIMIT_SECONDS = 0.5

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# JS que extrae datos de producto del DOM de la página de búsqueda
_EXTRACT_PRODUCTS_JS = """() => {
    const cards = document.querySelectorAll('.search-product-card');
    return Array.from(cards).map(card => {
        const link = card.querySelector('a[href*="/p/"]');
        const href = link ? link.getAttribute('href') : '';

        const name = card.querySelector('.search-product-card__product-name')
            ?.textContent.trim() || '';
        const priceText = card.querySelector('.search-product-card__active-price')
            ?.textContent.trim() || '';
        const unitText = card.querySelector('.search-product-card__price-per-unit')
            ?.textContent.trim() || '';

        const img = card.querySelector('img');
        const imgSrc = img ? (img.getAttribute('src') || '') : '';

        return {href, name, priceText, unitText, imgSrc};
    });
}"""


def _parse_price(text: str) -> float:
    """'3,95\xa0€' → 3.95"""
    cleaned = re.sub(r"[€\s\xa0]", "", str(text)).replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _parse_unit_price(text: str) -> tuple[float, str]:
    """'(5,27 €/100 ML.)' → (5.27, '100 ML.')"""
    m = re.search(r"([\d,.]+)\s*€\s*/\s*(.+?)[\s)]*$", text.strip("() "))
    if m:
        try:
            price = float(m.group(1).replace(",", "."))
            unit = m.group(2).strip().rstrip(")")
            return price, unit
        except ValueError:
            pass
    return 0.0, ""


def _parse_product(raw: dict) -> ProductSnapshot | None:
    try:
        href = raw.get("href", "")
        # href: /{cat}/{subcat}/p/{sku_id}
        parts = href.strip("/").split("/")
        if "p" not in parts:
            return None
        p_idx = parts.index("p")
        external_id = parts[p_idx + 1] if p_idx + 1 < len(parts) else ""
        category = parts[0].replace("-", " ").title() if p_idx > 0 else ""
        subcategory = parts[1].replace("-", " ").title() if p_idx > 1 else ""

        if not external_id:
            return None

        name = raw.get("name", "").strip()
        if not name:
            return None

        price = _parse_price(raw.get("priceText", ""))
        unit_price, unit_size = _parse_unit_price(raw.get("unitText", ""))
        if not unit_price:
            unit_price = price

        img_src = raw.get("imgSrc", "").split("?")[0]  # quitar ?imwidth=...
        if img_src.startswith("/"):
            thumbnail = BASE_URL + img_src
        else:
            thumbnail = f"{BASE_URL}/product_images/{external_id}/{external_id}_ISO_0_ES.jpg"

        # IDs con 'P' son packs (ej: 130063P6, 5716P6)
        is_pack = not external_id.isdigit() and "P" in external_id.upper()

        return ProductSnapshot(
            product_id=f"dia_{external_id}",
            supermarket="dia",
            external_id=external_id,
            name=name,
            slug=href,
            category_name=category,
            subcategory_name=subcategory,
            price=price,
            unit_price=unit_price,
            unit_size=unit_size,
            is_new=False,
            is_pack=is_pack,
            thumbnail_url=thumbnail,
            store_id="online",
        )
    except (KeyError, TypeError, ValueError, IndexError) as e:
        logger.warning("[dia] Error parseando: %s — %s", raw.get("name"), e)
        return None


class DiaClient(BaseScraper):
    """
    Scraper asíncrono para Dia España.

    Usa Google Chrome (headless) para extraer productos del HTML SSR
    de las páginas de búsqueda, sin necesidad de gestionar sesiones
    ni headers especiales.

    Requiere Google Chrome instalado en el sistema.
    """

    supermarket = "dia"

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

        logger.info("[dia] Iniciando Chrome (headless=%s)...", self._headless)
        self._playwright = await async_playwright().start()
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
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        self._page = await context.new_page()

        logger.info("[dia] Cargando homepage para inicializar sesión...")
        await self._page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60_000)
        await self._page.wait_for_timeout(2_000)
        logger.info("[dia] Sesión lista.")
        return self

    async def __aexit__(self, *_):
        if self._page:
            await self._page.context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    async def _load_search_page(self, page_num: int) -> list[dict]:
        """Navega a la página de búsqueda y extrae productos del DOM."""
        url = f"{BASE_URL}/search?q={SEARCH_QUERY}&page={page_num}"
        await self._page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await self._page.wait_for_timeout(1_500)
        return await self._page.evaluate(_EXTRACT_PRODUCTS_JS)

    async def _get_total_pages(self) -> int:
        """Extrae el total de páginas del HTML de la primera página."""
        html = await self._page.content()
        m = re.search(r'"total_pages"\s*:\s*(\d+)', html)
        if m:
            return int(m.group(1))
        # Fallback: buscar total_items y calcular
        m2 = re.search(r'"total_items"\s*:\s*(\d+)', html)
        if m2:
            total = int(m2.group(1))
            if total > 0:
                return (total + 29) // 30
        logger.warning("[dia] No se pudo obtener total_pages, usando 200 como límite")
        return 200

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        """Itera todo el catálogo paginando las páginas de búsqueda."""
        assert self._page, "Usar dentro de 'async with DiaClient()'"

        # Primera página
        items = await self._load_search_page(1)
        total_pages = await self._get_total_pages()
        logger.info("[dia] %d páginas de búsqueda a procesar", total_pages)

        seen: set[str] = set()
        total_count = 0

        def yield_items(raw_items: list[dict]):
            nonlocal total_count
            result = []
            for raw in raw_items:
                p = _parse_product(raw)
                if p and p.external_id not in seen:
                    seen.add(p.external_id)
                    total_count += 1
                    result.append(p)
            return result

        for p in yield_items(items):
            yield p

        for page_num in range(2, total_pages + 1):
            await asyncio.sleep(RATE_LIMIT_SECONDS)
            items = await self._load_search_page(page_num)
            if not items:
                logger.info("[dia] Página %d vacía, fin de catálogo", page_num)
                break
            for p in yield_items(items):
                yield p
            if page_num % 20 == 0:
                logger.info("[dia] Página %d/%d — %d productos únicos", page_num, total_pages, total_count)

        logger.info("[dia] Total: %d productos únicos", total_count)
