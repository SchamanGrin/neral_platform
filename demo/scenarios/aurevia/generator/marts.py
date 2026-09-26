"""Витрины дашборда: сборка схемы aurevia_mart из aurevia_raw и сверка с независимым SQL-пересчётом (verify).

python -m neral_core run aurevia marts [--check-only]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from neral_core import scenario as platform

from . import db, verify

ROOT = Path(__file__).resolve().parent.parent

# Ключ порога в config.yaml → metrics.*_threshold_pp для метрики; метрики и views — из dashboard.yaml
THRESHOLD_KEY = {"sell_out": "growth", "volume": "growth", "velocity": "growth",
                 "market_share": "market_share", "wd": "wd"}


def run_sql(conn, name: str, schema: str, src: str):
    db.run_sql(conn, ROOT / "sql" / name, schema=schema, src=src)


def build(conn, cfg: dict, dash: dict, src: str, target: str, log=print):
    """Витрины в target (staging) из src; cfg_metric и cfg_view_metric — из dashboard.yaml и порогов модели."""
    thr = cfg["metrics"]
    t0 = time.time()
    run_sql(conn, "marts.sql", target, src)
    with conn.cursor() as cur:
        for i, (m, d) in enumerate(dash["metrics"].items(), 1):
            key = THRESHOLD_KEY[m]
            cur.execute(f"INSERT INTO {target}.cfg_metric VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (m, d["name"], d["yoy_kind"], d["value_unit"], d["yoy_unit"], d.get("higher_is_better", True),
                         thr["status_threshold_pp"][key], thr["trend_threshold_pp"][key], i))
        for view, v in dash["views"].items():
            for i, m in enumerate(v["metrics"], 1):
                cur.execute(f"INSERT INTO {target}.cfg_view_metric VALUES (%s,%s,%s)", (view, m, i))
    log(f"  витрины собраны в {target}: {time.time() - t0:.0f} с")
    with conn.cursor() as cur:
        for t in ("fact_brand", "fact_market", "fact_wd", "geo_node"):
            cur.execute(f"SELECT count(*) FROM {target}.{t}")
            log(f"  {target}.{t}: {cur.fetchone()[0]:,} строк".replace(",", " "))


def install_functions(conn, mart: str, src: str):
    """KPI и интерфейсы (metric_values, hierarchy). Тело plpgsql хранит имена схем текстом — после подмены
    схем функции создаются заново в рабочей схеме."""
    run_sql(conn, "marts_kpi.sql", mart, src)
    run_sql(conn, "interfaces.sql", mart, src)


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


def check(conn, cfg: dict, src: str, s: str, log=print) -> bool:
    """Сверка витрин s с verify.kpi (чистый SQL по сырым фактам src) на срезах сценариев и уровне точек."""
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
    ref = verify.yoy(verify.kpi(conn, src, "o.outlet_id IN (SELECT outlet_id FROM " + src + ".dim_outlet WHERE retailer_id = 3)",
                                "subcategory = 'Увлажнение' AND category = 'Уход за лицом'", mat26),
                     verify.kpi(conn, src, "o.outlet_id IN (SELECT outlet_id FROM " + src + ".dim_outlet WHERE retailer_id = 3)",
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

    # кластеры карты (group_values): группа из всех точек территории = территория по всем метрикам;
    # ответственный группы из точек разных территорий — их общий руководитель
    with conn.cursor() as cur:
        cur.execute(f"SELECT o.outlet_id::text FROM {s}.dim_outlet o JOIN {s}.geo_node_territory t USING (territory_id) "
                    f"WHERE t.node_id = %s", (terr,))
        tree = {o: "g" for (o,) in cur.fetchall()}
        cur.execute(f"SELECT metric, value, yoy, manager_position FROM {s}.group_values(%s, 'mat', '2026-08-01', '{{}}', %s)",
                    (terr, json.dumps(tree)))
        grp = {m: (v, y, pos) for m, v, y, pos in cur.fetchall()}
    own = kpi(conn, s, terr, "self", "mat", "2026-08-01")[terr]
    good = set(grp) == set(own) and all(grp[m][0] == own[m]["value"] and grp[m][1] == own[m]["yoy"] for m in own)
    ok_all &= good
    log(f"  {'OK  ' if good else 'FAIL'} Волгоград: кластер из всех {len(tree)} точек = узел (MAT, все метрики)")
    with conn.cursor() as cur:
        cur.execute(f"""SELECT n.node_id, array_agg(DISTINCT o.territory_id), min(u.node_id)
                        FROM {s}.geo_node n JOIN {s}.geo_node_territory t USING (node_id)
                        JOIN {s}.dim_outlet o ON o.territory_id = t.territory_id
                        JOIN {s}.geo_node u ON u.node_id = 'cd:' || o.territory_id
                        WHERE n.view = 'ce' AND n.is_leaf GROUP BY 1 HAVING count(DISTINCT u.parent_id) = 1
                           AND count(DISTINCT o.territory_id) > 1 ORDER BY 1 LIMIT 1""")
        city, terrs, one = cur.fetchone()
        cur.execute(f"SELECT g.manager_name FROM {s}.geo_node g JOIN {s}.geo_node t ON t.parent_id = g.node_id "
                    f"WHERE t.node_id = %s", (one,))
        boss = cur.fetchone()[0]
        cur.execute(f"SELECT outlet_id::text FROM {s}.dim_outlet WHERE territory_id = ANY (%s)", (terrs,))
        tree = {o: "g" for (o,) in cur.fetchall()}
        cur.execute(f"SELECT DISTINCT manager_name FROM {s}.group_values(%s, 'mat', '2026-08-01', '{{}}', %s)",
                    (city, json.dumps(tree)))
        got = [r[0] for r in cur.fetchall()]
    good = got == [boss]
    ok_all &= good
    log(f"  {'OK  ' if good else 'FAIL'} {city}: {len(terrs)} территорий в кластере → общий руководитель {boss}"
        + ("" if good else f" (получено {got})"))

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
    """Пересборка только витрин из рабочей aurevia_raw: staging → сверка → подмена (без генерации данных)."""
    ap = argparse.ArgumentParser(prog="scenarios.aurevia.generator.marts", description="Витрины дашборда Ауревии")
    ap.add_argument("--check-only", action="store_true", help="только сверка рабочих витрин")
    a = ap.parse_args(argv)
    sc = platform.of_file(__file__)
    cfg, sch = sc.config(), sc.schemas
    src, stage, target = sch["schema"], sch["mart_staging_schema"], sch["mart_schema"]
    conn = db.connect()
    if a.check_only:
        ok = check(conn, cfg, src, target)
    else:
        from neral_core import dashboard
        dash, r = dashboard.load(sc.dir, sc.id)
        if dash is None:
            print(r.details)
            return 1
        build(conn, cfg, dash, src, stage)
        dashboard.write(conn, stage, dash)
        install_functions(conn, stage, src)
        ok = check(conn, cfg, src, stage)
        if ok:
            with conn.transaction():
                db.swap(conn, stage, target)
                install_functions(conn, target, src)
    print("ИТОГ:", "витрины сходятся с независимым пересчётом" if ok else "есть расхождения")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
