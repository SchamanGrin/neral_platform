"""BI starter задания Larch Valley: минимальный API, проверяющий цепочку «репозиторий → деплой → сайт».

Это НЕ решение кейса: здесь только подключение к ClickHouse (`SELECT 1`) и видимый маркер сборки. Ваш
анализ и визуализация заменяют содержимое этого каталога; платформа оставляет себе инструменты и
сборку.

Контракт платформы (lab/runtime/README.md, «BI — платформенный сервис визуализации»):
  `app`            — ASGI-приложение FastAPI (импортирует платформенный загрузчик)
  `GET /healthz`   — 200 без обращения к базе (готовность сервиса)
  `/`, `/assets/*` — собранный frontend из `BI_STATIC_DIR` (решение отдаёт его само)
Зависимости — только `fastapi`, `uvicorn` и стандартная библиотека: установок и сети в рантайме нет.
Пароль приходит из окружения (`CLICKHOUSE_CANDIDATE_PASSWORD`), в ответах и журнале его нет.
"""

from __future__ import annotations

import os
import urllib.error
import urllib.request
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

STARTER = "larch-valley-starter-1"
STATIC = Path(os.environ.get("BI_STATIC_DIR", "/solution/current/static"))
CH_HOST = os.environ.get("BI_CLICKHOUSE_HOST", "clickhouse")
CH_PORT = os.environ.get("BI_CLICKHOUSE_PORT", "8123")
CH_USER = os.environ.get("BI_CLICKHOUSE_USER", "candidate")
CH_PASSWORD = os.environ.get("CLICKHOUSE_CANDIDATE_PASSWORD", "")

app = FastAPI(title="Larch Valley — BI starter", docs_url=None, redoc_url=None, openapi_url=None)


def clickhouse_select1() -> tuple[bool, int | None, str]:
    """Один POST `SELECT 1` к HTTP-интерфейсу ClickHouse: пароль только в заголовке, текста ошибки наружу нет."""
    if not CH_PASSWORD:
        return False, None, "ConfigError"
    request = urllib.request.Request(
        f"http://{CH_HOST}:{CH_PORT}/?default_format=TSVRaw", data=b"SELECT 1", method="POST",
        headers={"X-ClickHouse-User": CH_USER, "X-ClickHouse-Key": CH_PASSWORD,
                 "Content-Type": "text/plain"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read(1024).decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as exc:
        exc.read()
        return False, None, f"HTTP{exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, None, type(exc).__name__
    try:
        return True, int(body), ""
    except ValueError:
        return False, None, "BadResponse"


@app.get("/healthz")
def healthz():
    return {"ok": True, "starter": STARTER}


@app.get("/api/ping")
def ping():
    ok, value, error = clickhouse_select1()
    return JSONResponse({"ok": ok, "value": value, "error": error or None, "starter": STARTER},
                        status_code=200 if ok else 503)


if (STATIC / "index.html").is_file():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    @app.get("/{path:path}", include_in_schema=False)
    def index(path: str = ""):
        return FileResponse(STATIC / "index.html")
