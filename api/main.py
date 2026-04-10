"""
API de precios de supermercados.

Endpoints:
  GET /supermarkets                         → supermercados disponibles
  GET /categories?supermarket=mercadona     → árbol de categorías
  GET /products                             → lista paginada
  GET /products/{id}                        → detalle de un producto
  GET /products/{id}/prices                 → histórico de precios
  GET /products/{id}/prices/latest          → precio más reciente por store
  GET /compare?ids=a,b&store_id=bcn1        → compara varios productos
  GET /search?q=leche&supermarket=mercadona → búsqueda por nombre
"""

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .database import get_session, init_db
from .models import PriceSnapshot, Product

# Opcional: si está configurado, solo se aceptan peticiones que vengan
# con este secret en el header X-RapidAPI-Proxy-Secret (RapidAPI lo inyecta
# automáticamente para que nadie llame a tu backend directo sin pasar por ellos).
_PROXY_SECRET = os.getenv("RAPIDAPI_PROXY_SECRET")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    yield


app = FastAPI(
    title="API Precios Supermercados",
    description="Histórico de precios de supermercados españoles.",
    version="0.2.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)


@app.middleware("http")
async def check_proxy_secret(request: Request, call_next):
    if _PROXY_SECRET and request.url.path != "/health":
        if request.headers.get("X-RapidAPI-Proxy-Secret") != _PROXY_SECRET:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)

Session = Annotated[AsyncSession, Depends(get_session)]


# ── Schemas ──────────────────────────────────────────────────────────────────

class ProductOut(BaseModel):
    id: str
    supermarket: str
    name: str
    slug: str
    category_name: str
    subcategory_name: str
    unit_size: str
    is_new: bool
    is_pack: bool
    thumbnail_url: Optional[str]
    model_config = {"from_attributes": True}


class PriceOut(BaseModel):
    store_id: str
    price: float
    unit_price: float
    captured_at: datetime
    captured_date: str
    model_config = {"from_attributes": True}


class CompareItem(BaseModel):
    product_id: str
    supermarket: str
    name: str
    price: Optional[float]
    unit_price: Optional[float]
    unit_size: str
    store_id: Optional[str]


# ── Endpoints ────────────────────────────────────────────────────────────────

@app.get("/supermarkets", summary="Supermercados disponibles con recuento de productos")
async def list_supermarkets(db: Session):
    result = await db.execute(
        select(Product.supermarket, func.count(Product.id).label("products"))
        .group_by(Product.supermarket)
        .order_by(Product.supermarket)
    )
    return [{"supermarket": row.supermarket, "products": row.products} for row in result.all()]


@app.get("/categories", summary="Árbol de categorías")
async def list_categories(
    db: Session,
    supermarket: Optional[str] = Query(None, description="Filtrar por supermercado"),
):
    q = select(
        Product.category_name,
        Product.subcategory_name,
        Product.supermarket,
        func.count(Product.id).label("product_count"),
    ).group_by(Product.category_name, Product.subcategory_name, Product.supermarket)
    if supermarket:
        q = q.where(Product.supermarket == supermarket)
    q = q.order_by(Product.category_name, Product.subcategory_name)

    result = await db.execute(q)
    tree: dict[str, dict] = {}
    for cat_name, sub_name, sm, count in result.all():
        key = f"{sm}:{cat_name}"
        if key not in tree:
            tree[key] = {"supermarket": sm, "name": cat_name, "subcategories": []}
        tree[key]["subcategories"].append({"name": sub_name, "product_count": count})
    return list(tree.values())


