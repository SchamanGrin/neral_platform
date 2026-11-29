"""Слепок данных и согласованность: детерминизм, строгое воспроизведение, подмена схемы во время прогона,
только чтение и пределы переходника (A8–A10, A14)."""

import pytest

from lib import llm_stub as ls
from report_engine_kit import default_scenario, load, trace_of
from report_engine_pkgs import T1, sales_package

pytestmark = pytest.mark.local

SWAP_SQL = """
CREATE SCHEMA data_next;
CREATE TABLE data_next.sales AS SELECT period, tenant, segment, item, amount * {k} AS amount, qty FROM data.sales;
CREATE TABLE data_next.meta AS SELECT * FROM data.meta;
BEGIN;
ALTER SCHEMA data RENAME TO data_old;
ALTER SCHEMA data_next RENAME TO data;
COMMIT;
DROP SCHEMA data_old CASCADE;
"""


def with_agent_tool(segment="B"):
    """Сценарий: на первом запросе agent — вызов тула (второе чтение источника), дальше — по умолчанию."""
    state = {"agent": 0}

    def scenario(req):
        if req.step == "agent":
            state["agent"] += 1
            if state["agent"] % 2 == 1:
                return ls.tool_call("segment_detail", {"segment": segment, **T1})
        return default_scenario(req)
    return scenario


def f0(path):
    return [f for f in load(path) if f.get("ref")]


def test_T8_facts_deterministic(runner, llm):
    """A8: два прогона на неизменных данных → факты побайтно равны (F0 и F1 при одинаковых ответах модели)."""
    runner.stub = llm(with_agent_tool())
    pkg = runner.package()
    a = runner.run(pkg)
    runner.stub = llm(with_agent_tool())
    b = runner.run(pkg)
    assert a.code == 0 and b.code == 0, a.describe() + b.describe()
    assert f0(a.outdir / "facts.json") == f0(b.outdir / "facts.json"), "факты F0 различаются"
    assert (a.outdir / "facts.json").read_bytes() == (b.outdir / "facts.json").read_bytes(), "facts.json не равны"


def test_T8b_replay_byte_identical(runner, llm):
    """A8: replay по слепку с теми же ответами модели → facts.json и document.json побайтно равны прогону."""
    runner.stub = llm(with_agent_tool())
    pkg = runner.package()
    a = runner.run(pkg)
    assert a.code == 0, a.describe()
    runner.stub = llm(with_agent_tool())
    b = runner.replay(pkg, a.outdir / "snapshot.json.gz")
    assert b.code == 0, b.describe()
    for name in ("facts.json", "document.json"):
        assert (a.outdir / name).read_bytes() == (b.outdir / name).read_bytes(), f"{name}: replay ≠ прогону"


def test_T9_replay_does_not_touch_source(runner, llm, db):
    """A9: replay после изменения данных и при недоступном источнике — данные слепка."""
    runner.stub = llm(with_agent_tool())
    pkg = runner.package()
    a = runner.run(pkg)
    assert a.code == 0, a.describe()
    db.sql("UPDATE data.sales SET amount = amount * 3")
    runner.stub = llm(with_agent_tool())
    b = runner.replay(pkg, a.outdir / "snapshot.json.gz",
                      env=runner.env(E2E_SOURCE_DSN="postgresql://postgres:x@127.0.0.1:9/none"))
    assert b.code == 0, b.describe()
    assert load(a.outdir / "facts.json") == load(b.outdir / "facts.json")


def test_T9b_replay_query_not_in_snapshot(runner, llm):
    """A9: replay запрашивает данные, которых нет в слепке → `snapshot_miss`."""
    runner.stub = llm(with_agent_tool("B"))
    pkg = runner.package()
    a = runner.run(pkg)
    assert a.code == 0, a.describe()
    runner.stub = llm(with_agent_tool("A"))     # другой параметр запроса by_item — его нет в слепке
    b = runner.replay(pkg, a.outdir / "snapshot.json.gz")
    assert b.json["code"] == "snapshot_miss", b.describe()
    assert b.code != 0


def test_T9c_replay_package_changed(runner, llm):
    """A9: изменён файл пакета → `package_mismatch`."""
    pkg = runner.package()
    a = runner.run(pkg)
    assert a.code == 0, a.describe()
    (pkg / "methodology.md").write_text("# Другая методология\n", encoding="utf-8")
    b = runner.replay(pkg, a.outdir / "snapshot.json.gz")
    assert b.json["code"] == "package_mismatch", b.describe()
    assert b.code != 0


