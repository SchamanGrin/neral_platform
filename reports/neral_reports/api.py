"""API для кода пакета: декоратор `tool`, результат `Facts`, доступ к данным `Query`.

Тул — функция `f(q: Query, <аргументы>) -> Facts` с типизированной сигнатурой и docstring; схема аргументов для
модели и справка для автора строятся из неё (`toolschema`). Данные тул получает только через `q(<имя запроса>, …)`.
"""

import math
from decimal import Decimal


def tool(fn):
    """Отмечает функцию пакета как тул; схема строится при загрузке пакета в исполнителе."""
    fn.__nr_tool__ = True
    return fn


class Query:
    """Доступ тула к именованным и построенным запросам пакета; исполнение — в основном процессе (брокер)."""

    def __init__(self, transport):
        self._transport = transport

    def __call__(self, name: str, **params):
        return self._transport("query", {"name": name, "params": params})

    def metric(self, metric: str, by=(), filters=None, **params):
        return self._transport("metric", {"metric": metric, "by": list(by), "filters": filters or {},
                                          "params": params})


class Facts:
    """Факты тула и, по желанию, таблица. Ключ факта — строка, уникальная в пределах вызова тула."""

    def __init__(self):
        self.items: list[dict] = []
        self.tables: list[dict] = []

    def add(self, key: str, value, unit: str | None = None, format: dict | None = None) -> "Facts":
        if any(f["key"] == key for f in self.items):
            raise ValueError(f"факт с ключом {key} уже есть")
        self.items.append({"key": key, "value": _plain(value), "unit": unit, "format": format or {}})
        return self

    def table(self, rows, key=None, name: str = "table") -> "Facts":
        self.tables.append({"name": name, "rows": [dict(r) for r in rows], "key": list(key) if key else None})
        return self


def _plain(v):
    """Значение факта — число, строка или null; Decimal и float приводятся к числу без потери смысла."""
    if v is None or isinstance(v, (bool, str)):
        return v
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            raise ValueError("значение факта — NaN или бесконечность")
        return int(v) if v.is_integer() else v
    if isinstance(v, int):
        return v
    raise TypeError(f"значение факта должно быть числом, строкой или None, а не {type(v).__name__}")
