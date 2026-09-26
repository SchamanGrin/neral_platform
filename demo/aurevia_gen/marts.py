"""Витрины дашборда: сборка схемы mart из neral_demo и сверка с независимым SQL-пересчётом (verify).

python -m aurevia_gen.marts [--config config.yaml] [--check-only]
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import yaml

from . import db, verify

ROOT = Path(__file__).resolve().parent.parent

# metric, название, вид YoY, единица значения, единица YoY, ключ порога в config.yaml
METRICS = [
    ("sell_out", "Sell-out", "growth", "rub", "pct", "growth"),
    ("volume", "Volume", "growth", "units", "pct", "growth"),
    ("market_share", "Market Share", "delta", "pct", "pp", "market_share"),
    ("wd", "Weighted Distribution", "delta", "pct", "pp", "wd"),
    ("velocity", "Velocity", "growth", "units_per_sku_outlet_month", "pct", "growth"),
]
VIEWS = {"cd": ["sell_out", "volume", "market_share"], "ce": ["wd", "velocity", "market_share"]}


def run_sql(conn, name: str, schema: str, src: str):
    sql = (ROOT / "sql" / name).read_text().replace("{schema}", schema).replace("{src}", src)
    with conn.cursor() as cur:
        cur.execute(sql)


def build(conn, cfg: dict, log=print):
    src, stage, target = cfg["db"]["schema"], cfg["db"]["mart_staging_schema"], cfg["db"]["mart_schema"]
    thr = cfg["metrics"]
    t0 = time.time()
    run_sql(conn, "marts.sql", stage, src)
    with conn.cursor() as cur:
        for i, (m, name, kind, vu, yu, key) in enumerate(METRICS, 1):
            cur.execute(f"INSERT INTO {stage}.cfg_metric VALUES (%s,%s,%s,%s,%s,true,%s,%s,%s)",
                        (m, name, kind, vu, yu, thr["status_threshold_pp"][key], thr["trend_threshold_pp"][key], i))
        for view, ms in VIEWS.items():
            for i, m in enumerate(ms, 1):
                cur.execute(f"INSERT INTO {stage}.cfg_view_metric VALUES (%s,%s,%s)", (view, m, i))
    log(f"  витрины собраны в {stage}: {time.time() - t0:.0f} с")
    # функции создаются уже в рабочей схеме: тело функции хранит имя схемы текстом
    with conn.transaction():
        db.swap(conn, stage, target)
        run_sql(conn, "marts_kpi.sql", target, src)
    with conn.cursor() as cur:
        for t in ("fact_brand", "fact_market", "fact_wd", "geo_node"):
            cur.execute(f"SELECT count(*) FROM {target}.{t}")
            log(f"  {target}.{t}: {cur.fetchone()[0]:,} строк".replace(",", " "))


def kpi(conn, s, node, scope, period, month, **flt):
    args = {"p_" + k: v for k, v in flt.items()}
    named = "".join(f", {k} => %({k})s" for k in args)
    with conn.cursor() as cur:
        cur.execute(f"SELECT node_id, metric, value, yoy, trend_value, status, trend "
                    f"FROM {s}.kpi(%(n)s, %(sc)s, %(p)s, %(m)s::date{named})",
                    {"n": node, "sc": scope, "p": period, "m": month, **args})
        rows = cur.fetchall()
    out = {}
    for node_id, metric, value, yoy, t, status, trend in rows:
        out.setdefault(node_id, {})[metric] = {"value": value, "yoy": yoy, "t": t, "status": status, "trend": trend}
    return out


def check(conn, cfg: dict, log=print) -> bool:
    """Сверка витрин с verify.kpi (чистый SQL по сырым фактам) на срезах сценариев и уровне точек."""
    src, s = cfg["db"]["schema"], cfg["db"]["mart_schema"]
    ok_all = True
    with conn.cursor() as cur:
        cur.execute(f"SELECT node_id, node_name FROM {s}.geo_node")
        by_name = {name: nid for nid, name in cur.fetchall()}

    def cmp(label, mart, ref, tol=1e-4):  # kpi() округляет YoY до 4 знаков
        nonlocal ok_all
        bad = []
        for m, want in ref.items():
            got = mart[m]["yoy"]
            got = None if got is None else float(got)
            if got is None or abs(got - want) > tol:
                bad.append(f"{m}: витрина {got} ≠ SQL {want:.6f}")
        ok_all &= not bad
        log(f"  {'OK  ' if not bad else 'FAIL'} {label}" + ("" if not bad else ": " + "; ".join(bad)))

    def ref_yoy(where_o, where_sku, cur_m, ly_m):
        r = verify.yoy(verify.kpi(conn, src, where_o, where_sku, cur_m), verify.kpi(conn, src, where_o, where_sku, ly_m))
        return {"sell_out": r["sellout"] * 100, "volume": r["volume"] * 100, "velocity": r["velocity"] * 100,
                "market_share": r["market_share"], "wd": r["wd"]}

    ytd26 = [verify.ym(2026, m) for m in range(1, 9)]
    ytd25 = [verify.ym(2025, m) for m in range(1, 9)]
    for sid, sc in cfg["zone_scenarios"].items():
        mart = kpi(conn, s, by_name[sc["zone"]], "self", "month", "2026-08-01")[by_name[sc["zone"]]]
        cmp(f"{sid} {sc['zone']}, август 2026", mart, ref_yoy(f"zone = '{sc['zone']}'", "true", ["2026-08-01"], ["2025-08-01"]))
    mart = kpi(conn, s, "cd", "self", "ytd", "2026-08-01")["cd"]
    cmp("Россия, YTD 2026", mart, ref_yoy("true", "true", ytd26, ytd25))
    fd = by_name["Сибирский ФО"]
    mart = kpi(conn, s, fd, "self", "ytd", "2026-08-01", channel=2, category="Дермокосметика")[fd]
    cmp("E Сибирский ФО × Аптеки × Дерма, YTD", mart,
        ref_yoy("fd = 'Сибирский' AND channel_id = 2", "category = 'Дермокосметика'", ytd26, ytd25))
    hero = cfg["hero_sku"]
    mart = kpi(conn, s, "ce", "self", "ytd", "2026-08-01", sku=hero)["ce"]
    cmp(f"H Hero {hero}, YTD", mart, ref_yoy("true", f"sku_id = '{hero}'", ytd26, ytd25))
    sk = "Уход за лицом / Увлажнение"
    mart = kpi(conn, s, "ce", "self", "mat", "2026-08-01", subcategory_key=sk, retailer=3)["ce"]
    mat26 = [verify.ym(2025, m) for m in range(9, 13)] + ytd26
    mat25 = [verify.ym(2024, m) for m in range(9, 13)] + ytd25
    ref = verify.yoy(verify.kpi(conn, src, "o.outlet_id IN (SELECT outlet_id FROM neral_demo.dim_outlet WHERE retailer_id = 3)",
                                "subcategory = 'Увлажнение' AND category = 'Уход за лицом'", mat26),
                     verify.kpi(conn, src, "o.outlet_id IN (SELECT outlet_id FROM neral_demo.dim_outlet WHERE retailer_id = 3)",
                                "subcategory = 'Увлажнение' AND category = 'Уход за лицом'", mat25))
    cmp("ЛЭТУАЛЬ × Лицо / Увлажнение, MAT", mart,
        {"sell_out": ref["sellout"] * 100, "volume": ref["volume"] * 100, "velocity": ref["velocity"] * 100,
         "market_share": ref["market_share"], "wd": ref["wd"]})

    # уровень точек: Σ Sell-out и Volume точек = значение территории; оба пути — витрина точек и сырые факты
    terr = by_name["Волгоград"]
    for label, flt in (("весь бренд", {}), ("Уход за лицом × Аптеки", {"category": "Уход за лицом", "channel": 2}),
                       (f"SKU {hero}", {"sku": hero}), ("подкатегория", {"subcategory_key": sk})):
        pts = kpi(conn, s, terr, "children", "mat", "2026-08-01", **flt)
        own = kpi(conn, s, terr, "self", "mat", "2026-08-01", **flt)[terr]
        good = all(abs(sum(float(v[m]["value"] or 0) for v in pts.values()) - float(own[m]["value"])) < 0.01
                   for m in ("sell_out", "volume"))
        ok_all &= good
        log(f"  {'OK  ' if good else 'FAIL'} Волгоград, {label}: {len(pts)} точек, Σ точек = территория (MAT)")

    # дети узла в сумме дают родителя
    kids = kpi(conn, s, "cd", "children", "quarter", "2026-08-01")
    root = kpi(conn, s, "cd", "self", "quarter", "2026-08-01")["cd"]
    total = sum(float(v["sell_out"]["value"]) for v in kids.values())
    good = abs(total - float(root["sell_out"]["value"])) < 0.01 and len(kids) == 6
    ok_all &= good
    log(f"  {'OK  ' if good else 'FAIL'} Россия: Σ Sell-out 6 зон = Россия (квартал)")

    # окно вне данных — no_data, а не 0
    r = kpi(conn, s, "cd", "self", "mat", "2025-06-01")["cd"]["sell_out"]
    good = r["status"] == "no_data" and r["yoy"] is None
    ok_all &= good
    log(f"  {'OK  ' if good else 'FAIL'} MAT июнь 2025 (нет базы прошлого года) → no_data")
    return ok_all


def main(argv=None):
    ap = argparse.ArgumentParser(prog="aurevia_gen.marts", description="Витрины дашборда Neral demo")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--check-only", action="store_true", help="только сверка готовых витрин")
    a = ap.parse_args(argv)
    cfg = yaml.safe_load(Path(a.config).read_text())
    conn = db.connect()
    if not a.check_only:
        build(conn, cfg)
    ok = check(conn, cfg)
    print("ИТОГ:", "витрины сходятся с независимым пересчётом" if ok else "есть расхождения")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
