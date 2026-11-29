"""Конфиг модели и механизма — только из окружения (R29); `.env` каталога запуска дополняет недостающее.

Ключ модели никогда не попадает в журнал, трейс и окружение кода пакета.
"""

import os
from pathlib import Path

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"   # временный прямой выход (решение владельца 2026-10-07)


class ConfigError(Exception):
    pass


def _dotenv(path: Path) -> dict:
    out = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[k] = v
    return out


def environ() -> dict:
    """Окружение процесса, дополненное `.env` текущего каталога (заданное в окружении сильнее)."""
    env = _dotenv(Path.cwd() / ".env")
    env.update(os.environ)
    return env


class Config:
    def __init__(self, env: dict):
        self.base_url = env.get("LLM_BASE_URL") or DEFAULT_BASE_URL
        self.api_key = env.get("LLM_API_KEY", "")
        t = env.get("LLM_TIMEOUT_S")
        if not t:
            raise ConfigError("не задан LLM_TIMEOUT_S — таймаут одного вызова модели, секунды (умолчания нет до замеров)")
        try:
            self.timeout = float(t)
        except ValueError:
            raise ConfigError(f"LLM_TIMEOUT_S = {t!r}: нужно число секунд") from None
        if not self.api_key:
            raise ConfigError("не задан LLM_API_KEY — ключ модели (окружение или .env)")
        self.max_llm_calls = int(env.get("MAX_LLM_CALLS") or 50)
        self.max_fact_text = int(env.get("MAX_FACT_TEXT") or 200)
