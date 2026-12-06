"""Фикстура решения шага 7c сценария B2: самостоятельный API (`solution_7c_api.py`).

Один и тот же файл готовит сценарий на ВМ (`test_b2_runtime.py`) и использует адресный тест загрузчика
(`lab/runtime/test_runtime.py`): тест проверяет ровно то, что деплоится, а не ручную копию. Исходник —
обычный FastAPI-модуль; хост его не импортирует (fastapi есть только в образе bi) — файл лишь копируется
как `api/main.py` решения.
"""

from __future__ import annotations

import shutil
from pathlib import Path

SOLUTION_API_SOURCE = Path(__file__).with_name("solution_7c_api.py")


def write_solution_api(api_dir: Path) -> Path:
    """Кладёт фикстуру в `<api_dir>/main.py` — единственный фиксированный путь API решения (lab.sh bi-deploy)."""
    api_dir.mkdir(parents=True, exist_ok=True)
    dst = api_dir / "main.py"
    shutil.copyfile(SOLUTION_API_SOURCE, dst)
    return dst
