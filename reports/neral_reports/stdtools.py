"""Стандартные тулы модуля: схемы аргументов (для проверки пакета и для модели). Расчёты — `calc.py` (веха 2).

Данные тул берёт именованным запросом пакета (`query` + `args`) или построенным запросом (`metric`, `by`,
`filters` — R43). Ключи фактов — спека, раздел 3, «Стандартные тулы».
"""

_COMMON = {
    "query": {"type": "string", "description": "имя запроса из queries.sql"},
    "args": {"type": "object", "description": "параметры запроса"},
    "metric": {"type": "string", "description": "показатель из dataset.yaml (построенный запрос)"},
    "filters": {"type": "object", "description": "поле → значение (построенный запрос)"},
    "period_col": {"type": "string", "description": "столбец периода"},
    "value_col": {"type": "string", "description": "столбец значения (по умолчанию — имя показателя)"},
    "current": {"type": "string", "description": "текущий период"},
    "previous": {"type": "string", "description": "базовый период"},
}
_BY = {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
       "description": "столбец (поле) элемента"}


def _schema(extra: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": {**_COMMON, **extra}, "required": required, "additionalProperties": False}


SCHEMAS = {
    "compare": _schema({"by": _BY}, ["current", "previous"]),
    "decompose": _schema({"by": _BY, "method": {"enum": ["additive", "kitagawa", "lmdi"]},
                          "weight_col": {"type": "string"},
                          "factors": {"type": "array", "items": {"type": "string"}, "minItems": 2}},
                         ["current", "previous", "method", "by"]),
    "top_contributors": _schema({"by": _BY, "n": {"type": "integer", "minimum": 1}}, ["current", "previous", "by"]),
    "trend": _schema({"by": _BY}, []),
}

DESCRIPTIONS = {
    "compare": "Значение показателя в двух периодах, Δ и Δ%.",
    "decompose": "Вклад элементов в изменение показателя: additive, kitagawa (структура / ставка), lmdi (множители).",
    "top_contributors": "Топ-N вкладов в рост и падение с долей от Δ.",
    "trend": "Направление, наклон и ускорение ряда по периодам.",
}

NAMES = set(SCHEMAS)
