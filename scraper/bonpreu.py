"""
Scraper de BonPreu/Esclat (bonpreuesclat.cat).

ESTADO: sin tienda online accesible públicamente.

Investigación (2026-04-10):
  - bonpreuesclat.cat es solo web corporativa (gasolineras, energía, noticias).
  - El sitemap tiene 1946 URLs pero ninguna es de catálogo/tienda.
  - Las URLs /ca/comprar/* retornan 404.
  - No existe comprar.bonpreuesclat.cat ni ningún subdominio de e-commerce.
  - Han lanzado app móvil de compra, pero no hay API pública ni web de compra
    accesible sin autenticación.

Si en el futuro vuelven a tener una web de compra pública, el enfoque sería:
  - Liferay 7.x con posible portlet de búsqueda en /ca/comprar/{cat}/{subcat}
  - Inspeccionar XHR del portlet SearchPortlet para encontrar el endpoint JSON
"""

from .base import BaseScraper, ProductSnapshot
from typing import AsyncIterator
import logging

logger = logging.getLogger(__name__)


class BonpreuClient(BaseScraper):
    supermarket = "bonpreu"

    async def iter_all_products(self) -> AsyncIterator[ProductSnapshot]:
        raise NotImplementedError(
            "BonPreu/Esclat requiere Playwright (Liferay SPA, todo client-side). "
            "Ver docstring del módulo para instrucciones."
        )
        yield
