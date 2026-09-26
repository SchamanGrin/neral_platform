"""Проверки раздела 13 ТЗ по данным, уже загруженным в staging-схему (SQL), плюс геометрия (Python)."""
from __future__ import annotations

import numpy as np

from . import geo

ZONE_CTE = """
WITH oz AS (
  SELECT b.outlet_id, t.unit_name AS territory, z.unit_name AS zone
  FROM {s}.bridge_outlet_commercial_unit b
  JOIN {s}.dim_commercial_unit t ON t.commercial_unit_id = b.commercial_unit_id
  JOIN {s}.dim_commercial_unit r ON r.commercial_unit_id = t.parent_commercial_unit_id
  JOIN {s}.dim_commercial_unit z ON z.commercial_unit_id = r.parent_commercial_unit_id)
"""


def q(conn, sql, s):
    with conn.cursor() as cur:
        cur.execute(sql.replace("{s}", s))
        return cur.fetchall()


def one(conn, sql, s):
    return q(conn, sql, s)[0]


def run(conn, s: str, cfg: dict, dims) -> list[dict]:
    checks = []

    def add(cid, name, expected, actual, passed, details=None):
        checks.append({"check_id": cid, "check_name": name, "expected": expected, "actual": actual,
                       "passed": bool(passed), "details": details})

    # ---------------- Ассортимент
    n = one(conn, "SELECT count(*) FROM {s}.dim_sku", s)[0]
    add("ASSORT_01", "Ровно 50 SKU", "50", n, n == 50)
    rows = q(conn, "SELECT category, count(*) FROM {s}.dim_sku GROUP BY 1", s)
    got = {c: k for c, k in rows}
    exp = cfg["expected_category_counts"]
    add("ASSORT_02", "Категории и число SKU по разделу 4", exp, got, got == exp)
    rows = q(conn, """SELECT count(*) FROM {s}.dim_sku d WHERE NOT EXISTS
                     (SELECT 1 FROM {s}.fact_brand_sales_monthly f WHERE f.sku_id = d.sku_id)""", s)
    add("ASSORT_03", "У каждого SKU есть продажи", "0 SKU без продаж", rows[0][0], rows[0][0] == 0)
    brands = q(conn, "SELECT DISTINCT brand FROM {s}.dim_sku", s)
    add("ASSORT_04", "Один бренд «Ауревия»", cfg["brand"], [b[0] for b in brands], [b[0] for b in brands] == [cfg["brand"]])

    # ---------------- Точки
    n = one(conn, "SELECT count(*) FROM {s}.dim_outlet", s)[0]
    add("OUTLET_01", "Universe 35 000–40 000 точек", "35000–40000", n, 35000 <= n <= 40000)
    n = one(conn, "SELECT count(DISTINCT outlet_id) FROM {s}.fact_brand_sales_monthly WHERE month_start = '2026-08-01'", s)[0]
    add("OUTLET_02", "Ровно 25 000 точек с продажами в августе 2026", "25000", n, n == 25000)
    ranges = ", ".join(f"({r['retailer_id']}, {r['sku'][0]}, {r['sku'][1]})" for r in cfg["retailers"])
    rows = q(conn, f"""
        WITH c AS (SELECT f.month_start, f.outlet_id, count(*) AS n FROM {{s}}.fact_brand_sales_monthly f GROUP BY 1, 2),
             rg(retailer_id, lo, hi) AS (VALUES {ranges})
        SELECT count(*) FILTER (WHERE c.n < rg.lo OR c.n > rg.hi), count(*) FILTER (WHERE c.n < 5 OR c.n > 30),
               min(c.n), max(c.n), count(*)
        FROM c JOIN {{s}}.dim_outlet o USING (outlet_id) JOIN rg USING (retailer_id)""", s)
    bad, bad_abs, mn, mx, tot = rows[0]
    add("OUTLET_03", "В точке бренда 5–30 SKU в месяц в пределах своего типа", "0 нарушений",
        f"{bad} нарушений диапазона типа, {bad_abs} вне 5–30; min {mn}, max {mx}; точка-месяцев {tot}",
        bad == 0 and bad_abs == 0)

    # ---------------- География
    names = [r[0] for r in q(conn, "SELECT city_name FROM {s}.dim_geography ORDER BY city_id", s)]
    exp_names = [c["city_name"] for c in cfg["cities"]]
    add("GEO_01", "Ровно 20 городов из раздела 6", "20 городов списка", f"{len(names)} городов", names == exp_names)
    n = one(conn, """SELECT count(*) FROM {s}.dim_outlet WHERE coalesce(address,'') = '' OR latitude IS NULL
                     OR longitude IS NULL OR city_id IS NULL""", s)[0]
    add("GEO_02", "У каждой точки есть адрес и координаты", "0 пропусков", n, n == 0)
    pts = q(conn, "SELECT city_id, latitude::float8, longitude::float8 FROM {s}.dim_outlet", s)
    arr = np.array(pts, dtype=float)
    outside = 0
    for cid, poly in dims.polygons.items():
        m = arr[:, 0] == cid
        outside += int((~geo.points_in_rings(arr[m, 2], arr[m, 1], poly)).sum())
    add("GEO_03", "Координаты точки внутри полигона города (OSM)", "0 точек вне полигона", outside, outside == 0)
    n = one(conn, """SELECT count(*) FROM (SELECT city_id, lower(replace(address,'ё','е')) FROM {s}.dim_outlet
                     GROUP BY 1, 2 HAVING count(*) > 1) d""", s)[0]
    add("GEO_04", "Нет дублей адресов", "0 дублей", n, n == 0)

    # ---------------- Иерархии
    rows = one(conn, """SELECT count(*), count(b.outlet_id), count(*) FILTER (WHERE u.level <> 4)
                        FROM {s}.dim_outlet o LEFT JOIN {s}.bridge_outlet_commercial_unit b USING (outlet_id)
                        LEFT JOIN {s}.dim_commercial_unit u ON u.commercial_unit_id = b.commercial_unit_id""", s)
    add("HIER_01", "Каждая точка — в одном городе и ровно в одной территории продаж",
        "все точки привязаны к единице уровня 4", f"точек {rows[0]}, привязано {rows[1]}, не к территории {rows[2]}",
        rows[0] == rows[1] and rows[2] == 0)
    rows = one(conn, """
        WITH RECURSIVE t AS (
          SELECT commercial_unit_id, level, 1 AS depth, ARRAY[commercial_unit_id] AS path
          FROM {s}.dim_commercial_unit WHERE parent_commercial_unit_id IS NULL
          UNION ALL
          SELECT c.commercial_unit_id, c.level, t.depth + 1, t.path || c.commercial_unit_id
          FROM {s}.dim_commercial_unit c JOIN t ON c.parent_commercial_unit_id = t.commercial_unit_id
          WHERE NOT c.commercial_unit_id = ANY(t.path))
        SELECT (SELECT count(*) FROM {s}.dim_commercial_unit), count(*), max(depth),
               count(*) FILTER (WHERE depth <> level),
               (SELECT count(*) FROM {s}.dim_commercial_unit WHERE parent_commercial_unit_id IS NULL)
        FROM t""", s)
    per_level = dict(q(conn, "SELECT level, count(*) FROM {s}.dim_commercial_unit GROUP BY 1 ORDER BY 1", s))
    add("HIER_02", "Дерево коммерческих единиц без циклов, 4 уровня", "1 корень, все единицы достижимы, глубина 4",
        f"единиц {rows[0]}, достижимо {rows[1]}, глубина {rows[2]}, корней {rows[4]}, по уровням {per_level}",
        rows[0] == rows[1] and rows[2] == 4 and rows[3] == 0 and rows[4] == 1
        and per_level.get(2) == 6 and per_level.get(3) == 11)
    n = one(conn, """SELECT count(*) FROM {s}.dim_commercial_unit
                     WHERE coalesce(manager_name,'') = '' OR coalesce(manager_position,'') = ''""", s)[0]
    dup = one(conn, "SELECT count(*) - count(DISTINCT manager_name) FROM {s}.dim_commercial_unit", s)[0]
    add("HIER_03", "У каждой единицы есть ФИО и должность, ФИО без повторов", "0 пропусков, 0 повторов",
        f"пропусков {n}, повторов {dup}", n == 0 and dup == 0)
    # территория не пересекает границу города
    n = one(conn, """SELECT count(*) FROM (SELECT b.commercial_unit_id FROM {s}.bridge_outlet_commercial_unit b
                     JOIN {s}.dim_outlet o USING (outlet_id) GROUP BY 1 HAVING count(DISTINCT o.city_id) > 1) x""", s)[0]
    add("HIER_04", "Территория продаж лежит в одном городе", "0 территорий в нескольких городах", n, n == 0)

    # ---------------- Непрерывность (раздел 8)
    c = dims.cities.reset_index(drop=True)
    xy = c[["x", "y"]].to_numpy()
    for lvl, col, cid in (("регион", "region", "CONT_01"), ("зона", "zone", "CONT_02")):
        groups = {g: list(c.index[c[col] == g]) for g in c[col].unique()}
        rep = geo.continuity_report(xy, groups)
        bad = [r for r in rep if not r["connected"] or r["intruders"]]
        det = "; ".join(f"{r['unit']}: связность {r['connected']}, чужие города в оболочке "
                        f"{[c.city_name[i] for i in r['intruders']]}" for r in bad) or "все единицы непрерывны"
        add(cid, f"Непрерывность: {lvl} — связный подграф Делоне, в выпуклой оболочке нет чужих городов",
            "0 нарушений", len(bad), not bad, det)
    n = one(conn, """SELECT count(*) FROM (SELECT unit_name FROM {s}.dim_commercial_unit WHERE level = 4
                     GROUP BY 1 HAVING count(*) > 1) x""", s)[0]
    add("CONT_03", "Названия территорий уникальны", "0 дублей", n, n == 0)

    # ---------------- Факты
    r = one(conn, """SELECT count(*) FILTER (WHERE brand_units <= 0), count(*) FILTER (WHERE brand_sales_rub <= 0), count(*)
                     FROM {s}.fact_brand_sales_monthly""", s)
    add("FACT_01", "Нет отрицательных и нулевых штук бренда", "0", r[0], r[0] == 0)
    add("FACT_02", "brand_sales_rub > 0", "0 строк ≤ 0", r[1], r[1] == 0)
    add("FACT_06", "Объём fact_brand_sales_monthly (оценка 10–13 млн)", "10–13 млн строк", r[2], 10_000_000 <= r[2] <= 13_000_000)
    r = one(conn, """
        WITH b AS (SELECT f.month_start, f.outlet_id, s.category, sum(brand_units) u, sum(brand_sales_rub) r
                   FROM {s}.fact_brand_sales_monthly f JOIN {s}.dim_sku s USING (sku_id) GROUP BY 1, 2, 3)
        SELECT count(*) FILTER (WHERE m.outlet_id IS NULL), count(*) FILTER (WHERE m.market_sales_rub < b.r),
               count(*) FILTER (WHERE m.market_units < b.u), count(*)
        FROM b LEFT JOIN {s}.fact_market_monthly m USING (month_start, outlet_id, category)""", s)
    add("FACT_03", "market ≥ brand по точке × категории × месяцу (рубли и штуки)", "0 нарушений",
        f"без рынка {r[0]}, рубли {r[1]}, штуки {r[2]} из {r[3]} ячеек", r[0] == 0 and r[1] == 0 and r[2] == 0)
    r = one(conn, """SELECT (SELECT count(DISTINCT month_start) FROM {s}.fact_brand_sales_monthly),
                            (SELECT count(DISTINCT month_start) FROM {s}.fact_market_monthly),
                            (SELECT min(month_start) FROM {s}.fact_brand_sales_monthly),
                            (SELECT max(month_start) FROM {s}.fact_brand_sales_monthly)""", s)
    add("FACT_04", "Данные есть за все 32 месяца", "32 / 32, 2024-01…2026-08",
        f"бренд {r[0]}, рынок {r[1]}, {r[2]}…{r[3]}", r[0] == 32 and r[1] == 32)
    r = one(conn, """
        WITH exp AS (SELECT o.outlet_id, count(*) FILTER (WHERE true) AS n FROM {s}.dim_outlet o GROUP BY 1)
        SELECT count(*) FILTER (WHERE (o.channel_id = 1 AND n <> 6) OR (o.channel_id = 2 AND (n <> 5 OR has_prof))
                                   OR (o.channel_id = 3 AND (n <> 3 OR NOT ok3))), count(*)
        FROM (SELECT m.month_start, m.outlet_id, count(*) n,
                     bool_or(m.category = 'Профессиональный уход') has_prof,
                     bool_and(m.category IN ('Профессиональный уход','Уход за волосами','Уход за лицом')) ok3
              FROM {s}.fact_market_monthly m GROUP BY 1, 2) x
        JOIN (SELECT outlet_id, channel_id FROM {s}.dim_outlet JOIN {s}.dim_retailer USING (retailer_id)) o USING (outlet_id)""", s)
    n_om = one(conn, "SELECT count(*) * 32 FROM {s}.dim_outlet", s)[0]
    add("FACT_05", "Рынок у каждой точки в каждом месяце, только релевантные каналу категории",
        f"{n_om} точка-месяцев, 0 нарушений", f"точка-месяцев {r[1]}, нарушений {r[0]}", r[0] == 0 and r[1] == n_om)

    # ---------------- Метрики
    r = one(conn, ZONE_CTE + """,
        b AS (SELECT f.month_start, f.outlet_id, s.category, sum(brand_sales_rub) r
              FROM {s}.fact_brand_sales_monthly f JOIN {s}.dim_sku s USING (sku_id) GROUP BY 1, 2, 3),
        j AS (SELECT m.*, coalesce(b.r, 0) r, o.city_id, o.retailer_id, oz.zone, oz.territory
              FROM {s}.fact_market_monthly m LEFT JOIN b USING (month_start, outlet_id, category)
              JOIN {s}.dim_outlet o USING (outlet_id) JOIN oz USING (outlet_id))
        SELECT
          (SELECT max(r / market_sales_rub) FROM j),
          (SELECT max(x) FROM (SELECT sum(r) / sum(market_sales_rub) x FROM j GROUP BY city_id, category, month_start) a),
          (SELECT max(x) FROM (SELECT sum(r) / sum(market_sales_rub) x FROM j GROUP BY retailer_id, category, month_start) a),
          (SELECT max(x) FROM (SELECT sum(r) / sum(market_sales_rub) x FROM j GROUP BY territory, month_start) a),
          (SELECT max(x) FROM (SELECT sum(r) / sum(market_sales_rub) x FROM j GROUP BY zone, category, month_start) a),
          (SELECT max(x) FROM (SELECT sum(market_sales_rub) FILTER (WHERE r > 0) / sum(market_sales_rub) x
                               FROM j GROUP BY city_id, category, month_start) a),
          (SELECT min(r / market_sales_rub) FROM j)""", s)
    ok = all(v is not None and 0 <= float(v) <= 1 for v in r)
    add("MET_01", "Market Share и WD в пределах 0–100% на всех уровнях", "0–100%",
        f"max доля: ячейка {float(r[0]):.1%}, город×кат×мес {float(r[1]):.1%}, сеть×кат×мес {float(r[2]):.1%}, "
        f"территория×мес {float(r[3]):.1%}, зона×кат×мес {float(r[4]):.1%}; max WD город×кат×мес {float(r[5]):.1%}", ok)
    r = q(conn, ZONE_CTE + """
        SELECT count(*) FILTER (WHERE cur IS NULL OR cur = 0 OR prev IS NULL OR prev = 0), count(*)
        FROM (SELECT g.zone, g.m, sum(f.brand_sales_rub) FILTER (WHERE f.month_start = g.m) cur,
                     sum(f.brand_sales_rub) FILTER (WHERE f.month_start = (g.m - interval '1 year')::date) prev
              FROM (SELECT DISTINCT zone, generate_series('2025-01-01'::date, '2026-08-01', '1 month')::date m FROM oz) g
              JOIN oz ON oz.zone = g.zone
              JOIN {s}.fact_brand_sales_monthly f ON f.outlet_id = oz.outlet_id
                   AND f.month_start IN (g.m, (g.m - interval '1 year')::date)
              GROUP BY 1, 2) x""", s)[0]
    add("MET_02", "YoY считается для всех месяцев 2025–2026 (бренд по зонам)", "0 месяцев без базы",
        f"{r[0]} из {r[1]} зона-месяцев без базы", r[0] == 0 and r[1] == 6 * 20)

    # ---------------- Покрытие
    r = one(conn, ZONE_CTE + """
        SELECT count(DISTINCT d.channel_id), count(DISTINCT oz.zone), count(DISTINCT o.city_id)
        FROM {s}.fact_brand_sales_monthly f JOIN {s}.dim_outlet o USING (outlet_id)
        JOIN {s}.dim_retailer d USING (retailer_id) JOIN oz USING (outlet_id)
        WHERE f.month_start = '2026-08-01'""", s)
    add("COVER_01", "Бренд есть во всех 3 каналах, 6 зонах и 20 городах (август 2026)", "3 / 6 / 20",
        f"{r[0]} / {r[1]} / {r[2]}", tuple(r) == (3, 6, 20))

    # ---------------- Масштаб
    r = one(conn, """SELECT (SELECT sum(brand_sales_rub) FROM {s}.fact_brand_sales_monthly)
                          / (SELECT sum(market_sales_rub) FROM {s}.fact_market_monthly)""", s)[0]
    yr = q(conn, """SELECT extract(year FROM b.m)::int, b.r / m.r FROM
                    (SELECT date_trunc('year', month_start) m, sum(brand_sales_rub) r FROM {s}.fact_brand_sales_monthly GROUP BY 1) b
                    JOIN (SELECT date_trunc('year', month_start) m, sum(market_sales_rub) r FROM {s}.fact_market_monthly GROUP BY 1) m
                    USING (m) ORDER BY 1""", s)
    ok = 0.03 <= float(r) <= 0.05 and all(0.03 <= float(v) <= 0.05 for _, v in yr)
    add("SCALE_01", "Доля рынка бренда по 20 городам — 3–5%", "3–5% (весь период и каждый год)",
        f"весь период {float(r):.2%}; " + ", ".join(f"{y}: {float(v):.2%}" for y, v in yr), ok)
    r = q(conn, ZONE_CTE + """,
        b AS (SELECT oz.zone, s.category, sum(brand_sales_rub) r FROM {s}.fact_brand_sales_monthly f
              JOIN {s}.dim_sku s USING (sku_id) JOIN oz USING (outlet_id) GROUP BY 1, 2),
        m AS (SELECT oz.zone, category, sum(market_sales_rub) r FROM {s}.fact_market_monthly JOIN oz USING (outlet_id) GROUP BY 1, 2)
        SELECT b.zone, b.category, b.r / m.r FROM b JOIN m USING (zone, category) ORDER BY 3 DESC""", s)
    mx = r[0]
    add("SCALE_02", "Нет зоны × категории с долей ≥ 40%", "< 40%", f"максимум {mx[0]} × {mx[1]}: {float(mx[2]):.2%}",
        float(mx[2]) < 0.40)
    cat_share = q(conn, """SELECT s.category, b.r / m.r FROM
        (SELECT category, sum(brand_sales_rub) r FROM {s}.fact_brand_sales_monthly JOIN {s}.dim_sku USING (sku_id) GROUP BY 1) b
        JOIN (SELECT category, sum(market_sales_rub) r FROM {s}.fact_market_monthly GROUP BY 1) m USING (category)
        JOIN (SELECT DISTINCT category FROM {s}.dim_sku) s USING (category)""", s)
    rng = {"Дермокосметика": (0.08, 0.12), "Уход за лицом": (0.04, 0.06), "Профессиональный уход": (0.05, 0.08),
           "Очищение и гигиена": (0.03, 0.04), "Уход за волосами": (0.02, 0.03), "Уход за телом": (0.02, 0.03)}
    ok = all(rng[c][0] <= float(v) <= rng[c][1] for c, v in cat_share)
    add("SCALE_03", "Доли по категориям в целевых диапазонах (раздел 10)", str({k: f"{a:.0%}–{b:.0%}" for k, (a, b) in rng.items()}),
        ", ".join(f"{c}: {float(v):.2%}" for c, v in cat_share), ok)
    r = one(conn, ZONE_CTE + """,
        x AS (SELECT oz.territory, sum(f.r) / sum(m.r) sh FROM
              (SELECT outlet_id, sum(market_sales_rub) r FROM {s}.fact_market_monthly GROUP BY 1) m
              LEFT JOIN (SELECT outlet_id, sum(brand_sales_rub) r FROM {s}.fact_brand_sales_monthly GROUP BY 1) f USING (outlet_id)
              JOIN oz USING (outlet_id) GROUP BY 1)
        SELECT min(sh), max(sh), max(sh) / min(sh) FROM x""", s)
    add("SCALE_04", "Доли по территориям различаются минимум в 2 раза", "max / min ≥ 2",
        f"min {float(r[0]):.2%}, max {float(r[1]):.2%}, отношение {float(r[2]):.2f}", float(r[2]) >= 2)
    return checks
