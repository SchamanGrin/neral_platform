"""Каталог интерфейсов данных витрины <id>_mart и проверка их реализации сценарием.

Виджеты читают данные сценария только через эти интерфейсы (docs/platform-design.md, раздел 4). Проверяется форма:
объекты есть, сигнатура и колонки те, что ждёт платформа. Смысл значений — дело проверок сценария.
"""
from __future__ import annotations

import json
from pathlib import Path

from .checks import CheckResult

METRIC_VALUES_ARGS = ["text", "text", "text", "date", "jsonb"]
METRIC_VALUES_COLS = {"node_id", "node_name", "node_type", "level", "level_name", "metric", "value", "yoy",
                      "short_term", "trend_value", "status", "trend"}
GROUP_VALUES_ARGS = ["text", "text", "date", "jsonb", "jsonb"]
GROUP_VALUES_COLS = {"node_id", "manager_name", "manager_position", "metric", "value", "yoy", "short_term",
                     "trend_value", "status", "trend"}
HIERARCHY_COLS = {"node_id", "parent_id", "view", "level", "level_name", "node_name", "is_leaf"}
GEOMETRY_FILES = ["nodes.geojson", "background.geojson"]


def _columns(cur, schema: str, rel: str) -> set[str]:
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s",
                (schema, rel))
    return {r[0] for r in cur.fetchall()}


def check_meta(conn, mart: str, _dash: dict, _geo: Path) -> CheckResult:
    with conn.cursor() as cur:
        cols = _columns(cur, mart, "meta")
        keys = set()
        if {"key", "value"} <= cols:
            cur.execute(f"SELECT key FROM {mart}.meta")
            keys = {r[0] for r in cur.fetchall()}
    need = {"period"}
    return CheckResult("IF_meta", "Интерфейс meta: таблица meta(key, value) с периодом данных", "platform",
                       {"key", "value"} <= cols and need <= keys, sorted(need), sorted(keys))


def _function(conn, mart: str, name: str, want_args: list[str], want_cols: set[str], title: str) -> CheckResult:
    code = f"IF_{name}"
    with conn.cursor() as cur:
        cur.execute("SELECT p.proargtypes::regtype[]::text[], p.proallargtypes IS NOT NULL, "
                    "array(SELECT unnest(p.proargnames[pronargs + 1:])) "
                    "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = %s AND p.proname = %s", (mart, name))
        rows = cur.fetchall()
    if not rows:
        return CheckResult(code, f"Интерфейс {name}: функция есть", "platform", False, want_args, "нет функции")
    args, _, outs = rows[0]
    args = [a.replace("character varying", "text") for a in args]
    missing = sorted(want_cols - set(outs or []))
    ok = args == want_args and not missing and len(rows) == 1
    return CheckResult(code, title, "platform", ok, {"args": want_args, "columns": sorted(want_cols)},
                       {"args": args, "missing_columns": missing, "overloads": len(rows)})


def check_metric_values(conn, mart: str, _dash: dict, _geo: Path) -> CheckResult:
    return _function(conn, mart, "metric_values", METRIC_VALUES_ARGS, METRIC_VALUES_COLS,
                     "Интерфейс metric_values(node, scope, period, month, filters jsonb)")


def check_group_values(conn, mart: str, _dash: dict, _geo: Path) -> CheckResult:
    return _function(conn, mart, "group_values", GROUP_VALUES_ARGS, GROUP_VALUES_COLS,
                     "Интерфейс group_values(node, period, month, filters jsonb, groups jsonb)")


def check_hierarchy(conn, mart: str, dash: dict, _geo: Path) -> CheckResult:
    with conn.cursor() as cur:
        cols = _columns(cur, mart, "hierarchy")
        roots = {}
        if HIERARCHY_COLS <= cols:
            cur.execute(f"SELECT view, array_agg(node_id) FROM {mart}.hierarchy WHERE parent_id IS NULL GROUP BY view")
            roots = dict(cur.fetchall())
    missing = sorted(HIERARCHY_COLS - cols)
    need = sorted({v["hierarchy"] for v in dash["views"].values()})
    bad = [h for h in need if len(roots.get(h, [])) != 1]
    return CheckResult("IF_hierarchy", "Интерфейс hierarchy: колонки и один корень у каждой иерархии views",
                       "platform", not missing and not bad, {"columns": sorted(HIERARCHY_COLS), "hierarchies": need},
                       {"missing_columns": missing, "roots": {h: roots.get(h) for h in need}})


def check_geometry(_conn, _mart: str, _dash: dict, geo: Path) -> CheckResult:
    missing = [f for f in GEOMETRY_FILES if not (geo / f).exists()]
    bad = []
    for f in GEOMETRY_FILES:
        if f not in missing:
            try:
                fc = json.loads((geo / f).read_text())
                if fc.get("type") != "FeatureCollection":
                    bad.append(f)
            except ValueError:
                bad.append(f)
    return CheckResult("IF_geometry", "Интерфейс geometry: GeoJSON FeatureCollection узлов и подложки", "platform",
                       not missing and not bad, GEOMETRY_FILES, {"dir": str(geo), "missing": missing, "invalid": bad})


def check_filter_options(conn, mart: str, dash: dict, _geo: Path) -> CheckResult:
    problems = []
    with conn.cursor() as cur:
        filters = dash.get("filters") or {}
        for key, f in filters.items():
            cols = _columns(cur, mart, f["source"])
            # колонки значения, подписи, уточнения, сортировки и родителей (значение родителя — в той же таблице)
            need = {f["value"], f.get("text", f["value"]), *f.get("order", []),
                    *([f["context"]] if f.get("context") else []),
                    *(filters[d]["value"] for d in f.get("depends_on", []) if d in filters)}
            if not cols:
                problems.append(f"{key}: нет таблицы {f['source']}")
            elif not need <= cols:
                problems.append(f"{key}: в {f['source']} нет {sorted(need - cols)}")
    return CheckResult("IF_filter_options", "Интерфейс filter_options: таблицы и колонки фильтров из dashboard.yaml",
                       "platform", not problems, "все источники фильтров есть", problems or "ок")


CATALOG = {
    "meta": check_meta,
    "metric_values": check_metric_values,
    "group_values": check_group_values,
    "hierarchy": check_hierarchy,
    "geometry": check_geometry,
    "filter_options": check_filter_options,
}
