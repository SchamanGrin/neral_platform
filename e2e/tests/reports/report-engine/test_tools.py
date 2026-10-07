"""Стандартные тулы на синтетических данных с известным ответом (A13). Ожидания тест считает сам по формулам
спеки (раздел 3, «Стандартные тулы»; В7): аддитивный вклад, Kitagawa в симметричной форме, тождество LMDI."""

import math

import pytest

from lib import llm_stub as ls
from report_engine_kit import load
from report_engine_pkgs import TOOLS_DATA_SQL, step, tools_package, tools_write

pytestmark = pytest.mark.local

TOL = 1e-9


@pytest.fixture
def tdb(pg):
    d = pg.create_db()
    d.sql(TOOLS_DATA_SQL)
    return d


@pytest.fixture
def trun(runner, tdb, llm):
    runner.db = tdb
    runner.stub = llm(lambda req: ls.answer(tools_write(req.facts())) if req.step == "write"
                      else ls.text("Дополнительных срезов не нужно."))
    return runner


def facts_of(trun, prepare, tenant):
    r = trun.run(trun.package(tools_package(prepare)), params={}, scope={"scope_tenant": tenant})
    assert r.code == 0, r.describe()
    return {f["ref"]: f["value"] for f in load(r.outdir / "facts.json") if f.get("ref")}


def v(x):
    return None if x is None else float(str(x))


def close(a, b, scale=1.0):
    return abs(a - b) <= TOL * max(1.0, abs(scale))


def rows(tdb, tenant):
    out = tdb.sql(f"SELECT period, seg, amount, qty FROM data.t WHERE tenant = '{tenant}' ORDER BY 1, 2")
    res = {}
    for line in out.splitlines():
        p, s, a, q = line.split("|")
        res[(p, s)] = (float(a), float(q))
    return res


def test_T13_compare(trun):
    """A13: compare — текущее, базовое, Δ, Δ%."""
    f = facts_of(trun, [], "main")
    assert v(f["cmp.current"]) == 292 and v(f["cmp.previous"]) == 350
    assert v(f["cmp.delta"]) == -58
    assert close(v(f["cmp.delta_pct"]), -58 / 350)


def test_T13b_compare_from_zero(trun):
    """A13: база 0 → Δ% = null."""
    f = facts_of(trun, [], "fromzero")
    assert v(f["cmp.delta"]) == 10 and f["cmp.delta_pct"] is None


def test_T13c_additive_with_negative_and_zero(trun):
    """A13: аддитивный вклад с ростом, падением и обнулением элемента; сумма = Δ; доли от Δ."""
    f = facts_of(trun, [step("dec", "decompose", "rows", method="additive", by="seg")], "main")
    contrib = {s: v(f[f"dec.contrib.{s}"]) for s in "ABC"}
    assert contrib == {"A": 32, "B": -40, "C": -50}, contrib
    assert v(f["dec.delta"]) == -58 and close(sum(contrib.values()), -58)
    for s in "ABC":
        assert close(v(f[f"dec.share.{s}"]), contrib[s] / -58)


def test_T13d_additive_zero_delta(trun):
    """A13: нулевая Δ → вклады 0, доли null."""
    f = facts_of(trun, [step("dec", "decompose", "rows", method="additive", by="seg")], "flat")
    assert v(f["dec.delta"]) == 0
    assert v(f["dec.contrib.A"]) == 0 and f["dec.share.A"] is None


def test_T13j_compensating_changes(trun):
    """A13: +10 и −10 → Δ = 0, вклады ненулевые с суммой 0, доли null."""
    f = facts_of(trun, [step("dec", "decompose", "rows", method="additive", by="seg")], "comp")
    assert v(f["dec.delta"]) == 0
    assert v(f["dec.contrib.A"]) == 10 and v(f["dec.contrib.B"]) == -10
    assert f["dec.share.A"] is None and f["dec.share.B"] is None


