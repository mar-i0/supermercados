"""
Scraper de Condis España (compraonline.condis.es).

Estrategia:
  Next.js App Router + sesión anónima automática (NextAuth v5).
  No requiere cuenta de usuario — el sitio emite una sesión anónima
  en la primera visita mediante /api/proxy/signin?provider=anonymous.

  Los productos se renderizan Server-Side (RSC) en páginas de categoría.
  La carga completa usa infinite-scroll: hay que hacer scroll hasta el final
  para que el navegador solicite todos los productos.

  Se usa Playwright + Google Chrome (channel="chrome") para evitar CloudFront WAF.

Estructura de categorías:
  URL: /{dept-slug}_{subcat-slug}/c/{dept_id}__{subcat_id}/es_ES
  Ej:  /alimentacion_aceite-y-vinagre/c/c01__cat00020001/es_ES

  Hay 11 departamentos (c01–c11). Cada departamento muestra sus subcategorías
  en el sidebar cuando se navega a cualquier subcategoría del mismo.

  Departamentos conocidos y su primera subcategoría de entrada:
    c01 alimentacion  → alimentacion_aceite-y-vinagre/c/c01__cat00020001
    c02 mundo-placer  → mundo-placer_azucar-y-edulcorantes/c/c02__cat00170001
    c03 frescos       → frescos_ahumados-y-salazones/c/c03__cat00210010
    c04 refrigerados  → refrigerados_mantequillas-y-margarina/c/c04__cat00210006
    c05 congelados    → congelados_helados/c/c05__cat00120001
    c06 bodega        → bodega_cava-champan-y-sidra/c/c06__cat00220001
    c07 bebidas       → bebidas_aguas-y-gaseosas/c/c07__cat00280001
    c08 perfumeria    → perfumeria-e-higiene_colonias-y-perfumes/c/c08__cat00160001
    c09 limpieza      → limpieza-y-hogar_ambientadores/c/c09__cat00140001
    c10 mundo-bebe    → mundo-bebe_higiene-y-perfumeria-infantil/c/c10__cat00060006
    c11 mundo-mascota → mundo-mascota_accesorios-para-animales/c/c11__cat00040001

Extracción de productos (DOM):
  - Selector: .product-card
  - Nombre: img[alt]
  - ID: img[src] contiene /_next/image?url=...cdn.condis.es/products/{id}.jpg
  - Precio: primer patrón "NN,NN €" en card.innerText
  - Precio unitario: primer patrón "NN,NN€/{unidad}" en card.innerText

Requiere: pip install playwright && playwright install chrome
  (o Google Chrome instalado en el sistema)
"""

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import unquote

from .base import BaseScraper, ProductSnapshot

logger = logging.getLogger(__name__)

BASE_URL = "https://compraonline.condis.es"
RATE_LIMIT_SECONDS = 0.5
SCROLL_PAUSE = 0.8   # segundos entre scrolls durante carga de productos
MAX_SCROLL_ATTEMPTS = 40  # máximo de scrolls por categoría

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Primera subcategoría de cada departamento — sirve para descubrir el resto
DEPARTMENT_ENTRY_URLS = [
    "/alimentacion_aceite-y-vinagre/c/c01__cat00020001/es_ES",
    "/mundo-placer_azucar-y-edulcorantes/c/c02__cat00170001/es_ES",
    "/frescos_ahumados-y-salazones/c/c03__cat00210010/es_ES",
    "/refrigerados_mantequillas-y-margarina/c/c04__cat00210006/es_ES",
    "/congelados_helados/c/c05__cat00120001/es_ES",
    "/bodega_cava-champan-y-sidra/c/c06__cat00220001/es_ES",
    "/bebidas_aguas-y-gaseosas/c/c07__cat00280001/es_ES",
    "/perfumeria-e-higiene_colonias-y-perfumes/c/c08__cat00160001/es_ES",
    "/limpieza-y-hogar_ambientadores/c/c09__cat00140001/es_ES",
    "/mundo-bebe_higiene-y-perfumeria-infantil/c/c10__cat00060006/es_ES",
    "/mundo-mascota_accesorios-para-animales/c/c11__cat00040001/es_ES",
]

# JS para extraer productos visibles en el DOM
_EXTRACT_PRODUCTS_JS = """() => {
    const cards = document.querySelectorAll('.product-card');
    return Array.from(cards).map(card => {
        const img = card.querySelector('img');
        const name = img ? img.alt : '';

        // Extraer ID del producto de la URL interna /_next/image?url=...
        const src = img ? (img.src || '') : '';
        const decoded = decodeURIComponent(src);
        const idMatch = decoded.match(/products\\/([^\\/\\.]+)\\.jpg/);
        const productId = idMatch ? idMatch[1] : '';

        // Thumbnail original de Condis CDN
        const urlMatch = decoded.match(/url=([^&]+)/);
        const thumbRaw = urlMatch ? decodeURIComponent(urlMatch[1]) : null;
        const thumb = thumbRaw && thumbRaw.startsWith('http') ? thumbRaw : null;

        // Precios de innerText: "14,79 €" y "7,40€/Litro"
        const txt = card.innerText || '';
        const priceMatch = txt.match(/(\\d+[,.]\\d{2})\\s*€/);
        const unitMatch  = txt.match(/(\\d+[,.]\\d{2})€\\/([^\\n\\s]+)/);

        return {
            name,
            productId,
            thumb,
            price:     priceMatch ? priceMatch[1].replace(',', '.') : '0',
            unitPrice: unitMatch  ? unitMatch[1].replace(',', '.')  : null,
            unit:      unitMatch  ? unitMatch[2]                    : ''
        };
    });
}"""

