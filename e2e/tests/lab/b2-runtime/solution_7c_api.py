"""API технического решения шага 7c сценария B2 — самостоятельный нейтральный FastAPI.

Это НЕ копия платформенного загрузчика (`lab/runtime/bi/api/main.py`) и не предметное решение: минимальный
API «подключение к ClickHouse работает» — реальный SELECT 1 к базе через env сервиса bi — плюс маркер
деплоя 7c и раздача собранного frontend из BI_STATIC_DIR (контракт решения: `/, /assets/*` отдаёт само
решение, платформа страницу не подменяет). Сценарий кладёт этот файл как `api/main.py` решения (layout
bi-deploy), загрузчик платформы импортирует его как модуль `solution_main` и обслуживает его `app`.
Своего `/healthz` файл не задаёт: платформа добавляет свой, если у решения такого роута нет (контракт
загрузчика).

Хост этот модуль не импортирует (fastapi установлен только в образе): файл копируется в решение и
исполняется в контейнере bi, либо в тесте загрузчика — с stub-модулем fastapi.
"""

from __future__ import annotations

import os
import socket
import urllib.error
import urllib.request

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

# Собранный frontend снимка bi-deploy (compose: BI_STATIC_DIR=/solution/current/static), read-only.
STATIC = Path(os.environ.get("BI_STATIC_DIR", "/solution/current/static"))

CH_HOST = os.environ.get("BI_CLICKHOUSE_HOST", "clickhouse")
CH_PORT = os.environ.get("BI_CLICKHOUSE_PORT", "8123")
CH_USER = os.environ.get("BI_CLICKHOUSE_USER", "candidate")
CH_PASSWORD = os.environ.get("CLICKHOUSE_CANDIDATE_PASSWORD", "")
CH_TIMEOUT = float(os.environ.get("BI_CLICKHOUSE_TIMEOUT", "5"))

app = FastAPI(title="Neral BI Lab — решение 7c", docs_url=None, redoc_url=None, openapi_url=None)


def clickhouse_select_1() -> tuple[bool, int | None, str]:
    """Один POST к HTTP-интерфейсу ClickHouse: SELECT 1. Возвращает (ok, value, error_type).

    Пароль — только в заголовке X-ClickHouse-Key, не в URL; текст исключения наружу не отдаётся
    (в нём может быть адрес/реквизиты), только имя класса."""
    if not CH_PASSWORD:
        return False, None, "ConfigError"
    req = urllib.request.Request(
        f"http://{CH_HOST}:{CH_PORT}/?default_format=TSVRaw", data=b"SELECT 1", method="POST",
        headers={"X-ClickHouse-User": CH_USER, "X-ClickHouse-Key": CH_PASSWORD, "Content-Type": "text/plain"})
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


@app.get("/api/ping")
def ping():
    ok, value, err = clickhouse_select_1()
    return JSONResponse({"ok": ok, "value": value, "error": err or None}, status_code=200 if ok else 503)


@app.get("/api/deployed", include_in_schema=False)
def deployed():
    return {"deployed": "7c"}


# Собранный frontend: /assets/* — реальные файлы Vite, / — index.html. Префикс /bi/ снимает Caddy.
# Catch-all здесь не нужен и опасен: он затенил бы /healthz, который платформа добавляет после импорта.
if (STATIC / "index.html").is_file():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def index_html():
        return FileResponse(STATIC / "index.html")
