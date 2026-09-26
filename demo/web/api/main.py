"""API платформы Neral demo: один сервис на все сценарии из реестра platform.scenario.

Схема сценария берётся из реестра, не из запроса. Данные — только через витрину <id>_mart и файлы geo/<id>/:
функции сценария, объявленные в scenario.yaml → api (/api/<slug>/fn/<name>, с тайм-аутом и предохранителем
размера), и — пока фронтенд Ауревии не переехал в сценарий — интерфейсы metric_values, hierarchy, meta. Один экран = один запрос
/api/<slug>/screen: узел, breadcrumb, дочерние узлы с метриками и их геометрия. Статусы, стрелки и пороги считает
сценарий — фронтенд только рисует. Кэши живут до пересборки сценария (ключ — built_at из реестра): после
neral build перезапуск web не нужен.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date
from functools import cached_property
from pathlib import Path

import orjson
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, ORJSONResponse, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from psycopg import errors as pg_errors
from pydantic import BaseModel
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

APP_DIR = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("NERAL_DATA_DIR", APP_DIR / "data"))
STATIC = Path(os.environ.get("NERAL_STATIC_DIR", APP_DIR / "frontend" / "dist"))
SCENARIOS = Path(os.environ.get("NERAL_SCENARIOS_DIR", APP_DIR.parent / "scenarios"))
CACHE_MB = int(os.environ.get("NERAL_CACHE_MB", "128"))  # на воркер: ответ уровня точек — до 9 МБ
REGISTRY_TTL = 3.0
MAX_GROUP_EDGES = 200_000  # дерево кластеров: ~2 ребра на точку, крупнейший лист Ауревии — 15 тыс. точек
# Ручка удаления сценария (для агентов и администраторов, в интерфейсе её нет) — только если задан токен
ADMIN_TOKEN = os.environ.get("NERAL_ADMIN_TOKEN", "")
log = logging.getLogger("uvicorn.error")
RESERVED = {"api", "assets", "health", "scenarios", "platform", "public"}  # = neral_core.scenario.RESERVED
PERIODS = ("month", "quarter", "ytd", "mat")
WEB_FILE_RE = re.compile(r"^(theme\.json|overrides\.css|assets/[A-Za-z0-9._/-]+)$")
DATA_FILE_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
# Лимиты функций сценария (/api/<slug>/fn/<name>): тайм-аут запроса к базе и предохранитель размера ответа —
# защита общего web от ошибки сценария («функция вернула всю таблицу»), а не бюджет пользователя
FN_TIMEOUT_MS = int(os.environ.get("NERAL_FN_TIMEOUT_MS", "15000"))
FN_MAX_BYTES = int(os.environ.get("NERAL_FN_MAX_MB", "20")) * 2 ** 20
PARAM_TYPES = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,), "object": (dict,),
               "array": (list,)}

pool = ConnectionPool(
    conninfo=f"host={os.environ['PGHOST']} port={os.environ.get('PGPORT', '5432')} dbname={os.environ['PGDATABASE']} "
             f"user={os.environ['PGUSER']} password={os.environ.get('PGPASSWORD', '')}",
    min_size=1, max_size=int(os.environ.get("NERAL_DB_POOL", "6")), kwargs={"row_factory": dict_row}, open=False)


@asynccontextmanager
async def lifespan(_app):
    pool.open(wait=True, timeout=60)
    yield
    pool.close()


app = FastAPI(title="Neral demo platform API", default_response_class=ORJSONResponse, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=5)  # точки: 9 МБ JSON → ~1 МБ
executor = ThreadPoolExecutor(max_workers=4)


@app.exception_handler(FileNotFoundError)
@app.exception_handler(pg_errors.UndefinedTable)
@app.exception_handler(pg_errors.UndefinedFunction)
@app.exception_handler(pg_errors.InvalidSchemaName)
async def no_data(_request: Request, _exc: Exception):
    # Сценарий в реестре, но его объектов нет (сборка в процессе подмены, ручное удаление) — 503, а не 500
    return ORJSONResponse({"detail": "Данные сценария недоступны: пересоберите его (neral build <id>)"},
                          status_code=503)


def q(sql: str, params: dict | tuple | None = None) -> list[dict]:
    with pool.connection() as conn:
        return conn.execute(sql, params).fetchall()


class SizedLRU:
    """LRU с лимитом по объёму (оценка — размер JSON), а не по числу записей."""

    def __init__(self, max_bytes: int):
        self.max, self.used, self.data, self.lock = max_bytes, 0, OrderedDict(), threading.Lock()

    def get(self, key):
        with self.lock:
            if key in self.data:
                self.data.move_to_end(key)
                return self.data[key][0]
        return None

    def put(self, key, value):
        size = len(orjson.dumps(value))
        if size > self.max // 4:  # один ответ не вытесняет весь кэш
            return
        with self.lock:
            if key in self.data:
                self.used -= self.data.pop(key)[1]
            self.data[key] = (value, size)
            self.used += size
            while self.used > self.max and self.data:
                self.used -= self.data.popitem(last=False)[1][1]


# ---------------------------------------------------------------- реестр и сценарии

class Scenario:
    """Развёрнутый сценарий: справочники и кэши живут, пока не сменится built_at в реестре."""

    def __init__(self, row: dict):
        self.id, self.slug, self.built_at = row["id"], row["slug"], row["built_at"]
        self.mart = f"{self.id}_mart"
        self.geo = DATA / "geo" / self.id
        self.cache = SizedLRU(CACHE_MB * 2 ** 20 // max(1, len(_registry.get("rows") or [1])))

    @cached_property
    def dashboard(self) -> dict:
        return json.loads(q(f"SELECT value::text AS v FROM {self.mart}.cfg_dashboard WHERE key = 'dashboard'")[0]["v"])

    @cached_property
    def nodes(self) -> dict[str, dict]:
        # обязательные колонки интерфейса hierarchy + необязательные атрибуты узла сценария (ответственный и т. п.)
        return {r["node_id"]: r for r in q(f"SELECT * FROM {self.mart}.hierarchy")}

    @cached_property
    def parents(self) -> set[str]:
        return {n["parent_id"] for n in self.nodes.values() if n["parent_id"]}

    def drillable(self, node_id: str) -> bool:
        """В узел можно провалиться: у него есть дочерние узлы или он лист с точками (is_leaf)."""
        n = self.nodes.get(node_id)
        return bool(n) and (n["is_leaf"] or node_id in self.parents)

    @cached_property
    def roots(self) -> dict[str, str]:
        return {n["view"]: i for i, n in self.nodes.items() if n["parent_id"] is None}

    @cached_property
    def features(self) -> dict[str, dict]:
        f = self.geo / "nodes.geojson"
        if not f.exists():
            return {}
        return {x["properties"]["node_id"]: x for x in json.loads(f.read_text())["features"]}

    @cached_property
    def background(self) -> bytes:
        return (self.geo / "background.geojson").read_bytes()

    @cached_property
    def meta(self) -> dict:
        d = self.dashboard
        m = {r["key"]: r["value"] for r in q(f"SELECT key, value FROM {self.mart}.meta")}
        cfg = {r["metric"]: r for r in q(f"SELECT metric, status_threshold::float, trend_threshold::float "
                                         f"FROM {self.mart}.cfg_metric")} if self._has("cfg_metric") else {}
        metrics = [{"metric": k, "metric_name": v["name"], "short": v.get("short", v["name"]),
                    "yoy_kind": v["yoy_kind"], "value_unit": v["value_unit"], "yoy_unit": v["yoy_unit"],
                    "unit_label": v.get("unit_label"), "digits": v.get("digits"),
                    "higher_is_better": v.get("higher_is_better", True),
                    "status_threshold": cfg.get(k, {}).get("status_threshold"),
                    "trend_threshold": cfg.get(k, {}).get("trend_threshold")} for k, v in d["metrics"].items()]
        views = {k: {"label": v["label"], "root": self.roots.get(v["hierarchy"]), "metrics": v["metrics"],
                     "filters": v.get("filters", []), "widgets": v["widgets"]} for k, v in d["views"].items()}
        return {"id": self.id, "slug": self.slug, "title": d["title"], "note": d.get("note"),
                "period": m.get("period"), "periods": d.get("periods", list(PERIODS)), "metrics": metrics,
                "filters": d.get("filters") or {}, "views": views, "built_at": self.built_at}

    @cached_property
    def filter_options(self) -> dict[str, list[dict]]:
        """Варианты фильтров из их таблиц-источников; parents — значения фильтров, от которых зависит этот."""
        filters = self.dashboard.get("filters") or {}
        out = {}
        for key, f in filters.items():
            deps = {d: filters[d]["value"] for d in f.get("depends_on", [])}
            text = f.get("text", f["value"])
            cols = [f["value"], text, *deps.values(), *(f.get("context") and [f["context"]] or [])]
            order = f.get("order") or [text]
            sel = ", ".join(dict.fromkeys(_ident(c) for c in cols + order))
            rows = q(f"SELECT DISTINCT {sel} FROM {self.mart}.{_ident(f['source'])} "
                     f"ORDER BY {', '.join(_ident(c) for c in order)}")
            seen, opts = set(), []
            for r in rows:
                k = (r[f["value"]], *(r[c] for c in deps.values()))
                if k in seen:
                    continue
                seen.add(k)
                o = {"value": r[f["value"]], "text": r[text], "parents": {d: r[c] for d, c in deps.items()}}
                if f.get("context"):
                    o["context"] = r[f["context"]]
                opts.append(o)
            out[key] = opts
        return out

    @cached_property
    def api(self) -> dict:
        """Функции витрины, открытые фронтенду: объявление из scenario.yaml → api (кладёт neral build)."""
        rows = q(f"SELECT value::text AS v FROM {self.mart}.cfg_dashboard WHERE key = 'api'")
        return json.loads(rows[0]["v"]) if rows else {}

    def fn(self, name: str, params: dict):
        """Вызов <mart>.<name>(p jsonb) → jsonb с тайм-аутом; ответ кэшируется до пересборки, если объявлено."""
        spec = self.api[name]
        body = orjson.dumps(params, option=orjson.OPT_SORT_KEYS)
        key = ("fn", name, hashlib.sha1(body).digest())  # параметры бывают большими (дерево кластеров)
        if spec["cache"]:
            hit = self.cache.get(key)
            if hit is not None:
                return hit
        try:
            with pool.connection() as conn, conn.transaction():
                conn.execute(f"SET LOCAL statement_timeout = {FN_TIMEOUT_MS}")
                res = conn.execute(f"SELECT {self.mart}.{name}(%s::jsonb) AS r", (body.decode(),)).fetchone()["r"]
        except pg_errors.QueryCanceled:
            raise HTTPException(504, f"Функция {name} не уложилась в {FN_TIMEOUT_MS} мс") from None
        except pg_errors.InvalidParameterValue as e:
            raise HTTPException(422, e.diag.message_primary or str(e)) from None
        size = len(orjson.dumps(res))
        if size > FN_MAX_BYTES:
            log.error("%s: функция %s вернула %d байт — больше предохранителя", self.id, name, size)
            raise HTTPException(500, f"Ответ функции {name} больше предохранителя {FN_MAX_BYTES // 2 ** 20} МБ")
        if spec["cache"]:
            self.cache.put(key, res)
        return res

    def _has(self, table: str) -> bool:
        return bool(q("SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
                      (self.mart, table)))

    def kpi(self, node: str, scope: str, period: str, month: date, flt: tuple) -> tuple:
        key = (node, scope, period, month, flt)
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        rows = q(f"SELECT * FROM {self.mart}.metric_values(%s, %s, %s, %s, %s::jsonb)",
                 (node, scope, period, month, json.dumps(dict(flt), ensure_ascii=False)))
        out: dict[str, dict] = {}
        for r in rows:
            n = out.setdefault(r["node_id"], {
                "id": r["node_id"], "name": r["node_name"], "type": r["node_type"], "level": r["level"],
                "level_name": r["level_name"], "manager_name": r.get("manager_name"),
                "manager_position": r.get("manager_position"),
                "lat": _f(r.get("latitude")), "lon": _f(r.get("longitude")), "metrics": {}})
            n["metrics"][r["metric"]] = {
                "value": _f(r["value"]), "yoy": _f(r["yoy"]), "short_term": _f(r["short_term"]),
                "trend_value": _f(r["trend_value"]), "status": r["status"], "trend": r["trend"]}
        res = tuple(out.values())
        self.cache.put(key, res)
        return res


_registry: dict = {"at": 0.0, "rows": None}
_scenarios: dict[str, Scenario] = {}
_reg_lock = threading.Lock()


def registry() -> dict[str, dict]:
    """slug → строка реестра для собранных сценариев (built_at не пуст). Перечитывается раз в REGISTRY_TTL с."""
    with _reg_lock:
        if _registry["rows"] is None or time.monotonic() - _registry["at"] > REGISTRY_TTL:
            try:
                rows = q("SELECT id, slug, title, version, status, built_at, attempt_at, checks_total, checks_failed "
                         "FROM platform.scenario WHERE built_at IS NOT NULL ORDER BY title")
            except (pg_errors.UndefinedTable, pg_errors.InvalidSchemaName):
                rows = []
            _registry.update(at=time.monotonic(), rows=rows)
        return {r["slug"]: r for r in _registry["rows"]}


def scenario(slug: str) -> Scenario:
    row = registry().get(slug)
    if row is None:
        raise HTTPException(404, f"Нет развёрнутого сценария {slug!r}")
    s = _scenarios.get(slug)
    if s is None or s.built_at != row["built_at"] or s.id != row["id"]:
        s = _scenarios[slug] = Scenario(row)
    return s


def _ident(name: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        raise HTTPException(500, f"Недопустимое имя в dashboard.yaml: {name!r}")
    return name


def _f(x):
    return None if x is None else float(x)


# ---------------------------------------------------------------- платформа

@app.get("/api/health")
def health():
    q("SELECT 1")
    return {"ok": True}


@app.get("/api/scenarios")
def get_scenarios():
    out = []
    for r in registry().values():
        item = {k: r[k] for k in ("id", "slug", "title", "version", "status", "built_at", "attempt_at",
                                  "checks_total", "checks_failed")}
        try:
            d = scenario(r["slug"]).dashboard
            item.update(dashboard_title=d["title"], note=d.get("note"), views=[v["label"] for v in d["views"].values()])
        except Exception:  # noqa: BLE001 — сломанный сценарий не должен ронять витрину списка
            item["unavailable"] = True
        out.append(item)
    return out


@app.get("/api/admin")
def get_admin():
    return {"delete_enabled": bool(ADMIN_TOKEN)}


@app.delete("/api/admin/scenarios/{scenario_id}")
def delete_scenario(scenario_id: str, request: Request):
    """Ручка для агентов и администраторов (скилл remove-demo-scenario). Снять сценарий с платформы: данные и запись реестра (platform.drop_scenario — единственное, что роль web
    может изменить), файлы виджетов. Код сценария в репозитории остаётся: полное удаление — neral remove."""
    if not ADMIN_TOKEN:
        raise HTTPException(404, "Удаление через web выключено: задайте NERAL_ADMIN_TOKEN в .env")
    if not hmac.compare_digest(request.headers.get("X-Admin-Token", ""), ADMIN_TOKEN):
        raise HTTPException(403, "Неверный токен администратора")
    row = next((r for r in registry().values() if r["id"] == scenario_id), None)
    if row is None:
        raise HTTPException(404, f"Нет развёрнутого сценария {scenario_id!r}")
    q("SELECT platform.drop_scenario(%s)", (scenario_id,))
    for d in (DATA / "geo" / scenario_id, DATA / "geo" / f".{scenario_id}.staging", DATA / "geo" / f".{scenario_id}.old"):
        shutil.rmtree(d, ignore_errors=True)
    with _reg_lock:
        _registry.update(rows=None)
    _scenarios.pop(row["slug"], None)
    log.warning("Сценарий %s снят с платформы через web (%s)", scenario_id, request.client.host if request.client else "?")
    return {"deleted": scenario_id}


# ---------------------------------------------------------------- сценарий

def _params(declared: dict, given: dict, from_query: bool) -> dict:
    """Параметры функции по объявлению: неизвестный, недостающий или неверного типа — 422. Из query-строки значения
    приводятся к объявленному типу (object и array — JSON)."""
    unknown = sorted(set(given) - set(declared))
    if unknown:
        raise HTTPException(422, f"Неизвестные параметры {unknown} (объявлены: {sorted(declared)})")
    out = {}
    for k, d in declared.items():
        if k not in given:
            if d.get("required"):
                raise HTTPException(422, f"Нет обязательного параметра {k}")
            continue
        v, t = given[k], d["type"]
        if from_query and t != "string":
            try:
                v = {"integer": int, "number": float, "boolean": lambda x: {"true": True, "false": False}[x],
                     "object": orjson.loads, "array": orjson.loads}[t](v)
            except (ValueError, KeyError, orjson.JSONDecodeError):
                raise HTTPException(422, f"Параметр {k}: ожидается {t}") from None
        if not isinstance(v, PARAM_TYPES[t]) or (isinstance(v, bool) and t in ("integer", "number")):
            raise HTTPException(422, f"Параметр {k}: ожидается {t}")
        if "enum" in d and v not in d["enum"]:
            raise HTTPException(422, f"Параметр {k}: одно из {d['enum']}")
        out[k] = v
    return out


def _fn(slug: str, name: str, given: dict, from_query: bool):
    s = scenario(slug)
    if name not in s.api:
        raise HTTPException(404, f"У сценария {slug!r} нет функции {name!r} (объявлены: {sorted(s.api)})")
    return s.fn(name, _params(s.api[name]["params"], given, from_query))


@app.get("/api/{slug}/fn/{name}")
def get_fn(slug: str, name: str, request: Request):
    """Функция сценария из scenario.yaml → api; параметры — query-строкой."""
    return _fn(slug, name, dict(request.query_params), True)


@app.post("/api/{slug}/fn/{name}")
async def post_fn(slug: str, name: str, request: Request):
    """Функция сценария; параметры — JSON-объектом в теле (вложенные object/array, большие наборы)."""
    try:
        body = orjson.loads(await request.body() or b"{}")
    except orjson.JSONDecodeError:
        raise HTTPException(422, "Тело — JSON-объект параметров") from None
    if not isinstance(body, dict):
        raise HTTPException(422, "Тело — JSON-объект параметров")
    return await run_in_threadpool(_fn, slug, name, body, False)


@app.get("/api/{slug}/config")
def get_config(slug: str):
    """Конфиг страницы сценария — dashboard.yaml в версии собранных данных."""
    return scenario(slug).dashboard


@app.get("/api/{slug}/files/{path:path}")
def get_data_file(slug: str, path: str):
    """Файлы, выгруженные hooks.export при сборке (геометрия и т. п.), в версии собранных данных."""
    s = scenario(slug)
    f = s.geo / path
    if not DATA_FILE_RE.match(path) or ".." in path or not f.is_file():
        raise HTTPException(404, "Нет файла")
    return FileResponse(f, headers={"Cache-Control": "no-cache"})


@app.get("/api/{slug}/meta")
def get_meta(slug: str):
    return scenario(slug).meta


@app.get("/api/{slug}/filters")
def get_filters(slug: str):
    return scenario(slug).filter_options


@app.get("/api/{slug}/geo/background")
def get_background(slug: str):
    return Response(scenario(slug).background, media_type="application/geo+json",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/{slug}/web/{path:path}")
def get_web_file(slug: str, path: str):
    """Кастомизация сценария без пересборки web: theme.json, overrides.css, assets/* из scenarios/<id>/web/."""
    s = scenario(slug)
    if not WEB_FILE_RE.match(path) or ".." in path:
        raise HTTPException(404, "Нет файла")
    f = SCENARIOS / s.id / "web" / path
    if not f.is_file():
        # тема и стили необязательны: пустой ответ вместо 404, чтобы в консоли браузера не было ложных ошибок
        if path == "theme.json":
            return ORJSONResponse({}, headers={"Cache-Control": "no-cache"})
        if path == "overrides.css":
            return Response("/* у сценария нет overrides.css */", media_type="text/css", headers={"Cache-Control": "no-cache"})
        raise HTTPException(404, "Нет файла")
    return FileResponse(f, headers={"Cache-Control": "no-cache"})