@app.get("/products", summary="Lista de productos")
async def list_products(
    db: Session,
    supermarket: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    subcategory: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    base = select(Product)
    if supermarket:
        base = base.where(Product.supermarket == supermarket)
    if category:
        base = base.where(Product.category_name.ilike(f"%{category}%"))
    if subcategory:
        base = base.where(Product.subcategory_name.ilike(f"%{subcategory}%"))

    total_result = await db.execute(select(func.count()).select_from(base.subquery()))
    total = total_result.scalar_one()

    q = base.order_by(Product.supermarket, Product.category_name, Product.name).limit(limit).offset(offset)
    result = await db.execute(q)
    products = result.scalars().all()

    return {"total": total, "offset": offset, "limit": limit, "items": products}


@app.get("/products/{product_id}", response_model=ProductOut)
async def get_product(product_id: str, db: Session):
    product = await db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    return product


@app.get("/products/{product_id}/prices/latest", response_model=list[PriceOut])
async def get_latest_prices(product_id: str, db: Session):
    if not await db.get(Product, product_id):
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    subq = (
        select(PriceSnapshot.store_id, func.max(PriceSnapshot.captured_at).label("max_at"))
        .where(PriceSnapshot.product_id == product_id)
        .group_by(PriceSnapshot.store_id)
        .subquery()
    )
    result = await db.execute(
        select(PriceSnapshot).join(
            subq,
            (PriceSnapshot.store_id == subq.c.store_id)
            & (PriceSnapshot.captured_at == subq.c.max_at),
        )
    )
    return result.scalars().all()


@app.get("/products/{product_id}/prices", response_model=list[PriceOut])
async def get_price_history(
    product_id: str,
    db: Session,
    store_id: Optional[str] = Query(None),
    limit: int = Query(90, ge=1, le=365),
):
    if not await db.get(Product, product_id):
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    q = (
        select(PriceSnapshot)
        .where(PriceSnapshot.product_id == product_id)
        .order_by(PriceSnapshot.captured_at.desc())
        .limit(limit)
    )
    if store_id:
        q = q.where(PriceSnapshot.store_id == store_id)
    result = await db.execute(q)
    return result.scalars().all()


@app.get("/compare", response_model=list[CompareItem])
async def compare_products(
    db: Session,
    ids: str = Query(..., description="IDs separados por coma"),
    store_id: str = Query("bcn1"),
):
    product_ids = [pid.strip() for pid in ids.split(",") if pid.strip()]
    if not product_ids:
        raise HTTPException(status_code=400, detail="Proporciona al menos un id")

    subq = (
        select(PriceSnapshot.product_id, func.max(PriceSnapshot.captured_at).label("max_at"))
        .where(PriceSnapshot.product_id.in_(product_ids), PriceSnapshot.store_id == store_id)
        .group_by(PriceSnapshot.product_id)
        .subquery()
    )
    result = await db.execute(
        select(Product, PriceSnapshot)
        .outerjoin(subq, Product.id == subq.c.product_id)
        .outerjoin(
            PriceSnapshot,
            (PriceSnapshot.product_id == subq.c.product_id)
            & (PriceSnapshot.captured_at == subq.c.max_at)
            & (PriceSnapshot.store_id == store_id),
        )
        .where(Product.id.in_(product_ids))
    )
    items = [
        CompareItem(
            product_id=p.id, supermarket=p.supermarket, name=p.name,
            price=s.price if s else None,
            unit_price=s.unit_price if s else None,
            unit_size=p.unit_size,
            store_id=s.store_id if s else None,
        )
        for p, s in result.all()
    ]
    return sorted(items, key=lambda x: (x.price or float("inf")))


@app.get("/search", response_model=list[ProductOut])
async def search_products(
    db: Session,
    q: str = Query(..., min_length=2),
    supermarket: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
):
    stmt = select(Product).where(Product.name.ilike(f"%{q}%"))
    if supermarket:
        stmt = stmt.where(Product.supermarket == supermarket)
    stmt = stmt.order_by(Product.supermarket, Product.name).limit(limit)
    result = await db.execute(stmt)
    return result.scalars().all()


@app.get("/health")
async def health():
    return {"status": "ok", "ts": datetime.now(timezone.utc).isoformat()}
