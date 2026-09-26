"""Загрузка датасета Ауревии в staging. Подключение, COPY, подмена схем — общие, из neral_core.db."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from neral_core.db import connect, copy_df, run_sql, swap, write_metadata, write_validation  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


def run_sql_file(conn, name: str, schema: str):
    run_sql(conn, ROOT / "sql" / name, schema=schema)


def month_start(t: int) -> str:
    y, m = 2024 + t // 12, t % 12 + 1
    return f"{y:04d}-{m:02d}-01"


def load_dims(conn, schema: str, cfg: dict, dims, model):
    sk = model.skus
    copy_df(conn, schema, "dim_sku", pd.DataFrame({"sku_id": sk.sku_id, "sku_name": sk.sku_name, "brand": cfg["brand"],
                                                   "category": sk.category, "subcategory": sk.subcategory}))
    copy_df(conn, schema, "dim_channel", dims.channels[["channel_id", "channel_name"]])
    copy_df(conn, schema, "dim_retailer", dims.retailers[["retailer_id", "retailer_name", "channel_id"]])
    copy_df(conn, schema, "dim_geography", dims.cities[["city_id", "city_name", "subject_name", "federal_district", "population"]])
    o = dims.outlets
    copy_df(conn, schema, "dim_outlet", o[["outlet_id", "outlet_name", "retailer_id", "city_id", "address", "latitude", "longitude"]]
            .assign(latitude=o.latitude.map("{:.6f}".format), longitude=o.longitude.map("{:.6f}".format)))
    copy_df(conn, schema, "dim_commercial_unit", dims.units[["commercial_unit_id", "parent_commercial_unit_id", "level", "level_name",
                                                             "unit_name", "manager_name", "manager_position"]])
    copy_df(conn, schema, "bridge_outlet_commercial_unit", dims.bridge)


def load_facts(conn, schema: str, model, log=print):
    """Помесячная загрузка фактов: пиковая память не растёт с числом месяцев."""
    sku_ids = model.skus.sku_id.to_numpy()
    cats = np.array(model.cats)
    n_brand = n_mkt = 0
    oc_o, oc_c = np.nonzero(model.has_market)
    for t in range(model.U.shape[1]):
        ms = month_start(t)
        u = model.U[:, t]
        sel = np.flatnonzero(u > 0)
        df = pd.DataFrame({"month_start": ms, "outlet_id": model.p_out[sel] + 1, "sku_id": sku_ids[model.p_sku[sel]],
                           "brand_units": u[sel], "brand_sales_rub": np.char.mod("%.2f", model.R[sel, t])})
        copy_df(conn, schema, "fact_brand_sales_monthly", df)
        n_brand += len(df)
        df = pd.DataFrame({"month_start": ms, "outlet_id": oc_o + 1, "category": cats[oc_c],
                           "market_units": model.market_units[oc_o, oc_c, t].astype(np.int64),
                           "market_sales_rub": np.char.mod("%.2f", model.market[oc_o, oc_c, t])})
        copy_df(conn, schema, "fact_market_monthly", df)
        n_mkt += len(df)
    log(f"  загружено: fact_brand_sales_monthly {n_brand:,} строк, fact_market_monthly {n_mkt:,} строк".replace(",", " "))
    return n_brand, n_mkt


def write_registry(conn, schema: str, scenarios: list[dict]):
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {schema}.scenario_registry")
        for s in scenarios:
            cur.execute(f"INSERT INTO {schema}.scenario_registry VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (s["scenario_id"], s["scenario_name"], s["dashboard"], json.dumps(s["scope"], ensure_ascii=False),
                         s["period"], json.dumps(s["expected"], ensure_ascii=False),
                         json.dumps(s["actual"], ensure_ascii=False), s["passed"]))
