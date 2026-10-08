"""Синтетический пакет отчёта и данные теста — по контракту спеки `report-engine` 0.6 (раздел 3), без привязки к хосту.

Пакет — три обязательных файла: `report.yaml` (с разделами claims, layout, checks, cases), `dataset.yaml`,
`methodology.md`; плюс необязательные `queries.sql` и `tools.py`.

Части пакета в YAML пишутся JSON-текстом (JSON — подмножество YAML): так тесту не нужна библиотека YAML.
Варианты для отрицательных тестов — правка копии словаря `Package.files`.
"""

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path

# Данные: арендатор t1 — основной; t2 — чужая область (её числа не должны попасть в отчёт).
# t1: сегмент A 150 → 160 (+10), B 200 → 240 (+40); итог 350 → 400, Δ = 50; доли вклада A 0,2, B 0,8.
DATA_SQL = """
CREATE SCHEMA data;
CREATE TABLE data.sales (period text, tenant text, segment text, item text, amount numeric, qty numeric);
INSERT INTO data.sales VALUES
  ('2026-01','t1','A','a1',100,10), ('2026-01','t1','A','a2',50,5),
  ('2026-01','t1','B','b1',200,20),
  ('2026-02','t1','A','a1',105,10), ('2026-02','t1','A','a2',55,6),
  ('2026-02','t1','B','b1',230,21), ('2026-02','t1','B','b2',10,1),
  ('2026-01','t2','A','a1',9000,90), ('2026-02','t2','A','a1',7000,70);
CREATE TABLE data.meta (key text PRIMARY KEY, value text);
INSERT INTO data.meta VALUES ('version', 'v1');
"""

T1 = {"current": "2026-02", "previous": "2026-01"}
SCOPE_T1 = {"scope_tenant": "t1"}

QUERIES = """-- name: totals
SELECT period, sum(amount) AS amount FROM data.sales
WHERE tenant = :scope_tenant GROUP BY period ORDER BY period;

-- name: by_segment
SELECT period, segment, sum(amount) AS amount FROM data.sales
WHERE tenant = :scope_tenant GROUP BY period, segment ORDER BY period, segment;

-- name: by_item
SELECT period, item, sum(amount) AS amount, sum(qty) AS qty FROM data.sales
WHERE tenant = :scope_tenant AND segment = :segment GROUP BY period, item ORDER BY period, item;

-- name: version
SELECT value FROM data.meta WHERE key = 'version';
"""

TOOLS = '''from neral_reports import tool, Query, Facts


@tool
def segment_detail(q: Query, segment: str, current: str, previous: str) -> Facts:
    """Изменение суммы по позициям сегмента между двумя периодами.

    Args:
        segment: сегмент.
        current: текущий период.
        previous: базовый период.
    """
    rows = q("by_item", segment=segment)
    cur = {r["item"]: r["amount"] for r in rows if r["period"] == current}
    prev = {r["item"]: r["amount"] for r in rows if r["period"] == previous}
    f = Facts()
    for item in sorted(set(cur) | set(prev)):
        f.add("item_delta." + item, (cur.get(item) or 0) - (prev.get(item) or 0), unit="rub")
    return f.table(rows, key=["period", "item"])


@tool
def boom(q: Query, reason: str) -> Facts:
    """Всегда падает — для проверки ошибки тула.

    Args:
        reason: текст ошибки.
    """
    raise RuntimeError(reason)
'''

REPORT = {
    "format_version": "1.0",
    "id": "sales_change",
    "title": "Изменение продаж",
    "locale": "ru-RU",
    "source": {"adapter": "postgres", "consistency": "strict"},
    "params": {"type": "object", "additionalProperties": False, "required": ["current", "previous"],
               "properties": {"current": {"type": "string"}, "previous": {"type": "string"}}},
    "scope": {"type": "object", "additionalProperties": False, "required": ["scope_tenant"],
              "properties": {"scope_tenant": {"type": "string"}}},
    "model": {"id": "stub/model",
              "provider": {"order": ["stub"], "allow_fallbacks": False, "require_parameters": True,
                           "data_collection": "deny", "zdr": True},
              "temperature": 0, "seed": 7},
    "gateway_key": "e2e/sales_change",
    "tools": ["compare", "top_contributors", "segment_detail", "boom"],
    "prepare": [
        {"as": "total", "tool": "compare",
         "args": {"query": "totals", "args": {}, "period_col": "period", "value_col": "amount",
                  "current": "${params.current}", "previous": "${params.previous}"}},
        {"as": "by_segment", "tool": "decompose",
         "args": {"query": "by_segment", "args": {}, "method": "additive", "by": "segment", "period_col": "period",
                  "value_col": "amount", "current": "${params.current}", "previous": "${params.previous}"}},
    ],
    "steps": ["prepare", "agent", "write", "render", "check"],
}

