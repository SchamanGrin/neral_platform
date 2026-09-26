"""Проверки страницы Ауревии: конфиг (dashboard.yaml — ссылки и настройки виджетов) до генерации и данные для
отрисовки (дерево иерархий, геометрия, KPI корня) на staging до подмены.

Отвечают на вопрос «страница сможет отрисоваться», а не «данные верны по смыслу» — смысл проверяют сюжеты
(scenario.yaml → checks) и независимый пересчёт (hooks.checks).
"""
from __future__ import annotations

import json
from pathlib import Path

from neral_core.checks import CheckResult, metric_values
from neral_core.dashboard import validate

# Настройки виджетов страницы — JSON Schema свойств записи виджета в dashboard.yaml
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
                           "description": "Кластер точек — бублик метрик группы и её ответственный (функция groups)"},
    },
    "table": {
        "filter_path": FILTER_KEYS,
        "filter_path_all": {"type": "string"},
    },
}
GEOMETRY_FILES = ["nodes.geojson", "background.geojson"]


def settings_schema(widget_type: str) -> dict:
    """JSON Schema записи виджета: type, id и его настройки; лишнее поле — ошибка."""
    return {"type": "object", "additionalProperties": False,
            "properties": {"type": {"type": "string"}, "id": {"type": "string"}, **SETTINGS[widget_type]}}


def validate_config(dash: dict) -> list[str]:
    """Ссылки внутри dashboard.yaml: метрики и фильтры views объявлены, виджеты есть на странице, их настройки
    верны. Схема полей — dashboard.schema.json (проверяет платформа)."""
    errs = []
    metrics, filters = set(dash["metrics"]), set(dash.get("filters") or {})
    for key, f in (dash.get("filters") or {}).items():
        errs += [f"filters.{key}.depends_on: нет фильтра {d!r}" for d in f.get("depends_on", []) if d not in filters]
    for v, view in dash["views"].items():
        errs += [f"views.{v}.metrics: нет метрики {m!r}" for m in view["metrics"] if m not in metrics]
        errs += [f"views.{v}.filters: нет фильтра {k!r}" for k in view.get("filters", []) if k not in filters]
        for w in view["widgets"]:
            t = w["type"]
            if t not in SETTINGS:
                errs.append(f"views.{v}.widgets: нет виджета {t!r} на странице ({sorted(SETTINGS)})")
                continue
            errs += validate(w, settings_schema(t), path=f"views.{v}.widgets[{t}]")
            errs += [f"views.{v}.widgets[{t}].filter_path: нет фильтра {k!r}"
                     for k in w.get("filter_path", []) if k not in filters]
    return errs


def _views_with(dash: dict, widget: str) -> list[str]:
    return [v for v, view in dash["views"].items() if any(w["type"] == widget for w in view["widgets"])]


def check_map(conn, mart: str, dash: dict, geo: Path) -> list[CheckResult]:
    views = _views_with(dash, "map")
    out = []
    with conn.cursor() as cur:
        for v in views:
            h = dash["views"][v]["hierarchy"]
            cur.execute(f"SELECT node_id, parent_id, level, is_leaf FROM {mart}.hierarchy WHERE view = %s", (h,))
            rows = cur.fetchall()
            ids = {r[0] for r in rows}
            level = {r[0]: r[2] for r in rows}
            parents = {r[1] for r in rows if r[1] is not None}
            roots = [r[0] for r in rows if r[1] is None]
            orphans = [r[0] for r in rows if r[1] is not None and r[1] not in ids]
            bad_level = [r[0] for r in rows if r[1] in level and level[r[1]] != r[2] - 1]
            bad_leaf = [r[0] for r in rows if r[3] and r[0] in parents]
            no_kids = [r[0] for r in rows if not r[3] and r[0] not in parents]
            fails = {k: x[:5] for k, x in (("сироты", orphans), ("уровень", bad_level), ("лист с детьми", bad_leaf),
                                           ("не лист без детей", no_kids)) if x}
            if len(roots) != 1:
                fails["корней"] = roots[:5]
            out.append(CheckResult(f"PAGE_map_tree_{v}", f"Карта {v}: дерево {h} — один корень, без сирот и разрывов уровней",
                                   "scenario", not fails and bool(rows), "дерево корректно", fails or f"{len(rows)} узлов"))
    bad_files = []
    for f in GEOMETRY_FILES:
        try:
            if json.loads((geo / f).read_text()).get("type") != "FeatureCollection":
                bad_files.append(f)
        except (OSError, ValueError):
            bad_files.append(f)
    feats = set()
    if "nodes.geojson" not in bad_files:
        feats = {f["properties"]["node_id"] for f in json.loads((geo / "nodes.geojson").read_text())["features"]}
    with conn.cursor() as cur:
        hs = sorted({dash["views"][v]["hierarchy"] for v in views})
        cur.execute(f"SELECT node_id FROM {mart}.hierarchy WHERE view = ANY(%s) AND parent_id IS NOT NULL", (hs,))
        need = {r[0] for r in cur.fetchall()}
    missing = sorted(need - feats)
    out.append(CheckResult("PAGE_map_geometry", "Карта: GeoJSON узлов и подложки, полигон у каждого узла кроме корня",
                           "scenario", not missing and not bad_files, len(need),
                           {"с геометрией": len(need) - len(missing), "нет": missing[:10], "файлы с ошибкой": bad_files}))
    return out


def check_kpi_cards(conn, mart: str, dash: dict) -> list[CheckResult]:
    out = []
    with conn.cursor() as cur:
        cur.execute(f"SELECT value->>'max_month' FROM {mart}.meta WHERE key = 'period'")
        row = cur.fetchone()
    month = row[0] if row else None
    for v in _views_with(dash, "kpi_cards"):
        view = dash["views"][v]
        with conn.cursor() as cur:
            cur.execute(f"SELECT node_id FROM {mart}.hierarchy WHERE view = %s AND parent_id IS NULL", (view["hierarchy"],))
            root = cur.fetchone()
        got = metric_values(conn, mart, root[0], "self", "month", month).get(root[0], {}) if root and month else {}
        missing = [m for m in view["metrics"] if m not in got]
        empty = [m for m in view["metrics"] if m in got and got[m]["status"] == "no_data"]
        out.append(CheckResult(f"PAGE_kpi_cards_{v}", f"KPI-карточки {v}: все метрики view есть на корне за последний месяц",
                               "scenario", bool(got) and not missing and not empty, view["metrics"],
                               {"нет": missing, "no_data": empty}))
    return out


def check_filters(conn, mart: str, dash: dict) -> CheckResult:
    """Функция page отдаёт варианты каждого фильтра из dashboard.yaml."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT {mart}.page('{{}}')")
        opts = cur.fetchone()[0]["filters"]
    empty = [k for k in dash.get("filters") or {} if not opts.get(k)]
    return CheckResult("PAGE_filters", "Фильтры: у каждого есть варианты (функция page)", "scenario", not empty,
                       sorted(dash.get("filters") or {}), {"без вариантов": empty})


def run(conn, mart: str, dash: dict, geo: Path) -> list[CheckResult]:
    return check_map(conn, mart, dash, geo) + check_kpi_cards(conn, mart, dash) + [check_filters(conn, mart, dash)]