def swap_on_agent(db, times: int):
    """Сценарий: первые `times` запросов agent подменяют рабочую схему (×10, ×100 …), затем вызывают тул."""
    state = {"swaps": 0}

    def scenario(req):
        if req.step == "agent" and req.body.get("messages") and not _has_tool_result(req):
            if state["swaps"] < times:
                state["swaps"] += 1
                db.sql(SWAP_SQL.format(k=10 ** state["swaps"]))
            return ls.tool_call("segment_detail", {"segment": "B", **T1})
        return default_scenario(req)
    return scenario, state


def _has_tool_result(req) -> bool:
    return any(m.get("role") == "tool" for m in req.body.get("messages", []))


@pytest.mark.destructive
def test_T10_strict_schema_swap_restarts(runner, llm, db):
    """A10: подмена рабочей схемы во время прогона → прогон перезапущен, все данные — одной версии, `strict`."""
    scenario, state = swap_on_agent(db, 1)
    runner.stub = llm(scenario)
    r = runner.run(runner.package())
    assert r.code == 0, r.describe()
    assert state["swaps"] == 1
    assert len(trace_of(r)["attempts"]) == 2, trace_of(r).get("attempts")
    facts = load(r.outdir / "facts.json")
    total = next(f for f in facts if f.get("ref") == "total.current")
    item = next(f for f in facts if f["key"] == "item_delta.b2")
    assert float(str(total["value"])) == 4000, "F0 не из новой версии данных"
    assert float(str(item["value"])) == 100, "F1 не из той же версии, что F0"
    assert load(r.outdir / "document.json")["data"]["guarantee"] == "strict"


@pytest.mark.destructive
def test_T10b_strict_gives_up(runner, llm, db):
    """A10: подмена при каждой попытке → `consistency_lost`, код 3, документа нет."""
    scenario, state = swap_on_agent(db, 99)
    runner.stub = llm(scenario)
    r = runner.run(runner.package())
    assert r.code == 3 and r.json["code"] == "consistency_lost", r.describe()
    assert state["swaps"] == 3, f"попыток: {state['swaps']} (ожидалось 1 + 2 повтора)"
    assert not (r.outdir / "document.json").exists()


def test_T10c_version_label_changed_restarts(runner, llm, db):
    """A10 (уровень version): метка версии сменилась между запросами → прогон перезапущен на новой метке."""
    p = sales_package().copy()
    p.files["report.yaml"]["source"]["consistency"] = "version"
    state = {"changed": False}

    def scenario(req):
        if req.step == "agent" and not _has_tool_result(req):
            if not state["changed"]:
                state["changed"] = True
                db.sql("UPDATE data.meta SET value = 'v2'; UPDATE data.sales SET amount = amount * 2")
            return ls.tool_call("segment_detail", {"segment": "B", **T1})
        return default_scenario(req)
    runner.stub = llm(scenario)
    r = runner.run(runner.package(p))
    assert r.code == 0, r.describe()
    assert len(trace_of(r)["attempts"]) == 2
    data = load(r.outdir / "document.json")["data"]
    assert data["guarantee"] == "version" and data["version"] == "v2", data


def test_T14_read_only(runner, db):
    """A14: запрос пакета пытается писать → отказ (`READ ONLY`), данные не изменились."""
    p = sales_package().copy()
    p.files["queries.sql"] += ("\n-- name: sneaky\nINSERT INTO data.sales VALUES "
                               "(:scope_tenant, :scope_tenant, 'Z', 'z', 1, 1) RETURNING period, amount;\n")
    p.files["report.yaml"]["prepare"][0]["args"]["query"] = "sneaky"
    before = db.sql("SELECT count(*) FROM data.sales")
    r = runner.run(runner.package(p))
    assert r.code == 3 and r.json["code"] == "source_error", r.describe()
    assert db.sql("SELECT count(*) FROM data.sales") == before, "запрос пакета изменил данные"


def test_T14b_row_limit(runner):
    """A14: ответ больше предела строк → ошибка источника, к модели не ходили."""
    runner.limits["max_rows"] = 2
    r = runner.run(runner.package())       # by_segment возвращает 4 строки
    assert r.code == 3 and r.json["code"] == "source_error", r.describe()
    assert runner.stub.requests == []