DATASET = {
    "datasets": [{
        "name": "sales", "source": "data.sales", "primary_key": ["period", "tenant", "segment", "item"],
        "fields": [
            {"name": "period", "expression": "period", "dimension": {"is_time": True}, "datatype": "string",
             "label": "Период"},
            {"name": "segment", "expression": "segment", "datatype": "string", "label": "Сегмент"},
            {"name": "item", "expression": "item", "datatype": "string", "label": "Позиция"},
        ],
    }],
    "metrics": [{"name": "amount", "expression": "sum(amount)", "unit": "rub", "format": {"decimals": 0},
                 "additive": True}],
    "ai_context": "Синтетические продажи для приёмочного теста механизма."
}

CLAIMS = {
        "fields": {
            "metric": {"values": ["amount"]},
            "direction": {"values": ["up", "down", "flat"]},
            "share": {"buckets": {"<20%": [0, 0.2], "20-50%": [0.2, 0.5], ">=50%": [0.5, 1.01]}},
        },
        "kinds": {
            "change": {"causal": False, "predicates": [{"sign": {"fact": 0, "field": "direction"}}]},
            "driver": {"causal": True, "predicates": [{"sign": {"fact": 0, "field": "direction"}},
                                                      {"share_bucket": {"fact": 1, "field": "share"}}]},
        },
        "rules": {"keep_driver": {"predicates": [{"sign": {"fact": 0, "equals": "up"}}]},
                  "cut_driver": {"predicates": [{"sign": {"fact": 0, "equals": "down"}}]}},
        "causal_lexicon": ["из-за", "благодаря", "вызван"],
}

LAYOUT = {"sections": [
    {"slot": "summary", "title": "Итог", "required": True,
     "blocks": [{"type": "kpi", "ref": "total.current"}, {"type": "kpi", "ref": "total.delta"}, {"type": "text"}]},
    {"slot": "drivers", "title": "Факторы", "required": True,
     "blocks": [{"type": "table", "refs": ["by_segment.delta"]}, {"type": "text"}]},
]}

CHECKS = {"allow_numbers": [], "number_words": [], "identity_tolerance": 1e-9}
CASES = [{"name": "base", "params": T1, "scope": SCOPE_T1}]


@dataclass
class Package:
    files: dict[str, object] = field(default_factory=dict)

    def copy(self) -> "Package":
        return Package(copy.deepcopy(self.files))

    def write(self, root: Path) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        for name, body in self.files.items():
            text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, indent=2)
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
        return root


def sales_package() -> Package:
    rep = copy.deepcopy(REPORT)
    rep.update({"claims": copy.deepcopy(CLAIMS), "layout": copy.deepcopy(LAYOUT), "checks": copy.deepcopy(CHECKS),
                "cases": copy.deepcopy(CASES)})
    return Package({
        "report.yaml": rep,
        "dataset.yaml": copy.deepcopy(DATASET),
        "queries.sql": QUERIES,
        "methodology.md": ("# Синтетический пакет приёмочного теста\n\n"
                           "Объясни изменение суммы между периодами и вклад сегментов.\n"),
        "tools.py": TOOLS,
    })


# --- ответы «модели» ------------------------------------------------------------------------------------------

def by_ref(facts: list[dict], ref: str) -> dict:
    for f in facts:
        if f.get("ref") == ref:
            return f
    raise AssertionError(f"нет факта {ref} среди показанных модели: {[f.get('ref') or f.get('key') for f in facts]}")