def _path(s: Scenario, node_id: str) -> list[dict]:
    path, cur = [], node_id
    while cur:
        n = s.nodes[cur]
        path.append({"id": cur, "name": n["node_name"], "level_name": n["level_name"]})
        cur = n["parent_id"]
    return path[::-1]


def _no_data(n: dict) -> bool:
    return all(m["status"] == "no_data" for m in n["metrics"].values())


def _context(s: Scenario, view: str, node: str, period: str, month: date, params: dict) -> tuple:
    """Контекст экрана проверяется по dashboard.yaml; фильтры — кортежем (часть ключа кэша)."""
    meta = s.meta
    if view not in meta["views"]:
        raise HTTPException(404, f"Нет view {view!r}")
    if node not in s.nodes or s.nodes[node]["view"] != s.dashboard["views"][view]["hierarchy"]:
        raise HTTPException(404, f"Нет узла {node} в view {view}")
    if period not in meta["periods"]:
        raise HTTPException(422, f"period — одно из {meta['periods']}")
    if month.day != 1:
        raise HTTPException(422, "month — первое число месяца")
    allowed = set(meta["views"][view]["filters"])
    bad = sorted(set(params) - allowed)
    if bad:
        raise HTTPException(422, f"Фильтры {bad} недоступны во view {view} (доступны: {sorted(allowed)})")
    flt = tuple(sorted((k, str(v)) for k, v in params.items() if v != ""))
    opts = s.filter_options
    unknown = [f"{k}={v}" for k, v in flt if not any(str(o["value"]) == v for o in opts.get(k, []))]
    if unknown:  # иначе опечатка в значении даёт «нет данных», а не ошибку
        raise HTTPException(422, f"Нет таких значений фильтров: {', '.join(unknown)}")
    return flt


