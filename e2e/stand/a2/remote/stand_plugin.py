"""Плагин pytest стенда (`-p stand_plugin`, путь — PYTHONPATH на ВМ): маркер `exclusive` и шаги воркеров xdist.

Под xdist `-s` не работает (R14): записи логгера `e2e` (шаги `step()` обвязки) воркер пишет в файл
`$STAND_LOGS/<набор>-<воркер>.log` и строкой `[<набор>/<воркер>] …` — в поток прогона `$STAND_LIVE`, который стенд
выводит в терминал. Без xdist шаги идут, как прежде, через `-s` и `log_cli`.
"""

import logging
import os
from pathlib import Path


class _Live(logging.Handler):
    """Строка на запись — дозаписью в общий поток (строка меньше PIPE_BUF пишется целиком)."""

    def __init__(self, path: str, prefix: str):
        super().__init__(logging.INFO)
        self.path, self.prefix = path, prefix

    def emit(self, record):
        try:
            msg = self.format(record).replace("\n", " ")
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"{self.prefix}{msg}\n")
        except Exception:
            self.handleError(record)


def pytest_configure(config):
    config.addinivalue_line("markers", "exclusive: монопольный тест (пороги времени) — отдельным проходом стенда")
    wid = os.environ.get("PYTEST_XDIST_WORKER")
    logs, live, name = os.environ.get("STAND_LOGS"), os.environ.get("STAND_LIVE"), os.environ.get("STAND_SET", "set")
    if not wid or not logs:
        return
    Path(logs).mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S")
    lg = logging.getLogger("e2e")
    fh = logging.FileHandler(Path(logs) / f"{name}-{wid}.log", encoding="utf-8")
    fh.setLevel(logging.INFO)
    fh.setFormatter(fmt)
    lg.addHandler(fh)
    if live:
        lh = _Live(live, f"[{name}/{wid}] ")
        lh.setFormatter(fmt)
        lg.addHandler(lh)
    if lg.getEffectiveLevel() > logging.INFO:
        lg.setLevel(logging.INFO)
