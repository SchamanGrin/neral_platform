"""Сервис отчётов (`reports-service`): HTTP API, очередь прогонов, хранилище документов поверх механизма `neral_reports`.

Процессы — `migrate`, `api`, `worker` (спека задачи reports-service, R37). Сервис не знает хоста: хост подключается
конфигом инсталляции, токеном и вставкой виджета.
"""

import os

from neral_reports import __version__ as ENGINE_VERSION

API_VERSION = "1.0.0"


def version() -> str:
    """Версия сборки для `/health`: тег образа (`REPORTS_VERSION`, git SHA) или версия механизма в разработке."""
    return os.environ.get("REPORTS_VERSION") or f"dev-{ENGINE_VERSION}"