@app.get("/api/{slug}/screen")
def get_screen(slug: str, request: Request, view: str, node: str, period: str, month: date):
    """Экран: узел + breadcrumb + дочерние узлы. Фильтры — параметры с ключами из dashboard.yaml (только фильтры
    view). Если в узле после фильтров нет данных — поднимаемся к ближайшему родителю с данными, adjusted = true."""
    s = scenario(slug)
    meta = s.meta
    params = {k: v for k, v in request.query_params.items() if k not in ("view", "node", "period", "month")}
    flt = _context(s, view, node, period, month, params)
    requested = node
    while True:
        self_f = executor.submit(s.kpi, node, "self", period, month, flt)
        kids_f = executor.submit(s.kpi, node, "children", period, month, flt)
        me = self_f.result()[0]
        if not _no_data(me) or s.nodes[node]["parent_id"] is None:
            break
        node = s.nodes[node]["parent_id"]
    kids = kids_f.result()
    n = s.nodes[node]
    child_type = "outlet" if n["is_leaf"] else "geo"
    view_metrics = set(meta["views"][view]["metrics"])
    children = []
    for k in kids:
        if child_type == "outlet":  # тысячи точек: только метрики view — ответ в 5/3 раза меньше
            k = {**k, "metrics": {m: v for m, v in k["metrics"].items() if m in view_metrics}}
        children.append({**k, "has_children": child_type == "geo" and s.drillable(k["id"]), "no_data": _no_data(k)})
    feats = s.features
    geometry = {"type": "FeatureCollection",
                "features": [feats[k["id"]] for k in children if k["id"] in feats]} if child_type == "geo" else None
    return {
        "view": view, "node": {**me, "has_children": True}, "requested_node": requested,
        "adjusted": node != requested, "path": _path(s, node), "child_type": child_type,
        "children": children, "geometry": geometry, "outline": feats.get(node),
    }


