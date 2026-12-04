"""BI ВМ задания (B2, ADR-014): минимальный FastAPI-сервис визуализации — нейтральный технический пример.

Это платформенный сервис, не решение кейса: единственный запрос к ClickHouse — технический
`SELECT 1` от пользователя candidate (проверка подключения). Страница фронтенда показывает результат.
Витрин, формул и дашборда здесь нет и быть не должно (ADR-040).

Контракт:
  GET /healthz          — готовность процесса (без обращения к базе), для healthcheck контейнера
  GET /api/ping         — технический запрос к ClickHouse; 200 {"ok": true, "value": 1} или
                          503 {"ok": false, "value": null, "error": "<тип без секретов>"}; тайм-аут и
                          недоступность базы не роняют сервис
  GET /, /assets/*      — собранный фронтенд (React/TS, Vite)

Префикс /bi/ — дело только Caddy (handle_path снимает его до сервиса) и vite base (браузер грузит
/bi/assets/… и ходит в /bi/api/…): сам сервис про префикс не знает и слушает пути без него.
API вызывается с того же origin.

Секреты: пароль candidate приходит только из окружения (CLICKHOUSE_CANDIDATE_PASSWORD — то же имя, что
compose отдаёт сервису bi через solution-env, никаких других секретов bi не получает), в ответах и журнале
его нет; текст исключений наружу не отдаётся (в нём может быть адрес/реквизиты) — только имя класса.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path
import urllib.error
import urllib.request

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

STATIC = Path(os.environ.get("BI_STATIC_DIR", "/app/static"))
CH_HOST = os.environ.get("BI_CLICKHOUSE_HOST", "clickhouse")
CH_PORT = os.environ.get("BI_CLICKHOUSE_PORT", "8123")
CH_USER = os.environ.get("BI_CLICKHOUSE_USER", "candidate")
CH_PASSWORD = os.environ.get("CLICKHOUSE_CANDIDATE_PASSWORD", "")
CH_TIMEOUT = float(os.environ.get("BI_CLICKHOUSE_TIMEOUT", "5"))

app = FastAPI(title="Neral BI Lab — BI", docs_url=None, redoc_url=None, openapi_url=None)


def clickhouse_ping(password: str = "") -> tuple[bool, int | None, str]:
    """Один POST к HTTP-интерфейсу ClickHouse: SELECT 1. Возвращает (ok, value, error_type).

    Пароль — только в заголовке X-ClickHouse-Key, не в URL; текст исключения наружу не отдаётся
    (в нём может быть адрес/реквизиты), только имя класса."""
    pwd = password or CH_PASSWORD
    if not pwd:
        return False, None, "ConfigError"
    req = urllib.request.Request(
        f"http://{CH_HOST}:{CH_PORT}/?default_format=TSVRaw", data=b"SELECT 1", method="POST",
        headers={"X-ClickHouse-User": CH_USER, "X-ClickHouse-Key": pwd, "Content-Type": "text/plain"})
    try:
        with urllib.request.urlopen(req, timeout=CH_TIMEOUT) as resp:
            body = resp.read(1024).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as e:
        e.read()
        return False, None, f"HTTP{e.code}"
    except (urllib.error.URLError, OSError, socket.timeout) as e:
        return False, None, type(e).__name__
    try:
        return True, int(body), ""
    except ValueError:
        return False, None, "BadResponse"


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/ping")
def ping():
    ok, value, err = clickhouse_ping()
    return JSONResponse({"ok": ok, "value": value, "error": err or None}, status_code=200 if ok else 503)


# статика фронтенда: /assets/* и index.html для / (SPA без маршрутов; префикс /bi/ снимает Caddy).
# Каталог может отсутствовать вне образа (dev только API); в образе он есть всегда.
if STATIC.exists():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")
    index = STATIC / "index.html"

    @app.get("/", include_in_schema=False)
    @app.get("/{path:path}", include_in_schema=False)
    def index_html(path: str = ""):
        return FileResponse(index)
