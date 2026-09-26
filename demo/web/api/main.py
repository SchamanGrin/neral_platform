"""API дашборда Neral demo: тонкий слой над интерфейсами данных витрины сценария (metric_values, hierarchy)
и GeoJSON карты. До шага 3 миграции платформы показывает один сценарий — NERAL_SCENARIO.

Один экран карты = один запрос /api/screen: headline KPI узла, breadcrumb, дочерние узлы с метриками
и их геометрия. Статусы, стрелки и пороги считает база — фронтенд только рисует.
"""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import ORJSONResponse, Response
from fastapi.staticfiles import StaticFiles
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

DATA = Path(os.environ.get("NERAL_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))
STATIC = Path(os.environ.get("NERAL_STATIC_DIR", Path(__file__).resolve().parent.parent / "frontend" / "dist"))
SCENARIO = os.environ.get("NERAL_SCENARIO", "aurevia")
MART = f"{SCENARIO}_mart"
GEO = DATA / "geo" / SCENARIO
ROOTS = {"cd": "cd", "ce": "ce"}

pool = ConnectionPool(
    conninfo=f"host={os.environ['PGHOST']} port={os.environ.get('PGPORT', '5432')} dbname={os.environ['PGDATABASE']} "
             f"user={os.environ['PGUSER']} password={os.environ.get('PGPASSWORD', '')}",
    min_size=1, max_size=int(os.environ.get("NERAL_DB_POOL", "6")), kwargs={"row_factory": dict_row}, open=False)


@asynccontextmanager
async def lifespan(_app):
    pool.open(wait=True, timeout=60)
    yield
    pool.close()


app = FastAPI(title="Neral demo API", default_response_class=ORJSONResponse, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=5)  # точки: 9 МБ JSON → ~1 МБ
executor = ThreadPoolExecutor(max_workers=4)
NO_DATA = f"Данные не сгенерированы: docker compose run --rm gen neral build {SCENARIO}, затем docker compose restart web"


@app.exception_handler(FileNotFoundError)
@app.exception_handler(pg_errors.UndefinedTable)
@app.exception_handler(pg_errors.UndefinedFunction)
@app.exception_handler(pg_errors.InvalidSchemaName)
async def no_data(_request: Request, _exc: Exception):
    # До первого прогона генератора нет схемы mart и GeoJSON — понятный 503 вместо 500
    return ORJSONResponse({"detail": NO_DATA}, status_code=503)


def q(sql: str, params: dict | tuple | None = None) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


# ---------------------------------------------------------------- справочники (данные статичны до пересборки)

@lru_cache(maxsize=1)
def nodes() -> dict[str, dict]:
    return {r["node_id"]: r for r in q(f"SELECT node_id, view, level, level_name, parent_id, node_name, "
                                       f"manager_name, manager_position, is_leaf FROM {MART}.hierarchy")}


@lru_cache(maxsize=1)
def geo_features() -> dict[str, dict]:
    fc = json.loads((GEO / "nodes.geojson").read_text())
    return {f["properties"]["node_id"]: f for f in fc["features"]}


@lru_cache(maxsize=1)
def background() -> bytes:
    return (GEO / "background.geojson").read_bytes()


@lru_cache(maxsize=1)
def meta() -> dict:
    m = {r["key"]: r["value"] for r in q(f"SELECT key, value FROM {MART}.meta")}
    metrics = q(f"SELECT metric, metric_name, yoy_kind, value_unit, yoy_unit, higher_is_better, "
                f"status_threshold::float, trend_threshold::float FROM {MART}.cfg_metric ORDER BY sort")
    views = {}
    for r in q(f"SELECT view, metric FROM {MART}.cfg_view_metric ORDER BY view, sort"):
        views.setdefault(r["view"], {"root": ROOTS[r["view"]], "metrics": []})["metrics"].append(r["metric"])
    return {"brand": m["default_brand"], "period": m["period"], "metrics": metrics, "views": views}


@app.get("/api/meta")
def get_meta():
    return meta()


@app.get("/api/filters")
def get_filters():
    return {
        "products": q(f"SELECT sku_id, sku_name, brand, category, subcategory, subcategory_key "
                      f"FROM {MART}.dim_product ORDER BY category, subcategory, sku_name"),
        "retailers": q(f"SELECT retailer_id, retailer_name, channel_id, channel_name FROM {MART}.dim_retailer "
                       f"ORDER BY channel_id, retailer_id"),
    }


@app.get("/api/geo/background")
def get_background():
    return Response(background(), media_type="application/geo+json",
                    headers={"Cache-Control": "public, max-age=86400"})


# ---------------------------------------------------------------- KPI

@lru_cache(maxsize=512)
def kpi(node: str, scope: str, period: str, month: date, brand: str | None, category: str | None,
        subcategory_key: str | None, sku: str | None, channel: int | None, retailer: int | None) -> tuple:
    flt = {k: v for k, v in (("brand", brand), ("category", category), ("subcategory_key", subcategory_key),
                             ("sku", sku), ("channel", channel), ("retailer", retailer)) if v is not None}
    rows = q(f"SELECT * FROM {MART}.metric_values(%s, %s, %s, %s, %s::jsonb)",
             (node, scope, period, month, json.dumps(flt, ensure_ascii=False)))
    out: dict[str, dict] = {}
    for r in rows:
        n = out.setdefault(r["node_id"], {
            "id": r["node_id"], "name": r["node_name"], "type": r["node_type"], "level": r["level"],
            "level_name": r["level_name"], "manager_name": r["manager_name"],
            "manager_position": r["manager_position"],
            "lat": float(r["latitude"]) if r["latitude"] is not None else None,
            "lon": float(r["longitude"]) if r["longitude"] is not None else None,
            "metrics": {}})
        n["metrics"][r["metric"]] = {
            "value": _f(r["value"]), "yoy": _f(r["yoy"]), "short_term": _f(r["short_term"]),
            "trend_value": _f(r["trend_value"]), "status": r["status"], "trend": r["trend"]}
    return tuple(out.values())


def _f(x):
    return None if x is None else float(x)


def _no_data(n: dict) -> bool:
    return all(m["status"] == "no_data" for m in n["metrics"].values())


def _path(node_id: str) -> list[dict]:
    path, cur = [], node_id
    while cur:
        n = nodes()[cur]
        path.append({"id": cur, "name": n["node_name"], "level_name": n["level_name"]})
        cur = n["parent_id"]
    return path[::-1]


@app.get("/api/screen")
def get_screen(
        view: Literal["cd", "ce"],
        node: str,
        period: Literal["month", "quarter", "ytd", "mat"],
        month: date,
        brand: str | None = None,
        category: str | None = None,
        subcategory_key: str | None = None,
        sku: str | None = None,
        channel: int | None = Query(None, ge=1, le=32767),
        retailer: int | None = Query(None, ge=1, le=32767)):
    """Экран карты: узел + breadcrumb + дочерние узлы. Если в узле после фильтров нет данных —
    поднимаемся к ближайшему родителю с данными (п. 29 ТЗ), в ответе adjusted = true."""
    if node not in nodes() or nodes()[node]["view"] != view:
        raise HTTPException(404, f"Нет узла {node} в view {view}")
    if month.day != 1:
        raise HTTPException(422, "month — первое число месяца")
    flt = (period, month, brand, category, subcategory_key, sku, channel, retailer)
    requested = node
    while True:
        self_f = executor.submit(kpi, node, "self", *flt)
        kids_f = executor.submit(kpi, node, "children", *flt)
        me = self_f.result()[0]
        if not _no_data(me) or nodes()[node]["parent_id"] is None:
            break
        node = nodes()[node]["parent_id"]
    kids = kids_f.result()
    n = nodes()[node]
    child_type = "outlet" if n["is_leaf"] else "geo"
    view_metrics = set(meta()["views"][view]["metrics"])
    children = []
    for k in kids:
        if child_type == "outlet":  # тысячи точек: только метрики view — ответ в 5/3 раза меньше
            k = {**k, "metrics": {m: v for m, v in k["metrics"].items() if m in view_metrics}}
        children.append({**k, "has_children": child_type == "geo", "no_data": _no_data(k)})
    feats = geo_features()
    geometry = {"type": "FeatureCollection",
                "features": [feats[k["id"]] for k in children if k["id"] in feats]} if child_type == "geo" else None
    return {
        "view": view, "node": {**me, "has_children": True}, "requested_node": requested,
        "adjusted": node != requested, "path": _path(node), "child_type": child_type,
        "children": children, "geometry": geometry, "outline": feats.get(node),
    }


@app.get("/api/health")
def health():
    q("SELECT 1")
    return {"ok": True}


if STATIC.exists():
    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
