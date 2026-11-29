"""Проверки: результат, типовые проверки из scenario.yaml → checks (как generic tests в dbt).

Платформа даёт типы, сценарий решает, где их применять. Уровень проверки (level) — кто за неё отвечает:
platform — сборка и подключение; scenario — данные и смысл.

Контракт типов expect_kpi и rollup: сценарий, который их использует, реализует в витрине функцию
metric_values(node text, scope text, period text, month date, filters jsonb) → строки node_id, metric, value, yoy,
short_term, trend_value, status, trend (scope: self | children). Остальным типам функция не нужна.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass


@dataclass
class CheckResult:
    check_id: str
    check_name: str
    level: str                      # platform | widget | scenario
    passed: bool
    expected: object = ""
    actual: object = ""
    details: str | None = None

    def row(self) -> dict:
        d = asdict(self)
        d["expected"] = _s(d["expected"])
        d["actual"] = _s(d["actual"])
        return d


def _s(v) -> str:
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)


def from_legacy(rows: list[dict], level: str = "scenario") -> list[CheckResult]:
    """Проверки генератора в формате {check_id, check_name, expected, actual, passed, details?}."""
    return [CheckResult(r["check_id"], r["check_name"], level, bool(r["passed"]), r.get("expected", ""),
                        r.get("actual", ""), r.get("details")) for r in rows]


# ---------------------------------------------------------------- metric_values

def metric_values(conn, mart: str, node: str, scope: str, period: str, month, filters: dict | None = None) -> dict:
    """{node_id: {metric: {value, yoy, short_term, trend_value, status, trend}}} из функции сценария metric_values."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT node_id, metric, value, yoy, short_term, trend_value, status, trend "
                    f"FROM {mart}.metric_values(%s, %s, %s, %s::date, %s::jsonb)",
                    (node, scope, period, str(month), json.dumps(filters or {}, ensure_ascii=False)))
        out: dict = {}
        for n, m, v, y, st, t, status, trend in cur.fetchall():
            out.setdefault(n, {})[m] = {"value": _f(v), "yoy": _f(y), "short_term": _f(st), "trend_value": _f(t),
                                        "status": status, "trend": trend}
    return out


def _f(x):
    return None if x is None else float(x)


def _in(v, rng) -> bool:
    lo, hi = rng
    return v is not None and (lo is None or v >= lo) and (hi is None or v <= hi)


# ---------------------------------------------------------------- типовые проверки

def expect_kpi(conn, mart: str, spec: dict) -> CheckResult:
    """Значение, которое видит зритель, в коридоре: expect: {metric: {value|yoy: [min, max], status, trend}}.
    null в коридоре — открытая граница. Единицы — как у metric_values (YoY в %, Δ в п.п.)."""
    got = metric_values(conn, mart, spec["node"], spec.get("scope", "self"), spec["period"], spec["month"],
                        spec.get("filters")).get(spec["node"], {})
    fails, actual = [], {}
    for metric, exp in spec["expect"].items():
        m = got.get(metric)
        actual[metric] = {k: (round(m[k], 4) if isinstance(m[k], float) else m[k]) for k in exp} if m else None
        if m is None:
            fails.append(f"{metric}: нет значения")
            continue
        for k, want in exp.items():
            ok = _in(m[k], want) if k in ("value", "yoy", "short_term", "trend_value") else m[k] == want
            if not ok:
                fails.append(f"{metric}.{k} = {m[k]}, ожидалось {want}")
    return CheckResult(f"KPI_{spec['id']}", spec.get("name", spec["id"]), "scenario", not fails,
                       spec["expect"], actual, "; ".join(fails) or None)


def rollup(conn, mart: str, spec: dict) -> CheckResult:
    """Аддитивная метрика: сумма value дочерних узлов = value узла (для узлов spec.nodes или корня view)."""
    tol = spec.get("tolerance", 1e-6)
    fails, n_checked = [], 0
    for node in spec["nodes"]:
        me = metric_values(conn, mart, node, "self", spec["period"], spec["month"], spec.get("filters"))
        kids = metric_values(conn, mart, node, "children", spec["period"], spec["month"], spec.get("filters"))
        for metric in spec["metrics"]:
            total = me.get(node, {}).get(metric, {}).get("value")
            s = sum((k.get(metric, {}).get("value") or 0.0) for k in kids.values())
            n_checked += 1
            if total is None or abs(s - total) > tol * max(1.0, abs(total)):
                fails.append(f"{node} {metric}: узел {total}, сумма детей {s}")
    return CheckResult(f"ROLLUP_{spec['id']}", spec.get("name", f"Сумма дочерних узлов = узлу: {spec['id']}"),
                       "scenario", not fails, "сумма детей = узел", f"{n_checked - len(fails)}/{n_checked}",
                       "; ".join(fails) or None)