def good_write(facts: list[dict]) -> dict:
    """Верный ответ шага write: рост итога и главный вклад сегмента B с рекомендацией по правилу пакета."""
    delta, cur = by_ref(facts, "total.delta"), by_ref(facts, "total.current")
    contrib_b, share_b = by_ref(facts, "by_segment.contrib.B"), by_ref(facts, "by_segment.share.B")
    return {
        "claims": [
            {"metric": "amount", "direction": "up", "share": None, "kind": "change", "fact_ids": [delta["id"]],
             "rule": None},
            {"metric": "amount", "direction": "up", "share": ">=50%", "kind": "driver",
             "fact_ids": [contrib_b["id"], share_b["id"]], "rule": "keep_driver"},
        ],
        "sections": [
            {"slot": "summary", "paragraphs": [
                {"text": f"Сумма выросла на {{{{{delta['id']}}}}} и составила {{{{{cur['id']}}}}}.", "claims": [0]}]},
            {"slot": "drivers", "paragraphs": [
                {"text": f"Рост получен благодаря сегменту B: {{{{{contrib_b['id']}}}}}.", "claims": [1]}]},
        ],
    }


# --- пакет стандартных тулов (A13) ------------------------------------------------------------------------------
# Данные по «арендаторам» — отдельные наборы для случаев: main (рост, падение, ноль), flat (Δ = 0),
# fromzero (база 0), neg (смена знака множителя), series (ряд для trend). amount = f1 · f2 у каждой строки.
TOOLS_DATA_SQL = """
CREATE SCHEMA data;
CREATE TABLE data.t (period text, tenant text, seg text, amount numeric, qty numeric, f1 numeric, f2 numeric);
INSERT INTO data.t VALUES
  ('2026-01','main','A',100,10,10,10), ('2026-02','main','A',132,11,11,12),
  ('2026-01','main','B',200,20,20,10), ('2026-02','main','B',160,20,20,8),
  ('2026-01','main','C', 50, 5, 5,10), ('2026-02','main','C',  0, 5, 5, 0),
  ('2026-01','flat','A',100,10,10,10), ('2026-02','flat','A',100,10,10,10),
  ('2026-01','flat','B', 50, 5, 5,10), ('2026-02','flat','B', 50, 5, 5,10),
  ('2026-01','fromzero','A',0,1,0,1), ('2026-02','fromzero','A',10,1,10,1),
  ('2026-01','neg','A', 50,5, 5,10), ('2026-02','neg','A',-50,5,-5,10),
  ('2026-01','comp','A',100,10,10,10), ('2026-02','comp','A',110,10,11,10),
  ('2026-01','comp','B', 50, 5, 5,10), ('2026-02','comp','B', 40, 5, 4,10),
  ('2026-01','zero2','A',50,5,5,10), ('2026-02','zero2','A',0,5,0,0),
  ('2026-01','series','A',10,1,10,1), ('2026-02','series','A',20,1,20,1),
  ('2026-03','series','A',40,1,40,1), ('2026-04','series','A',80,1,80,1);
CREATE TABLE data.meta (key text PRIMARY KEY, value text);
INSERT INTO data.meta VALUES ('version', 'v1');
"""

TOOLS_QUERIES = """-- name: rows
SELECT period, seg, amount, qty, f1, f2 FROM data.t WHERE tenant = :scope_tenant ORDER BY period, seg;

-- name: totals
SELECT period, sum(amount) AS amount FROM data.t WHERE tenant = :scope_tenant GROUP BY period ORDER BY period;

-- name: nothing
SELECT period, sum(amount) AS amount FROM data.t WHERE tenant = :scope_tenant AND false GROUP BY period;
"""

P = {"period_col": "period", "current": "2026-02", "previous": "2026-01"}


def step(alias: str, tool: str, query: str, **args) -> dict:
    a = {"query": query, "args": {}, "value_col": "amount", **P, **args}
    return {"as": alias, "tool": tool, "args": a}


def tools_package(extra_prepare: list[dict]) -> Package:
    rep = copy.deepcopy(REPORT)
    rep["id"] = "std_tools"
    rep["source"]["consistency"] = "none"
    rep["params"] = {"type": "object", "additionalProperties": False, "properties": {}}
    rep["tools"] = ["compare"]
    rep["prepare"] = [step("cmp", "compare", "totals")] + extra_prepare
    ds = copy.deepcopy(DATASET)
    ds["datasets"][0].update({"source": "data.t", "primary_key": ["period", "tenant", "seg"],
                              "fields": [{"name": "period", "expression": "period", "dimension": {"is_time": True},
                                          "datatype": "string"},
                                         {"name": "seg", "expression": "seg", "datatype": "string"}]})
    rep["claims"] = copy.deepcopy(CLAIMS)
    rep["claims"]["kinds"] = {"change": rep["claims"]["kinds"]["change"]}
    rep["layout"] = {"sections": [{"slot": "summary", "title": "Итог", "required": True,
                                   "blocks": [{"type": "kpi", "ref": "cmp.delta"}, {"type": "text"}]}]}
    rep["checks"] = copy.deepcopy(CHECKS)
    rep["cases"] = [{"name": "main", "params": {}, "scope": {"scope_tenant": "main"}}]
    return Package({
        "report.yaml": rep, "dataset.yaml": ds, "queries.sql": TOOLS_QUERIES,
        "methodology.md": "# Пакет проверки стандартных тулов\n\nПроверка стандартных тулов.\n",
    })


