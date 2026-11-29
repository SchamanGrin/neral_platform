"""dashboard.yaml сценария — конфиг его страницы: загрузка, проверка, запись в <id>_mart.cfg_dashboard.

Платформе нужны только название и дисклеймер (schema/dashboard.schema.json); остальное — дело сценария: своя схема
scenarios/<id>/dashboard.schema.json (если есть) и своя проверка ссылок hooks.validate_config(dash) → [ошибки].

Валидатор — встроенное подмножество JSON Schema (type, required, properties, additionalProperties, enum, pattern,
items, minItems, minProperties, $ref на $defs): на сервере нет надёжной сети к PyPI для пакета jsonschema.
Сама схема — стандартный файл, редакторы берут из него автодополнение.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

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


def load(scenario_dir: Path, check=None) -> tuple[dict | None, CheckResult]:
    """Чтение и полная проверка; при ошибке — (None, провал проверки). check — проверка сценария (validate_config)."""
    path = scenario_dir / "dashboard.yaml"
    name = "dashboard.yaml: название и дисклеймер, схема и ссылки сценария"
    if not path.exists():
        return None, CheckResult("P_dashboard", name, "platform", False, str(path), "нет файла")
    try:
        dash = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        return None, CheckResult("P_dashboard", name, "platform", False, "YAML", "", str(e))
    errs = validate(dash, json.loads(SCHEMA.read_text()))
    own = scenario_dir / "dashboard.schema.json"
    if not errs and own.exists():
        errs = validate(dash, json.loads(own.read_text()))
    if not errs and check:
        errs = check(dash)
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
