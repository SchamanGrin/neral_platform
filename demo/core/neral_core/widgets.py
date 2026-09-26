"""Каталог виджетов платформы: какие интерфейсы данных нужны каждому и проверки контракта виджета.

Проверка контракта отвечает на вопрос «виджет сможет отрисоваться», а не «данные верны по смыслу». Запускается,
только если виджет есть на странице сценария. Виджеты сценария (type: <id>:<имя>) платформа не проверяет.
"""
from __future__ import annotations

import json
from pathlib import Path

from .checks import CheckResult, metric_values


def check_map(conn, mart: str, dash: dict, geo: Path, views: list[str]) -> list[CheckResult]:
    out = []
    with conn.cursor() as cur:
        for v in views:
            h = dash["views"][v]["hierarchy"]
            cur.execute(f"SELECT node_id, parent_id, level, is_leaf FROM {mart}.hierarchy WHERE view = %s", (h,))
            rows = cur.fetchall()
            ids = {r[0] for r in rows}
            level = {r[0]: r[2] for r in rows}
            parents = {r[1] for r in rows if r[1] is not None}
            orphans = [r[0] for r in rows if r[1] is not None and r[1] not in ids]
            bad_level = [r[0] for r in rows if r[1] in level and level[r[1]] != r[2] - 1]
            bad_leaf = [r[0] for r in rows if r[3] and r[0] in parents]
            no_kids = [r[0] for r in rows if not r[3] and r[0] not in parents]
            fails = {k: x[:5] for k, x in (("сироты", orphans), ("уровень", bad_level),
                                           ("лист с детьми", bad_leaf), ("не лист без детей", no_kids)) if x}
            out.append(CheckResult(f"W_map_tree_{v}", f"Карта {v}: дерево иерархии {h} без сирот и разрывов уровней",
                                   "widget", not fails and bool(rows), "дерево корректно", fails or f"{len(rows)} узлов"))
    nodes_file = geo / "nodes.geojson"
    feats = set()
    if nodes_file.exists():
        feats = {f["properties"]["node_id"] for f in json.loads(nodes_file.read_text())["features"]}
    with conn.cursor() as cur:
        hs = sorted({dash["views"][v]["hierarchy"] for v in views})
        cur.execute(f"SELECT node_id FROM {mart}.hierarchy WHERE view = ANY(%s) AND parent_id IS NOT NULL", (hs,))
        need = {r[0] for r in cur.fetchall()}
    missing = sorted(need - feats)
    out.append(CheckResult("W_map_geometry", "Карта: полигон у каждого узла иерархий, кроме корня", "widget",
                           not missing, len(need), {"с геометрией": len(need) - len(missing), "нет": missing[:10]}))
    return out


def check_kpi_cards(conn, mart: str, dash: dict, _geo: Path, views: list[str]) -> list[CheckResult]:
    out = []
    with conn.cursor() as cur:
        cur.execute(f"SELECT value->>'max_month' FROM {mart}.meta WHERE key = 'period'")
        row = cur.fetchone()
    month = row[0] if row else None
    for v in views:
        view = dash["views"][v]
        with conn.cursor() as cur:
            cur.execute(f"SELECT node_id FROM {mart}.hierarchy WHERE view = %s AND parent_id IS NULL", (view["hierarchy"],))
            root = cur.fetchone()
        got = metric_values(conn, mart, root[0], "self", "month", month).get(root[0], {}) if root and month else {}
        missing = [m for m in view["metrics"] if m not in got]
        empty = [m for m in view["metrics"] if m in got and got[m]["status"] == "no_data"]
        out.append(CheckResult(f"W_kpi_cards_{v}", f"KPI-карточки {v}: все метрики view есть на корне за последний месяц",
                               "widget", bool(got) and not missing and not empty, view["metrics"],
                               {"нет": missing, "no_data": empty}))
    return out


def _none(*_a) -> list[CheckResult]:
    return []


# Настройки виджетов (уровень 1 кастомизации) — JSON Schema свойств записи виджета в dashboard.yaml
FILTER_KEYS = {"type": "array", "items": {"type": "string"}}
SETTINGS = {
    "period": {},
    "filters": {},
    "kpi_cards": {},
    "map": {
        "tooltip_manager": {"type": "boolean", "description": "Ответственный узла в подсказке"},
        "tooltip_values": {"type": "boolean", "description": "Значения метрик в подсказке, не только YoY"},
        "filter_path": {**FILTER_KEYS, "description": "Фильтры, выбранные значения которых показываются над картой"},
        "filter_path_all": {"type": "string", "description": "Подпись, если ни один из filter_path не выбран"},
        "cluster_from": {"type": "integer", "description": "Кластеризовать точки, если их больше"},
        "cluster_values": {"type": "boolean",
                           "description": "Кластер точек — бублик метрик группы и её ответственный (интерфейс group_values)"},
    },
    "table": {
        "filter_path": FILTER_KEYS,
        "filter_path_all": {"type": "string"},
    },
}

# type → (интерфейсы данных, проверка контракта)
CATALOG = {
    "period": (["meta"], _none),
    "filters": (["filter_options"], _none),
    "kpi_cards": (["meta", "metric_values", "hierarchy"], check_kpi_cards),
    "map": (["metric_values", "hierarchy", "geometry"], check_map),
    "table": (["metric_values", "hierarchy"], _none),
}


# Интерфейсы, которые нужны виджету только при включённой настройке: type → {настройка: интерфейс}
OPTIONAL = {"map": {"cluster_values": "group_values"}}


def interfaces(dash: dict) -> list[str]:
    """Интерфейсы данных, нужные виджетам платформы на страницах сценария (с учётом их настроек)."""
    need = set()
    for view in dash["views"].values():
        for w in view["widgets"]:
            t = w["type"]
            if ":" in t or t not in CATALOG:
                continue
            need.update(CATALOG[t][0])
            need.update(i for k, i in OPTIONAL.get(t, {}).items() if w.get(k))
    return sorted(need)


def settings_schema(widget_type: str) -> dict:
    """JSON Schema записи виджета: type, id и его настройки; лишнее поле — ошибка."""
    return {"type": "object", "additionalProperties": False,
            "properties": {"type": {"type": "string"}, "id": {"type": "string"}, **SETTINGS.get(widget_type, {})}}


def used(dash: dict) -> dict[str, list[str]]:
    """Виджеты платформы на страницах сценария: type → views."""
    out: dict[str, list[str]] = {}
    for v, view in dash["views"].items():
        for w in view["widgets"]:
            if ":" not in w["type"]:
                out.setdefault(w["type"], [])
                if v not in out[w["type"]]:
                    out[w["type"]].append(v)
    return out