def tools_write(facts: list[dict]) -> dict:
    d = by_ref(facts, "cmp.delta")
    v = float(str(d["value"]))
    direction = "up" if v > 0 else "down" if v < 0 else "flat"
    return {"claims": [{"metric": "amount", "direction": direction, "share": None, "kind": "change",
                        "fact_ids": [d["id"]], "rule": None}],
            "sections": [{"slot": "summary", "paragraphs": [{"text": "Изменение суммы: {{%s}}." % d["id"],
                                                              "claims": [0]}]}]}


# --- универсальный пакет: три обязательных файла и построенные запросы (A31–A36) -------------------------------

MIN_DATASET = {
    "datasets": [{
        "name": "sales", "source": "data.sales", "primary_key": ["period", "tenant", "segment", "item"],
        "fields": [
            {"name": "period", "expression": "period", "dimension": {"is_time": True}, "datatype": "string"},
            {"name": "tenant", "expression": "tenant", "datatype": "string"},
            {"name": "segment", "expression": "segment", "datatype": "string"},
            {"name": "item", "expression": "item", "datatype": "string"},
        ],
    }],
    "metrics": [{"name": "amount", "expression": "sum(amount)", "unit": "rub", "format": {"decimals": 0},
                 "additive": True}],
    "period": "period",
    "scope": {"scope_tenant": "tenant"},
    "ai_context": "Синтетические продажи для приёмочного теста механизма.",
}


def min_package() -> Package:
    """Только report.yaml, dataset.yaml, methodology.md: запросы строит механизм, макет и проверки — умолчания."""
    rep = {k: copy.deepcopy(REPORT[k]) for k in
           ("format_version", "id", "title", "locale", "source", "params", "scope", "model", "gateway_key")}
    rep["id"] = "sales_min"
    rep["tools"] = ["compare", "decompose"]
    rep["prepare"] = [
        {"as": "total", "tool": "compare",
         "args": {"metric": "amount", "current": "${params.current}", "previous": "${params.previous}"}},
        {"as": "by_segment", "tool": "decompose",
         "args": {"metric": "amount", "by": ["segment"], "method": "additive",
                  "current": "${params.current}", "previous": "${params.previous}"}},
    ]
    rep["claims"] = {"kinds": {"change": {"$preset": "change"}, "driver": {"$preset": "driver"}},
                     "rules": {"keep_driver": {"predicates": [{"sign": {"fact": 0, "equals": "up"}}]}}}
    return Package({
        "report.yaml": rep,
        "dataset.yaml": copy.deepcopy(MIN_DATASET),
        "methodology.md": "# Изменение продаж\n\nОбъясни изменение суммы между периодами и вклад сегментов.\n",
    })


def standard_write(facts: list[dict], driver_direction: str = "up") -> dict:
    """Ответ write под макет модуля `standard` (разделы summary и details) и готовые типы change / driver."""
    delta, cur = by_ref(facts, "total.delta"), by_ref(facts, "total.current")
    contrib_b, share_b = by_ref(facts, "by_segment.contrib.B"), by_ref(facts, "by_segment.share.B")
    return {
        "claims": [
            {"direction": "up", "share": None, "kind": "change", "fact_ids": [delta["id"]], "rule": None},
            {"direction": driver_direction, "share": ">=50%", "kind": "driver",
             "fact_ids": [contrib_b["id"], share_b["id"]], "rule": "keep_driver"},
        ],
        "sections": [
            {"slot": "summary", "paragraphs": [
                {"text": "Сумма выросла на {{%s}} и составила {{%s}}." % (delta["id"], cur["id"]), "claims": [0]}]},
            {"slot": "details", "paragraphs": [
                {"text": "Рост получен благодаря сегменту B: {{%s}}." % contrib_b["id"], "claims": [1]}]},
        ],
    }