class GroupsRequest(BaseModel):
    view: str
    node: str
    period: str
    month: date
    filters: dict[str, str | int] = {}
    groups: dict[str, str]  # «точка или группа → родительская группа» — дерево кластеров всех масштабов


@app.post("/api/{slug}/groups")
def post_groups(slug: str, body: GroupsRequest):
    """Метрики и ответственный групп точек листа (кластеры карты, интерфейс group_values). Один запрос на экран:
    дерево кластеров всех масштабов, дальше зум карты данных не запрашивает."""
    s = scenario(slug)
    flt = _context(s, body.view, body.node, body.period, body.month, body.filters)
    if not s.nodes[body.node]["is_leaf"]:
        raise HTTPException(422, f"Узел {body.node} — не лист: у него нет точек")
    if len(body.groups) > MAX_GROUP_EDGES:
        raise HTTPException(413, f"Слишком большое дерево групп: {len(body.groups)} > {MAX_GROUP_EDGES}")
    groups = orjson.dumps(body.groups, option=orjson.OPT_SORT_KEYS).decode()
    key = ("groups", body.node, body.period, body.month, flt, hashlib.sha1(groups.encode()).hexdigest())
    hit = s.cache.get(key)
    if hit is not None:
        return hit
    view_metrics = set(s.meta["views"][body.view]["metrics"])
    rows = q(f"SELECT * FROM {s.mart}.group_values(%s, %s, %s, %s::jsonb, %s::jsonb)",
             (body.node, body.period, body.month, json.dumps(dict(flt), ensure_ascii=False), groups))
    out: dict[str, dict] = {}
    for r in rows:
        g = out.setdefault(r["node_id"], {"manager_name": r["manager_name"],
                                          "manager_position": r["manager_position"], "metrics": {}})
        if r["metric"] in view_metrics:
            g["metrics"][r["metric"]] = {
                "value": _f(r["value"]), "yoy": _f(r["yoy"]), "short_term": _f(r["short_term"]),
                "trend_value": _f(r["trend_value"]), "status": r["status"], "trend": r["trend"]}
    s.cache.put(key, out)
    return out


# ---------------------------------------------------------------- фронтенд: / — список сценариев, /<slug>/ — дашборд

if STATIC.exists():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    @app.get("/{slug}")
    def slug_redirect(slug: str):
        if slug in RESERVED or "." in slug:
            raise HTTPException(404)
        return Response(status_code=307, headers={"Location": f"/{slug}/"})

    @app.get("/")
    @app.get("/{slug}/")
    def spa(slug: str | None = None):
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})
