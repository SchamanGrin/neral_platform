"""Универсальный пакет: три обязательных файла, умолчания модуля, наследование, построенные запросы, черновик
описания данных по схеме базы (A31–A36)."""

import json

import pytest

from lib import llm_stub as ls
from report_engine_kit import load
from report_engine_pkgs import T1, Package, min_package, sales_package, standard_write

pytestmark = pytest.mark.local


def std_scenario(direction="up"):
    def scenario(req):
        if req.step == "write":
            return ls.answer(standard_write(req.facts(), direction))
        return ls.text("Дополнительных срезов не нужно.")
    return scenario


def refs(path):
    return {f["ref"]: float(str(f["value"])) for f in load(path) if f.get("ref") and f["value"] is not None}


def test_T31_three_files_package(runner, llm):
    """A31: пакет из трёх файлов → validate ok; run по макету standard; факты равны посчитанным по данным."""
    pkg = runner.package(min_package())
    assert sorted(p.name for p in pkg.iterdir()) == ["dataset.yaml", "methodology.md", "report.yaml"]
    v = runner.cli("validate", str(pkg), "--json")
    assert v.code == 0 and v.json["ok"] is True, v.describe()
    runner.stub = llm(std_scenario())
    r = runner.run(pkg)
    assert r.code == 0, r.describe()
    f = refs(r.outdir / "facts.json")
    assert f["total.current"] == 400 and f["total.previous"] == 350 and f["total.delta"] == 50, f
    assert f["by_segment.contrib.A"] == 10 and f["by_segment.contrib.B"] == 40, f
    blocks = load(r.outdir / "document.json")["blocks"]
    assert any(b["type"] == "table" for b in blocks), "в макете standard нет таблицы «Расчёты»"


def test_T32_show_sql_and_safety(runner, llm, db):
    """A32: построенный запрос виден; поле не из описания — ошибка; значение фильтра уходит параметром."""
    pkg = runner.package(min_package())
    v = runner.cli("validate", str(pkg), "--show-sql", "--json")
    assert v.code == 0, v.describe()
    sql = v.json.get("sql") or []
    assert sql and all(q["name"].startswith("auto:") for q in sql), v.json
    assert any("data.sales" in q["text"] and "GROUP BY" in q["text"].upper() for q in sql), sql

    bad = min_package().copy()
    bad.files["report.yaml"]["prepare"][1]["args"]["by"] = ["no_such_field"]
    v = runner.cli("validate", str(runner.package(bad, "bad")), "--json")
    assert v.code == 1 and any("no_such_field" in f"{e['path']} {e['message']}" for e in v.json["errors"]), v.describe()

    def filtered(value):
        p = min_package().copy()
        rep = p.files["report.yaml"]
        rep["params"]["properties"]["segment"] = {"type": "string"}
        rep["prepare"].append({"as": "filtered", "tool": "compare",
                               "args": {"metric": "amount", "filters": {"segment": "${params.segment}"},
                                        "current": "${params.current}", "previous": "${params.previous}"}})
        return p

    runner.stub = llm(std_scenario())
    ok = runner.run(runner.package(filtered("A"), "flt_a"), params={**T1, "segment": "A"})
    assert ok.code == 0, ok.describe()
    assert refs(ok.outdir / "facts.json")["filtered.current"] == 160, "фильтр по разрезу не применён"
    before = db.sql("SELECT count(*) FROM data.sales")
    runner.stub = llm(std_scenario())
    evil = "A'); DELETE FROM data.sales; --"
    r = runner.run(runner.package(filtered(evil), "evil"), params={**T1, "segment": evil})
    assert r.code == 0, f"значение фильтра должно уйти параметром и дать пустую выборку:\n{r.describe()}"
    assert db.sql("SELECT count(*) FROM data.sales") == before, "значение фильтра исполнилось как SQL"
    cur = [f for f in load(r.outdir / "facts.json") if f.get("ref") == "filtered.current"]
    assert cur and cur[0]["value"] is None, f"фильтр со странным значением дал данные: {cur}"

def _extends_pair(runner):
    a = runner.package(min_package(), "pkg_a")
    b = Package({
        "report.yaml": {"extends": "../pkg_a/report.yaml", "title": "Отчёт Б"},
        "dataset.yaml": {"extends": "../pkg_a/dataset.yaml"},
        "methodology.md": "# Отчёт Б\n\nТа же методика, другой заголовок.\n",
    })
    return a, runner.package(b, "pkg_b")