# JS para extraer subcategorías del sidebar (links con /c/ en href)
_EXTRACT_SUBCAT_LINKS_JS = """() => {
    const links = Array.from(document.querySelectorAll('a[href*="/c/"]'));
    const seen = new Set();
    return links.map(a => {
        const href = a.getAttribute('href') || '';
        const match = href.match(/^\\/([^/]+)\\/c\\/([^/]+)\\/es_ES/);
        if (!match) return null;
        const catId = match[2];
        if (seen.has(catId)) return null;
        seen.add(catId);
        return {
            path: href.replace(/\\?.*$/, ''),
            catId,
            name: a.textContent.trim()
        };
    }).filter(Boolean);
}"""


def _make_product_snapshot(
    raw: dict,
    category_name: str,
    subcategory_name: str,
) -> ProductSnapshot | None:
    try:
        name = str(raw.get("name") or "").strip()
        product_id = str(raw.get("productId") or "").strip()
        if not name or not product_id:
            return None

        price = float(raw.get("price") or 0)
        unit_price_raw = raw.get("unitPrice")
        unit_price = float(unit_price_raw) if unit_price_raw else price
        unit_size = str(raw.get("unit") or "").strip()
        thumbnail = raw.get("thumb")

        return ProductSnapshot(
            product_id=f"condis_{product_id}",
            supermarket="condis",
            external_id=product_id,
            name=name,
            slug=f"/p/{product_id}",
            category_name=category_name,
            subcategory_name=subcategory_name,
            price=price,
            unit_price=unit_price,
            unit_size=unit_size,
            is_new=False,
            is_pack=False,
            thumbnail_url=thumbnail,
            store_id="online",
        )
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("[condis] Error parseando producto: %s — %s", raw.get("name"), e)
        return None


class CondisClient(BaseScraper):
    """
    Scraper asíncrono para Condis España.

    Usa Google Chrome (headless) para pasar el WAF de CloudFront.
    La sesión anónima se establece automáticamente en la primera visita.
    Los productos se extraen del DOM tras infinite-scroll.

    Requiere Google Chrome instalado en el sistema.
    """

    supermarket = "condis"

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

        logger.info("[condis] Iniciando Chrome (headless=%s)...", self._headless)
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

        logger.info("[condis] Cargando homepage para inicializar sesión anónima...")
        await self._page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60_000)
        await self._page.wait_for_timeout(3_000)
        logger.info("[condis] Sesión lista.")
        return self

    async def __aexit__(self, *_):
        if self._page:
            await self._page.context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    async def _navigate(self, path: str) -> None:
        url = BASE_URL + path if path.startswith("/") else path
        await self._page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await self._page.wait_for_timeout(2_000)

    async def _get_subcategories(self, dept_path: str) -> list[dict]:
        """Navega a la entrada del departamento y extrae todas sus subcategorías."""
        await self._navigate(dept_path)
        links = await self._page.evaluate(_EXTRACT_SUBCAT_LINKS_JS)
        # Filtra solo sub-categorías del mismo departamento
        dept_prefix = dept_path.split("_")[0].lstrip("/")  # ej: "alimentacion"
        dept_id_prefix = re.search(r"/c/([^_]+)__", dept_path)
        dept_id = dept_id_prefix.group(1) if dept_id_prefix else None
        if dept_id:
            links = [l for l in links if l["catId"].startswith(dept_id + "__")]
        return links

    async def _scroll_to_load_all(self) -> None:
        """Hace scroll hasta el final para activar infinite-scroll."""
        prev_count = 0
        no_change = 0
        for _ in range(MAX_SCROLL_ATTEMPTS):
            await self._page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(SCROLL_PAUSE)
            count = await self._page.evaluate(
                "() => document.querySelectorAll('.product-card').length"
            )
            if count == prev_count:
                no_change += 1
                if no_change >= 3:
                    break
            else:
                no_change = 0
                prev_count = count

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        assert self._page, "Usar dentro de 'async with CondisClient()'"

        seen_products: set[str] = set()
        total_count = 0

        for dept_path in DEPARTMENT_ENTRY_URLS:
            dept_name = dept_path.lstrip("/").split("_")[0].replace("-", " ").title()
            logger.info("[condis] Departamento: %s", dept_name)

            subcats = await self._get_subcategories(dept_path)
            if not subcats:
                # Si no hay sidebar, al menos scrapear la propia página de entrada
                subcats = [{
                    "path": dept_path,
                    "catId": "",
                    "name": dept_name,
                }]
            logger.info("[condis]   %d subcategorías", len(subcats))

            for subcat in subcats:
                subcat_name = subcat["name"]
                subcat_path = subcat["path"]

                await asyncio.sleep(RATE_LIMIT_SECONDS)
                await self._navigate(subcat_path)
                await self._scroll_to_load_all()

                raw_products = await self._page.evaluate(_EXTRACT_PRODUCTS_JS)
                new_in_subcat = 0
                for raw in raw_products:
                    pid = raw.get("productId")
                    if not pid or pid in seen_products:
                        continue
                    seen_products.add(pid)
                    p = _make_product_snapshot(raw, dept_name, subcat_name)
                    if p:
                        new_in_subcat += 1
                        total_count += 1
                        yield p

                logger.info(
                    "[condis]   %s: %d productos (%d únicos nuevos)",
                    subcat_name, len(raw_products), new_in_subcat,
                )

        logger.info("[condis] Total: %d productos únicos", total_count)
