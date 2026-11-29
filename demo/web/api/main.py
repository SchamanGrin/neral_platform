"""API платформы Neral demo: один сервис на все сценарии из реестра platform.scenario.

Схема сценария берётся из реестра, не из запроса. Смысла данных API не знает: отдаёт конфиг страницы
(cfg_dashboard), функции витрины, объявленные в scenario.yaml → api (/api/<slug>/fn/<name> — параметры по
объявлению, тайм-аут и предохранитель размера), файлы выгрузки hooks.export (/api/<slug>/files/<path>) и файлы
кастомизации (/api/<slug>/web/theme.json, overrides.css). Кэши живут до пересборки сценария (ключ — built_at из
реестра): после neral build перезапуск web не нужен.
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
from contextlib import asynccontextmanager
from functools import cached_property
from pathlib import Path

import orjson
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, ORJSONResponse, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

APP_DIR = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("NERAL_DATA_DIR", APP_DIR / "data"))
STATIC = Path(os.environ.get("NERAL_STATIC_DIR", APP_DIR / "frontend" / "dist"))
SCENARIOS = Path(os.environ.get("NERAL_SCENARIOS_DIR", APP_DIR.parent / "scenarios"))
CACHE_MB = int(os.environ.get("NERAL_CACHE_MB", "128"))  # на воркер; одна запись — не больше четверти
REGISTRY_TTL = 3.0
# Ручка удаления сценария (для агентов и администраторов, в интерфейсе её нет) — только если задан токен
ADMIN_TOKEN = os.environ.get("NERAL_ADMIN_TOKEN", "")
log = logging.getLogger("uvicorn.error")
RESERVED = {"api", "assets", "health", "scenarios", "platform", "public"}  # = neral_core.scenario.RESERVED
WEB_FILE_RE = re.compile(r"^(theme\.json|overrides\.css|assets/[A-Za-z0-9._/-]+)$")
DATA_FILE_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
# Лимиты функций сценария (/api/<slug>/fn/<name>): тайм-аут запроса к базе и предохранитель размера ответа —
# защита общего web от ошибки сценария («функция вернула всю таблицу»), а не бюджет пользователя
FN_TIMEOUT_MS = int(os.environ.get("NERAL_FN_TIMEOUT_MS", "30000"))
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
app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=5)  # большие JSON сжимаются в 5–10 раз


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
        self.files = DATA / "geo" / self.id  # выгрузка hooks.export
        self.cache = SizedLRU(CACHE_MB * 2 ** 20 // max(1, len(_registry.get("rows") or [1])))

    @cached_property
    def dashboard(self) -> dict:
        return json.loads(q(f"SELECT value::text AS v FROM {self.mart}.cfg_dashboard WHERE key = 'dashboard'")[0]["v"])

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
            item.update(dashboard_title=d["title"], note=d.get("note"))
            if isinstance(d.get("views"), dict):  # подписи разделов страницы, если сценарий их объявил
                item["views"] = [v["label"] for v in d["views"].values() if isinstance(v, dict) and "label" in v]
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
    f = s.files / path
    if not DATA_FILE_RE.match(path) or ".." in path or not f.is_file():
        raise HTTPException(404, "Нет файла")
    return FileResponse(f, headers={"Cache-Control": "no-cache"})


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
