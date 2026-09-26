"""dashboard.yaml сценария: загрузка, проверка по JSON Schema и по смыслу ссылок, запись в <id>_mart.cfg_dashboard.

Валидатор — встроенное подмножество JSON Schema (type, required, properties, additionalProperties, enum, pattern,
items, minItems, minProperties, $ref на $defs): на сервере нет надёжной сети к PyPI для пакета jsonschema.
Сама схема — стандартный файл, редакторы берут из него автодополнение.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from . import widgets
from .checks import CheckResult

SCHEMA = Path(__file__).resolve().parent / "schema" / "dashboard.schema.json"
TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}


def validate(doc, schema: dict, root: dict | None = None, path: str = "$") -> list[str]:
    root = root or schema
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].split("/")[-1]]
    errs = []
    t = schema.get("type")
    if t and not isinstance(doc, TYPES[t]) or (t in ("integer", "number") and isinstance(doc, bool)):
        return [f"{path}: ожидается {t}, получено {type(doc).__name__}"]
    if "enum" in schema and doc not in schema["enum"]:
        errs.append(f"{path}: {doc!r} не из {schema['enum']}")
    if "pattern" in schema and isinstance(doc, str) and not re.search(schema["pattern"], doc):
        errs.append(f"{path}: {doc!r} не соответствует {schema['pattern']}")
    if isinstance(doc, dict):
        for k in schema.get("required", []):
            if k not in doc:
                errs.append(f"{path}: нет обязательного поля {k!r}")
        if len(doc) < schema.get("minProperties", 0):
            errs.append(f"{path}: меньше {schema['minProperties']} элементов")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for k, v in doc.items():
            if k in props:
                errs += validate(v, props[k], root, f"{path}.{k}")
            elif extra is False:
                errs.append(f"{path}: лишнее поле {k!r}")
            elif isinstance(extra, dict):
                errs += validate(v, extra, root, f"{path}.{k}")
    if isinstance(doc, list):
        if len(doc) < schema.get("minItems", 0):
            errs.append(f"{path}: меньше {schema['minItems']} элементов")
        if "items" in schema:
            for i, v in enumerate(doc):
                errs += validate(v, schema["items"], root, f"{path}[{i}]")
    return errs


def references(dash: dict, scenario_id: str) -> list[str]:
    """Ссылки внутри dashboard.yaml: метрики и фильтры views объявлены, виджеты есть в каталоге."""
    errs = []
    metrics, filters = set(dash["metrics"]), set(dash.get("filters") or {})
    for key, f in (dash.get("filters") or {}).items():
        errs += [f"filters.{key}.depends_on: нет фильтра {d!r}" for d in f.get("depends_on", []) if d not in filters]
    for v, view in dash["views"].items():
        errs += [f"views.{v}.metrics: нет метрики {m!r}" for m in view["metrics"] if m not in metrics]
        errs += [f"views.{v}.filters: нет фильтра {k!r}" for k in view.get("filters", []) if k not in filters]
        for w in view["widgets"]:
            t = w["type"]
            if ":" in t:
                if t.split(":")[0] != scenario_id:
                    errs.append(f"views.{v}.widgets: {t!r} — виджет чужого сценария")
            elif t not in widgets.CATALOG:
                errs.append(f"views.{v}.widgets: нет виджета {t!r} в каталоге платформы ({sorted(widgets.CATALOG)})")
            else:
                errs += validate(w, widgets.settings_schema(t), path=f"views.{v}.widgets[{t}]")
                errs += [f"views.{v}.widgets[{t}].filter_path: нет фильтра {k!r}"
                         for k in w.get("filter_path", []) if k not in filters]
    return errs


def load(scenario_dir: Path, scenario_id: str) -> tuple[dict | None, CheckResult]:
    """Чтение и полная проверка; при ошибке — (None, провал проверки)."""
    path = scenario_dir / "dashboard.yaml"
    name = "dashboard.yaml: схема и ссылки на метрики, фильтры, виджеты"
    if not path.exists():
        return None, CheckResult("P_dashboard", name, "platform", False, str(path), "нет файла")
    try:
        dash = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        return None, CheckResult("P_dashboard", name, "platform", False, "YAML", "", str(e))
    errs = validate(dash, json.loads(SCHEMA.read_text()))
    if not errs:
        errs = references(dash, scenario_id)
    if errs:
        return None, CheckResult("P_dashboard", name, "platform", False, "без ошибок", f"{len(errs)} ошибок",
                                 "; ".join(errs))
    return dash, CheckResult("P_dashboard", name, "platform", True, "без ошибок", "ок")


def write(conn, mart: str, dash: dict):
    with conn.cursor() as cur:
        cur.execute(f"CREATE TABLE IF NOT EXISTS {mart}.cfg_dashboard (key text PRIMARY KEY, value json NOT NULL)")  # json: порядок ключей = порядок карточек
        cur.execute(f"TRUNCATE {mart}.cfg_dashboard")
        cur.execute(f"INSERT INTO {mart}.cfg_dashboard VALUES ('dashboard', %s::json)",
                    (json.dumps(dash, ensure_ascii=False),))