def test_T33_extends(runner, llm):
    """A33: Б наследует А и переопределяет заголовок; изменение А меняет хэш артефакта Б; цикл — ошибка."""
    a, b = _extends_pair(runner)
    v = runner.cli("validate", str(b), "--json")
    assert v.code == 0, v.describe()
    runner.stub = llm(std_scenario())
    r = runner.run(b)
    assert r.code == 0, r.describe()
    doc = load(r.outdir / "document.json")
    assert doc["report"]["title"] == "Отчёт Б", doc["report"]
    assert refs(r.outdir / "facts.json")["total.delta"] == 50, "унаследованные расчёты не выполнены"

    b2 = Package({
        "report.yaml": {"extends": "../pkg_a/report.yaml",
                        "claims": {"rules": {"keep_driver": {"predicates": [{"sign": {"fact": 0, "equals": "down"}}]}}}},
        "dataset.yaml": {"extends": "../pkg_a/dataset.yaml"},
        "methodology.md": "# Отчёт Б2\n\nПравило рекомендации переопределено.\n",
    })
    runner.stub = llm(std_scenario())
    r2 = runner.run(runner.package(b2, "pkg_b2"))
    assert r2.code == 1 and r2.json["code"] == "checks_failed", r2.describe()
    from report_engine_kit import trace_of
    assert "rule" in {c["check"] for c in trace_of(r2)["checks"]}, "переопределённое правило не применилось"

    ds = json.loads((a / "dataset.yaml").read_text(encoding="utf-8"))
    ds["ai_context"] = "Изменённое описание в пакете А."
    (a / "dataset.yaml").write_text(json.dumps(ds, ensure_ascii=False), encoding="utf-8")
    runner.stub = llm(std_scenario())
    rr = runner.replay(b, r.outdir / "snapshot.json.gz")
    assert rr.json["code"] == "package_mismatch", rr.describe()

    rep = json.loads((a / "report.yaml").read_text(encoding="utf-8"))
    rep["extends"] = "../pkg_b/report.yaml"
    (a / "report.yaml").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    v = runner.cli("validate", str(b), "--json")
    assert v.code == 1 and any("extends" in f"{e['path']} {e['message']} {e['code']}" for e in v.json["errors"]), \
        v.describe()


def test_T34_preset_kind_checks(runner, llm):
    """A34: тип `{"$preset": "driver"}` проверяется по умолчанию модуля: ложная строка отклоняется."""
    runner.stub = llm(std_scenario(direction="down"))
    r = runner.run(runner.package(min_package()))
    assert r.code == 1 and r.json["code"] == "checks_failed", r.describe()
    from report_engine_kit import trace_of
    assert "claim_predicate" in {c["check"] for c in trace_of(r)["checks"]}


def test_T35_new_from_table(runner):
    """A35: черновик описания данных по таблице базы; пакет проходит validate."""
    src = runner.source_file()
    r = runner.cli("new", "drafted", "--dir", str(runner.tmp), "--source", str(src), "--table", "data.sales", "--json")
    assert r.code == 0, r.describe()
    pkg = runner.tmp / "drafted"
    text = (pkg / "dataset.yaml").read_text(encoding="utf-8")
    for col in ("period", "tenant", "segment", "item", "amount", "qty"):
        assert col in text, f"в черновике нет поля {col}"
    assert "sum(amount)" in text.replace(" ", "") and "sum(qty)" in text.replace(" ", ""), \
        "числовые столбцы не предложены показателями"
    v = runner.cli("validate", str(pkg), "--json")
    assert v.code == 0, v.describe()


def test_T36_built_and_custom_queries_agree(runner, llm):
    """A36: свои queries.sql и построенные запросы на тех же данных дают одинаковые значения фактов."""
    a = runner.run(runner.package(sales_package(), "custom"))
    assert a.code == 0, a.describe()
    runner.stub = llm(std_scenario())
    b = runner.run(runner.package(min_package(), "built"))
    assert b.code == 0, b.describe()
    fa, fb = refs(a.outdir / "facts.json"), refs(b.outdir / "facts.json")
    for k in ("total.current", "total.previous", "total.delta", "by_segment.contrib.A", "by_segment.contrib.B"):
        assert fa[k] == fb[k], f"{k}: {fa[k]} ≠ {fb[k]}"


RLS_SQL = """
ALTER TABLE data.sales ENABLE ROW LEVEL SECURITY;
CREATE POLICY by_scope ON data.sales
  USING (tenant = (current_setting('reports.scope', true)::jsonb ->> 'scope_tenant'));
CREATE ROLE e2e_reader LOGIN PASSWORD '{pw}' NOBYPASSRLS;
GRANT USAGE ON SCHEMA data TO e2e_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA data TO e2e_reader;
"""


def test_T37_scope_reaches_rls(runner, db):
    """A37: SQL пакета не фильтрует по области, но источник с RLS отдаёт только строки области из reports.scope."""
    import secrets
    pw = secrets.token_hex(8)
    try:
        db.sql(RLS_SQL.format(pw=pw))
    except RuntimeError:          # роль уже есть в кластере (повторный прогон) — пересоздать пароль
        db.sql(RLS_SQL.split("CREATE ROLE")[0] + f"ALTER ROLE e2e_reader PASSWORD '{pw}';"
               "GRANT USAGE ON SCHEMA data TO e2e_reader; GRANT SELECT ON ALL TABLES IN SCHEMA data TO e2e_reader;")
    p = sales_package().copy()
    p.files["queries.sql"] = p.files["queries.sql"].replace("WHERE tenant = :scope_tenant GROUP BY period ORDER BY period",
                                                            "WHERE :scope_tenant::text IS NOT NULL GROUP BY period ORDER BY period")
    dsn = db.dsn.replace("postgres:" + db.server.password + "@", f"e2e_reader:{pw}@")
    r = runner.run(runner.package(p), env=runner.env(E2E_SOURCE_DSN=dsn))
    assert r.code == 0, r.describe()
    assert refs(r.outdir / "facts.json")["total.current"] == 400, "строки чужой области попали в расчёт"
