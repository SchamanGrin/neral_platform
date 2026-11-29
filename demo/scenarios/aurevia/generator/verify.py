"""Независимая проверка готового датасета: сценарии пересчитываются чистым SQL по таблицам схемы
и сверяются с ожиданиями ТЗ и с actual из scenario_registry.

python -m neral_core run aurevia verify [--schema aurevia_raw]
"""
from __future__ import annotations

import argparse
import json
import sys

from neral_core import scenario as platform

from . import db

OUT = """
  o AS (SELECT o.outlet_id, r.channel_id, g.federal_district fd, z.unit_name zone, t.unit_name territory
        FROM {s}.dim_outlet o JOIN {s}.dim_retailer r USING (retailer_id) JOIN {s}.dim_geography g USING (city_id)
        JOIN {s}.bridge_outlet_commercial_unit b USING (outlet_id)
        JOIN {s}.dim_commercial_unit t ON t.commercial_unit_id = b.commercial_unit_id
        JOIN {s}.dim_commercial_unit rg ON rg.commercial_unit_id = t.parent_commercial_unit_id
        JOIN {s}.dim_commercial_unit z ON z.commercial_unit_id = rg.parent_commercial_unit_id)"""


def kpi(conn, s, where_o="true", where_sku="true", months=("2026-08-01",)):
    """Sell-out, Volume, пары с продажами, рынок, WD для среза. Рынок — категории SKU среза."""
    ms = ", ".join(f"'{m}'::date" for m in months)
    sql = f"""
    WITH {OUT.replace("{s}", s)},
      sk AS (SELECT sku_id, category FROM {s}.dim_sku WHERE {where_sku}),
      f AS (SELECT f.* , sk.category FROM {s}.fact_brand_sales_monthly f JOIN sk USING (sku_id)
            JOIN o USING (outlet_id) WHERE f.month_start IN ({ms}) AND {where_o}),
      pres AS (SELECT DISTINCT month_start, outlet_id, category FROM f),
      m AS (SELECT m.month_start, m.outlet_id, m.category, m.market_sales_rub FROM {s}.fact_market_monthly m
            JOIN o USING (outlet_id) WHERE m.month_start IN ({ms}) AND {where_o}
              AND m.category IN (SELECT DISTINCT category FROM sk))
    SELECT (SELECT sum(brand_sales_rub) FROM f), (SELECT sum(brand_units) FROM f), (SELECT count(*) FROM f),
           (SELECT sum(market_sales_rub) FROM m),
           (SELECT sum(m.market_sales_rub) FILTER (WHERE p.outlet_id IS NOT NULL) / sum(m.market_sales_rub)
              FROM m LEFT JOIN pres p USING (month_start, outlet_id, category))"""
    with conn.cursor() as cur:
        cur.execute(sql)
        r = cur.fetchone()
    sell, vol, pairs, mkt, wd = (float(x or 0) for x in r)
    return {"sellout": sell, "volume": vol, "pairs": pairs, "share": sell / mkt if mkt else 0, "wd": wd,
            "velocity": vol / pairs if pairs else 0}


def yoy(cur, prev):
    return {"sellout": cur["sellout"] / prev["sellout"] - 1, "volume": cur["volume"] / prev["volume"] - 1,
            "velocity": cur["velocity"] / prev["velocity"] - 1, "market_share": (cur["share"] - prev["share"]) * 100,
            "wd": (cur["wd"] - prev["wd"]) * 100, "cur": cur}


def arrow(t, thr):
    return "up" if t > thr else "down" if t < -thr else "flat"