def test_T13k_empty_selection(trun):
    """A13: пустая выборка → значения null, без ошибки тула."""
    r = trun.run(trun.package(tools_package([step("empty", "compare", "nothing")])), params={},
                 scope={"scope_tenant": "main"})
    assert r.code == 0, r.describe()
    f = {x["ref"]: x["value"] for x in load(r.outdir / "facts.json") if x.get("ref", "").startswith("empty.")}
    assert f and all(f[k] is None for k in ("empty.current", "empty.previous", "empty.delta")), f


def test_T13e_kitagawa_symmetric(trun, tdb):
    """A13: Kitagawa (симметричная форма) — состав и ставка по формуле, без остатка."""
    f = facts_of(trun, [step("kit", "decompose", "rows", method="kitagawa", by="seg", weight_col="qty")], "main")
    d = rows(tdb, "main")
    segs = sorted({s for _, s in d})
    w = {p: sum(d[(p, s)][1] for s in segs) for p in ("2026-01", "2026-02")}
    W = {(p, s): d[(p, s)][1] / w[p] for p in w for s in segs}
    R = {(p, s): d[(p, s)][0] / d[(p, s)][1] for p in w for s in segs}
    mix = sum((W[("2026-02", s)] - W[("2026-01", s)]) * (R[("2026-02", s)] + R[("2026-01", s)]) / 2 for s in segs)
    rate = sum((W[("2026-02", s)] + W[("2026-01", s)]) / 2 * (R[("2026-02", s)] - R[("2026-01", s)]) for s in segs)
    total = 292 / 36 - 350 / 35
    assert close(v(f["kit.mix"]), mix) and close(v(f["kit.rate"]), rate), (f["kit.mix"], f["kit.rate"], mix, rate)
    assert close(v(f["kit.delta"]), total) and close(v(f["kit.mix"]) + v(f["kit.rate"]), total)


def test_T13f_lmdi_identity_with_zero(trun):
    """A13: LMDI — сумма эффектов = Δ в допуске, в т. ч. когда значение элемента обнуляется."""
    f = facts_of(trun, [step("lm", "decompose", "rows", method="lmdi", by="seg", factors=["f1", "f2"])], "main")
    eff = v(f["lm.effect.f1"]) + v(f["lm.effect.f2"])
    assert v(f["lm.delta"]) == -58 and close(eff, -58, 350), (f["lm.effect.f1"], f["lm.effect.f2"])
    assert all(math.isfinite(v(f[k])) for k in ("lm.effect.f1", "lm.effect.f2"))


def test_T13l_lmdi_two_zero_factors(trun):
    """A13: значение обнуляется двумя множителями сразу → эффект поровну между ними, сумма = Δ."""
    f = facts_of(trun, [step("lm", "decompose", "rows", method="lmdi", by="seg", factors=["f1", "f2"])], "zero2")
    assert v(f["lm.delta"]) == -50
    assert close(v(f["lm.effect.f1"]), -25, 50) and close(v(f["lm.effect.f2"]), -25, 50), f


def test_T13g_lmdi_sign_change_is_tool_error(trun):
    """A13: смена знака множителя в LMDI → ошибка тула (`tool_error`)."""
    p = tools_package([step("lm", "decompose", "rows", method="lmdi", by="seg", factors=["f1", "f2"])])
    r = trun.run(trun.package(p), params={}, scope={"scope_tenant": "neg"})
    assert r.code == 1 and r.json["code"] == "tool_error", r.describe()


def test_T13h_top_contributors(trun):
    """A13: топ-N в обе стороны с долей от Δ."""
    f = facts_of(trun, [step("top", "top_contributors", "rows", by="seg", n=2)], "main")
    assert v(f["top.rank_up.A"]) == 1
    assert v(f["top.rank_down.C"]) == 1 and v(f["top.rank_down.B"]) == 2
    assert v(f["top.contrib.C"]) == -50 and close(v(f["top.share.C"]), -50 / -58)


def test_T13i_trend(trun):
    """A13: trend — направление и наклон по ряду."""
    p = step("tr", "trend", "totals")
    for k in ("current", "previous"):
        p["args"].pop(k)
    f = facts_of(trun, [p], "series")
    assert f["tr.direction"] == "up" and v(f["tr.slope"]) > 0 and v(f["tr.acceleration"]) > 0
