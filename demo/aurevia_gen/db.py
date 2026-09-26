"""PostgreSQL: подключение из окружения, DDL, загрузка через COPY, атомарная замена схемы."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path = ROOT / ".env"):
    """Подхватывает .env, не перетирая уже заданные переменные окружения."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def connect() -> psycopg.Connection:
    load_env()
    return psycopg.connect(host=os.environ["PGHOST"], port=os.environ.get("PGPORT", "5432"),
                           dbname=os.environ["PGDATABASE"], user=os.environ["PGUSER"],
                           password=os.environ.get("PGPASSWORD"), autocommit=True)


def run_sql_file(conn, name: str, schema: str):
    sql = (ROOT / "sql" / name).read_text().replace("{schema}", schema)
    with conn.cursor() as cur:
        cur.execute(sql)


def copy_df(conn, schema: str, table: str, df: pd.DataFrame):
    buf = io.StringIO()
    df.to_csv(buf, index=False, header=False, na_rep="")
    cols = ", ".join(df.columns)
    with conn.cursor() as cur:
        with cur.copy(f"COPY {schema}.{table} ({cols}) FROM STDIN (FORMAT csv, NULL '')") as cp:
            cp.write(buf.getvalue())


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


def write_validation(conn, schema: str, checks: list[dict]):
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {schema}.validation_report")
        for c in checks:
            cur.execute(f"INSERT INTO {schema}.validation_report VALUES (%s,%s,%s,%s,%s,%s)",
                        (c["check_id"], c["check_name"], str(c["expected"]), str(c["actual"]), bool(c["passed"]),
                         c.get("details")))


def write_metadata(conn, schema: str, items: dict):
    with conn.cursor() as cur:
        for k, v in items.items():
            cur.execute(f"INSERT INTO {schema}.metadata VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        (k, json.dumps(v, ensure_ascii=False, default=str)))


def swap(conn, staging: str, target: str):
    """Атомарно: staging становится рабочей схемой, предыдущая версия удаляется."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {target} CASCADE")
            cur.execute(f"ALTER SCHEMA {staging} RENAME TO {target}")