def ym(y, mth):
    return f"{y}-{mth:02d}-01"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", default=platform.of_file(__file__).schemas["schema"])
    a = ap.parse_args(argv)
    s = a.schema
    conn = db.connect()
    with conn.cursor() as cur:
        cur.execute(f"SELECT key, value FROM {s}.metadata")
        meta = dict(cur.fetchall())
        cur.execute(f"SELECT scenario_id, actual, passed FROM {s}.scenario_registry")
        reg = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
    thr = meta["metrics_contract"]["trend_threshold_pp"]
    cfg = meta["config"]
    ytd26 = [ym(2026, m) for m in range(1, 9)]
    ytd25 = [ym(2025, m) for m in range(1, 9)]
    rows, all_ok = [], True

    def rep(sid, name, ok, fact, reg_ok):
        nonlocal all_ok
        all_ok &= bool(ok) and bool(reg_ok)
        rows.append((sid, name, ok, fact, reg_ok))

    # Commercial Director: зоны
    for sid, sc in cfg["zone_scenarios"].items():
        w = f"zone = '{sc['zone']}'"
        k = {p: kpi(conn, s, w, months=ms) for p, ms in
             {"a26": [ym(2026, 8)], "a25": [ym(2025, 8)], "j26": [ym(2026, 7)], "j25": [ym(2025, 7)],
              "q26": [ym(2026, 7), ym(2026, 8)], "q25": [ym(2025, 7), ym(2025, 8)]}.items()}
        aug, jul, q3 = yoy(k["a26"], k["a25"]), yoy(k["j26"], k["j25"]), yoy(k["q26"], k["q25"])
        ok, parts = True, []
        for met, (sign, arr) in sc["expect"].items():
            g = met in ("sellout", "volume")
            t = (aug[met] - jul[met]) * (100 if g else 1)
            ar = arrow(t, thr["growth"] if g else thr["market_share"])
            good = (aug[met] > 0) == (sign > 0) and (q3[met] > 0) == (sign > 0) and ar == arr
            ok &= good
            v = aug[met] * 100 if g else aug[met]
            parts.append(f"{met} {v:+.2f}{'%' if g else ' п.п.'} {ar}")
        rep(sid, f"{sc['zone']}", ok, "; ".join(parts), reg[sid][1])

    for z in cfg["balancing_zones"]:
        w = f"zone = '{z}'"
        aug = yoy(kpi(conn, s, w, months=[ym(2026, 8)]), kpi(conn, s, w, months=[ym(2025, 8)]))
        rep(f"CD-{z}", z, aug["sellout"] > 0, f"sellout {aug['sellout'] * 100:+.2f}%", reg[f"CD-{z}"][1])

    pv = cfg["price_volume"]
    a8 = yoy(kpi(conn, s, months=[ym(2026, 8)]), kpi(conn, s, months=[ym(2025, 8)]))
    yt = yoy(kpi(conn, s, months=ytd26), kpi(conn, s, months=ytd25))
    ok = all(pv["sellout"][0] <= r["sellout"] <= pv["sellout"][1] and pv["volume"][0] <= r["volume"] <= pv["volume"][1] for r in (a8, yt))
    rep("PV", "Price/Volume", ok, f"авг: sellout {a8['sellout'] * 100:+.2f}%, volume {a8['volume'] * 100:+.2f}%; "
        f"YTD: sellout {yt['sellout'] * 100:+.2f}%, volume {yt['volume'] * 100:+.2f}%", reg["PV"][1])

    def ce(sid, where_o, where_sku):
        return yoy(kpi(conn, s, where_o, where_sku, ytd26), kpi(conn, s, where_o, where_sku, ytd25))

    def fmt(r):
        return (f"WD {r['cur']['wd'] * 100:.1f}% (Δ {r['wd']:+.2f} п.п.), velocity {r['velocity'] * 100:+.1f}%, "
                f"доля Δ {r['market_share']:+.3f} п.п.")

    r = ce("E", "fd = 'Сибирский' AND channel_id = 2", "category = 'Дермокосметика'")
    rep("E", "Сибирский ФО × Аптеки × Дерма", r["wd"] > 0 and r["velocity"] < 0 and r["market_share"] < 0, fmt(r), reg["E"][1])
    fsk = ", ".join(f"'{x}'" for x in cfg["scenario_f_skus"])
    r = ce("F", "fd = 'Приволжский'", f"sku_id IN ({fsk})")
    rep("F", "Приволжский ФО × Волосы, 3 SKU", r["cur"]["wd"] <= 0.25 and r["velocity"] > 0.10 and r["market_share"] > 0,
        fmt(r), reg["F"][1])
    r = ce("G", "channel_id = 2", "category = 'Дермокосметика'")
    rep("G", "Россия × Аптеки × Дерма", r["wd"] > 0 and r["velocity"] > 0 and r["market_share"] > 0, fmt(r), reg["G"][1])
    h = ce("H", "true", f"sku_id = '{cfg['hero_sku']}'")
    face = ce("H", "true", "category = 'Уход за лицом'")
    fo = ce("H", "true", f"category = 'Уход за лицом' AND sku_id <> '{cfg['hero_sku']}'")
    ok = (h["wd"] >= -2 and h["cur"]["wd"] >= 0.70 and -0.30 <= h["velocity"] <= -0.20
          and face["sellout"] < 0 and fo["sellout"] > 0)
    rep("H", "Hero SKU", ok, fmt(h) + f"; Уход за лицом {face['sellout'] * 100:+.2f}%, без Hero {fo['sellout'] * 100:+.2f}%",
        reg["H"][1])

    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*), count(*) FILTER (WHERE passed) FROM {s}.validation_report")
        n, npass = cur.fetchone()
    print(f"Схема {s}: dataset_valid = {meta.get('dataset_valid')}, validation_report {npass}/{n} пройдено")
    print(f"{'ID':<16}{'SQL':<6}{'реестр':<8}факт (пересчёт SQL)")
    for sid, name, ok, fact, reg_ok in rows:
        print(f"{sid:<16}{'OK' if ok else 'FAIL':<6}{'OK' if reg_ok else 'FAIL':<8}{name}: {fact}")
    all_ok &= meta.get("dataset_valid") is True and n == npass
    print("ИТОГ:", "все сценарии подтверждены независимым пересчётом" if all_ok else "есть расхождения")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
