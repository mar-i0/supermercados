#!/usr/bin/env python3
"""
Ingesta de productos de supermercados.

Supermercados disponibles:
  ✅ mercadona  — API JSON propia, 12 warehouses (~4600 productos c/u)
  ✅ dia        — API SSR con sesión anónima (~4500 productos)
  ✅ carrefour  — Playwright + Hybris OCC API (requiere: playwright install chromium)
  ✅ condis     — Playwright + Chrome, sesión anónima automática (requiere: playwright install chrome)
  ⏳ bonpreu    — sin tienda online accesible públicamente
  ⏳ alcampo    — pendiente Playwright (CloudFront WAF)

Uso:
  python scripts/run_scraper.py --supermarket mercadona --store bcn1
  python scripts/run_scraper.py --supermarket mercadona --stores bcn1 vlc1 mad1
  python scripts/run_scraper.py --supermarket mercadona --all-stores
  python scripts/run_scraper.py --supermarket dia
  python scripts/run_scraper.py --supermarket mercadona --store bcn1 --dry-run
"""

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from api.database import AsyncSessionLocal, init_db
from api.models import PriceSnapshot, Product
from scraper.base import ProductSnapshot
from scraper.mercadona import MercadonaClient, WAREHOUSES as MERCADONA_WAREHOUSES

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

SCRAPERS = {
    "mercadona": MercadonaClient,
}

try:
    from scraper.dia import DiaClient
    SCRAPERS["dia"] = DiaClient
except ImportError:
    pass

try:
    from scraper.carrefour import CarrefourClient
    SCRAPERS["carrefour"] = CarrefourClient
except ImportError:
    pass

try:
    from scraper.alcampo import AlcampoClient
    SCRAPERS["alcampo"] = AlcampoClient
except ImportError:
    pass

try:
    from scraper.condis import CondisClient
    SCRAPERS["condis"] = CondisClient
except ImportError:
    pass

# Scrapers pendientes — se registran pero lanzan NotImplementedError
import importlib
for name, module, cls in [
    ("bonpreu", "scraper.bonpreu", "BonpreuClient"),
]:
    try:
        mod = importlib.import_module(module)
        SCRAPERS[name] = getattr(mod, cls)
    except ImportError:
        pass


async def upsert_product(session, p: ProductSnapshot):
    stmt = sqlite_insert(Product).values(
        id=p.product_id,
        supermarket=p.supermarket,
        external_id=p.external_id,
        name=p.name,
        slug=p.slug,
        category_name=p.category_name,
        subcategory_name=p.subcategory_name,
        unit_size=p.unit_size,
        is_new=p.is_new,
        is_pack=p.is_pack,
        thumbnail_url=p.thumbnail_url,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["id"],
        set_={"name": p.name, "thumbnail_url": p.thumbnail_url, "is_new": p.is_new},
    )
    await session.execute(stmt)


async def insert_snapshot(session, p: ProductSnapshot, today: str, now: datetime):
    stmt = sqlite_insert(PriceSnapshot).values(
        product_id=p.product_id,
        store_id=p.store_id,
        price=p.price,
        unit_price=p.unit_price,
        captured_at=now,
        captured_date=today,
    )
    stmt = stmt.on_conflict_do_nothing(
        index_elements=["product_id", "store_id", "captured_date"]
    )
    await session.execute(stmt)


async def run_scraper(scraper, dry_run: bool = False):
    """Ejecuta un scraper y persiste los resultados."""
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    count = 0
    batch: list[ProductSnapshot] = []

    async with scraper as client:
        async for product in client.iter_all_products():
            if dry_run:
                if count < 5:
                    logger.info(
                        "  [dry-run] %s | %.2f€ | %s / %s | store=%s",
                        product.name, product.price,
                        product.category_name, product.subcategory_name,
                        product.store_id,
                    )
                count += 1
                continue

            batch.append(product)
            count += 1

            if len(batch) >= 100:
                async with AsyncSessionLocal() as session:
                    for p in batch:
                        await upsert_product(session, p)
                        await insert_snapshot(session, p, today, now)
                    await session.commit()
                batch.clear()
                logger.info("  %d productos procesados...", count)

    if batch and not dry_run:
        async with AsyncSessionLocal() as session:
            for p in batch:
                await upsert_product(session, p)
                await insert_snapshot(session, p, today, now)
            await session.commit()

    label = f"{scraper.supermarket}/{getattr(scraper, 'warehouse', 'online')}"
    logger.info(
        "=== [%s] Completado: %d productos %s ===",
        label, count, "(dry-run)" if dry_run else "guardados",
    )


async def run(supermarket: str, stores: list[str], dry_run: bool):
    if not dry_run:
        await init_db()

    if supermarket == "mercadona":
        for store in stores:
            logger.info("=== Mercadona warehouse=%s ===", store)
            scraper = MercadonaClient(warehouse=store)
            await run_scraper(scraper, dry_run=dry_run)
    else:
        cls = SCRAPERS.get(supermarket)
        if not cls:
            logger.error("Supermercado no soportado: %s. Disponibles: %s", supermarket, list(SCRAPERS))
            sys.exit(1)
        scraper = cls()
        await run_scraper(scraper, dry_run=dry_run)


def main():
    parser = argparse.ArgumentParser(description="Scraper de precios de supermercados")
    parser.add_argument(
        "--supermarket", default="mercadona",
        choices=list(SCRAPERS.keys()) + ["mercadona"],
        help="Supermercado a ingestar",
    )
    parser.add_argument("--store", default="bcn1", help="Warehouse/tienda (Mercadona)")
    parser.add_argument("--stores", nargs="+", help="Varios stores a la vez")
    parser.add_argument(
        "--all-stores", action="store_true",
        help=f"Todos los warehouses de Mercadona ({', '.join(MERCADONA_WAREHOUSES)})",
    )
    parser.add_argument("--dry-run", action="store_true", help="Sin guardar en DB")
    args = parser.parse_args()

    if args.all_stores:
        stores = MERCADONA_WAREHOUSES
    elif args.stores:
        stores = args.stores
    else:
        stores = [args.store]

    asyncio.run(run(args.supermarket, stores, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
