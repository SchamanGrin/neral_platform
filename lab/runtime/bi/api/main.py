"""BI ВМ задания (B2, ADR-014): платформенный FastAPI-загрузчик сервиса визуализации.

Это НЕ решение кейса. Платформа здесь выбирает всё, кроме самого решения: фреймворк и версии (requirements.txt),
точку входа (uvicorn → api.main:app), каталоги (решение — $BI_SOLUTION_DIR/api/main.py read-only, по умолчанию
/solution/current/api/main.py — layout тома bi-solution, который переключает lab.sh bi-deploy; собранный frontend —
BI_STATIC_DIR read-only), secrets (только пароль ClickHouse candidate). Из репозитория решения в контейнер
попадают только разрешённые исходники (lab.sh bi-deploy, allowlist) — никаких package.json, конфигов и
lifecycle-скриптов.

Два режима:
  нет $BI_SOLUTION_DIR/api/main.py — нейтральный технический пример платформы (SELECT 1 к ClickHouse, страница
                            «подключение работает»): штатный стек без решения (current/ в томе нет) и после отказа
                            первого деплоя (снимок убран в failed/); статика — тоже из образа (BI_FALLBACK_STATIC_DIR);
  есть main.py      — платформа импортирует его как модуль `solution_main` (один фиксированный путь, не exec
                     произвольного кода хостом) и обслуживает его ASGI-приложение `app`. Решение получает те же
                     окружение (CLICKHOUSE_CANDIDATE_PASSWORD, BI_CLICKHOUSE_*) и те же ограничения контейнера.

Контракт решения (lab/runtime/README.md, «Решение bi/»):
  app               — ASGI-приложение (FastAPI) с атрибутом `app` в /solution/api/main.py; импортирует платформа
  GET /healthz      — 200 без обращения к базе (healthcheck); если роута нет — платформа добавляет свой
  /, /assets/*      — собранный frontend из BI_STATIC_DIR (/solution/current/static, read-only): решение отдаёт
                      его само (StaticFiles + index), платформа страницу решения не подменяет
  Секреты в ответах и журнале — ответственность решения; платформа их не логирует.

Префикс /bi/ — дело только Caddy (handle_path снимает его до сервиса) и vite base (браузер грузит
/bi/assets/… и ходит в /bi/api/…): сам сервис про префикс не знает и слушает пути без него.

Секреты: пароль candidate приходит только из окружения (CLICKHOUSE_CANDIDATE_PASSWORD — то же имя, что
compose отдаёт сервису bi через solution-env, никаких других секретов bi не получает), в ответах и журнале
примера его нет; текст исключений наружу не отдаётся (в нём может быть адрес/реквизиты) — только имя класса.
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

STATIC = Path(os.environ.get("BI_STATIC_DIR", "/solution/current/static"))
FALLBACK_STATIC = Path(os.environ.get("BI_FALLBACK_STATIC_DIR", "/app/static"))
SOLUTION = Path(os.environ.get("BI_SOLUTION_DIR", "/solution/current"))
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


# статика фронтенда нейтрального примера: /assets/* и index.html для / (SPA без маршрутов; префикс /bi/
# снимает Caddy). Берётся из BI_STATIC_DIR (том решения), если она там есть, иначе — из образа.
static_dir = STATIC if (STATIC / "index.html").is_file() else FALLBACK_STATIC
if static_dir.exists():
    app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")
    index = static_dir / "index.html"

    @app.get("/", include_in_schema=False)
    @app.get("/{path:path}", include_in_schema=False)
    def index_html(path: str = ""):
        return FileResponse(index)


# --- решение bi/api (lab.sh bi-deploy) -----------------------------------------------------------------
# Маркер «идёт импорт main.py решения» в sys.modules — общий для всех копий этого загрузчика в процессе:
# main.py решения может быть копией загрузчика (технический пример сценария B2 — копия платформенного
# примера с доп. роутом) и тогда сам вызывает build_app(). Без маркера получался бесконечный рекурсивный
# импорт: RecursionError → приложение-заглушка отдаёт /healthz 503 → контейнер не становится healthy →
# bi-deploy откатывает снимок, а логи неудачной версии уничтожаются пересозданием контейнера (живой run7:
# Vite собрался, новая версия не стала healthy, причина при откате потеряна).
_SOLUTION_IMPORT_MARK = "neral_bi.solution_importing"


def load_solution() -> FastAPI | None:
    """Решение из $BI_SOLUTION_DIR/api/main.py или None, если его нет (нейтральный пример платформы).
    Импортируется как модуль `solution_main` с корнем /solution/api в sys.path (его собственные импорты —
    только соседние файлы решения и зависимости платформы из requirements.txt). Платформа не исполняет на
    хосте ничего из решения. Повторный (реентерабельный) импорт возвращает None: main.py решения — копия
    этого загрузчика, она уже обслуживает нейтральное приложение копии."""
    main = SOLUTION / "api" / "main.py"
    if not main.is_file():
        return None
    import importlib.util
    import sys
    if _SOLUTION_IMPORT_MARK in sys.modules:
        return None
    api_dir = str(main.parent)
    if api_dir not in sys.path:
        sys.path.insert(0, api_dir)
    spec = importlib.util.spec_from_file_location("solution_main", main)
    module = importlib.util.module_from_spec(spec)
    sys.modules[_SOLUTION_IMPORT_MARK] = module
    try:
        sys.modules["solution_main"] = module
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(_SOLUTION_IMPORT_MARK, None)
    solution_app = getattr(module, "app", None)
    if solution_app is None:
        raise RuntimeError("solution api/main.py has no `app`")
    return solution_app


def build_app() -> FastAPI:
    """Приложение, которое обслуживает uvicorn: решение, если оно задеплоено, иначе нейтральный пример.
    Решение обязано отвечать /healthz (без базы): если роута нет — платформа добавляет свой поверх.
    Решение, упавшее на импорте, НЕ подменяется нейтральной страницей молча: сервис поднимается, но /healthz
    отвечает 503 с типом ошибки (без текста) — контейнер unhealthy, lab.sh bi-deploy откатывает прежний снимок."""
    try:
        solution_app = load_solution()
    except Exception as e:
        error_type = "Solution" + type(e).__name__  # e удаляется по выходе из except — фиксируем до замыкания
        broken = FastAPI(title="Neral BI Lab — BI (solution failed)", docs_url=None, redoc_url=None, openapi_url=None)

        @broken.get("/healthz")
        def healthz_broken():
            return JSONResponse({"ok": False, "error": error_type}, status_code=503)

        return broken
    if solution_app is None:
        return app
    if not any(getattr(r, "path", None) == "/healthz" for r in solution_app.routes):
        solution_app.add_api_route("/healthz", healthz, include_in_schema=False)
    return solution_app


app = build_app()