def row_count(conn, schema: str, spec: dict) -> CheckResult:
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {schema}.{spec['table']}")
        n = cur.fetchone()[0]
    return CheckResult(f"ROWS_{spec['table']}", f"Строк в {spec['table']}", "scenario", _in(n, spec["range"]),
                       spec["range"], n)


def range_(conn, schema: str, spec: dict) -> CheckResult:
    """Значения колонки в коридоре: spec {table, column, range: [min, max]} (null — открытая граница)."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT min({spec['column']})::float, max({spec['column']})::float FROM {schema}.{spec['table']}")
        lo, hi = cur.fetchone()
    ok = lo is not None and _in(lo, spec["range"]) and _in(hi, spec["range"])
    return CheckResult(f"RANGE_{spec['table']}_{spec['column']}", f"{spec['table']}.{spec['column']} в коридоре",
                       "scenario", ok, spec["range"], [lo, hi])


def unique(conn, schema: str, spec: dict) -> CheckResult:
    cols = ", ".join(spec["columns"])
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM (SELECT {cols} FROM {schema}.{spec['table']} GROUP BY {cols} "
                    f"HAVING count(*) > 1) d")
        n = cur.fetchone()[0]
    return CheckResult(f"UNIQUE_{spec['table']}", f"Уникальность ({cols}) в {spec['table']}", "scenario",
                       n == 0, 0, n)


def not_null(conn, schema: str, spec: dict) -> CheckResult:
    cond = " OR ".join(f"{c} IS NULL" for c in spec["columns"])
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {schema}.{spec['table']} WHERE {cond}")
        n = cur.fetchone()[0]
    return CheckResult(f"NOTNULL_{spec['table']}", f"Нет NULL в {', '.join(spec['columns'])} ({spec['table']})",
                       "scenario", n == 0, 0, n)


def relationships(conn, schema: str, spec: dict) -> CheckResult:
    """spec: {table, column, to: 'table.column'} — каждое значение column есть в to."""
    to_t, to_c = spec["to"].split(".")
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {schema}.{spec['table']} a WHERE a.{spec['column']} IS NOT NULL AND NOT EXISTS "
                    f"(SELECT 1 FROM {schema}.{to_t} b WHERE b.{to_c} = a.{spec['column']})")
        n = cur.fetchone()[0]
    return CheckResult(f"REL_{spec['table']}_{spec['column']}", f"{spec['table']}.{spec['column']} → {spec['to']}",
                       "scenario", n == 0, 0, n)


TYPES = {"expect_kpi": expect_kpi, "rollup": rollup, "row_count": row_count, "range": range_, "unique": unique,
         "not_null": not_null, "relationships": relationships}


def run_declared(conn, schemas: dict[str, str], specs: list[dict], log=print) -> list[CheckResult]:
    """Проверки из scenario.yaml → checks. Слой данных: layer: mart (по умолчанию) или raw."""
    out = []
    for spec in specs:
        fn = TYPES.get(spec.get("type"))
        if fn is None:
            out.append(CheckResult(f"CHECK_{spec.get('id', '?')}", f"Неизвестный тип проверки {spec.get('type')!r}",
                                   "platform", False, sorted(TYPES), spec.get("type")))
            continue
        schema = schemas["raw"] if spec.get("layer") == "raw" else schemas["mart"]
        try:
            r = fn(conn, schema, spec)
        except Exception as e:  # noqa: BLE001 — проверка не должна ронять прогон, ошибка — её результат
            r = CheckResult(f"CHECK_{spec.get('id', spec['type'])}", spec.get("name", spec["type"]), "scenario",
                            False, "", "", f"ошибка: {e}")
        out.append(r)
    return out


def summary(results: list[CheckResult]) -> tuple[int, list[CheckResult]]:
    failed = [r for r in results if not r.passed]
    return len(results), failed
