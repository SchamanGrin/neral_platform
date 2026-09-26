"""Интерфейс сценария для платформы (neral_core.pipeline). ctx: cfg, conn, raw, mart (имена схем: staging при
сборке, рабочие при verify), geo_dir, seed, dashboard, log. Схемы не придумывать — только из ctx."""
from __future__ import annotations

from pathlib import Path

import numpy as np
from neral_core import db
from neral_core.checks import CheckResult, from_legacy

from . import model

SQL = Path(__file__).resolve().parent.parent / "sql"


def generate(ctx) -> list[CheckResult]:
    seed = ctx.seed if ctx.seed is not None else ctx.cfg["seed"]
    ds = model.build(ctx.cfg, np.random.default_rng(seed))
    ctx.log(f"  модель: {len(ds.stores)} магазинов, {len(ds.sales)} строк факта, seed {seed}")
    db.run_sql(ctx.conn, SQL / "raw.sql", schema=ctx.raw)
    db.copy_df(ctx.conn, ctx.raw, "dim_region", ds.regions)
    db.copy_df(ctx.conn, ctx.raw, "dim_store", ds.stores)
    db.copy_df(ctx.conn, ctx.raw, "dim_category", ds.categories)
    db.copy_df(ctx.conn, ctx.raw, "fact_sales_monthly", ds.sales)
    return from_legacy(model.checks(ds, ctx.cfg))


def build_marts(ctx):
    db.run_sql(ctx.conn, SQL / "marts.sql", schema=ctx.mart, src=ctx.raw)
    thr = ctx.cfg["metrics"]
    with ctx.conn.cursor() as cur:
        for m, d in ctx.dashboard["metrics"].items():
            cur.execute(f"INSERT INTO {ctx.mart}.cfg_metric VALUES (%s, %s, %s, %s)",
                        (m, d.get("higher_is_better", True), thr["status_threshold_pp"][m], thr["trend_threshold_pp"][m]))


def install_functions(ctx):
    db.run_sql(ctx.conn, SQL / "interfaces.sql", schema=ctx.mart)


def checks(ctx) -> list[CheckResult]:
    """Независимый пересчёт: выручка сети за последний месяц по сырому слою = значению metric_values."""
    with ctx.conn.cursor() as cur:
        cur.execute(f"SELECT max(month_start) FROM {ctx.raw}.fact_sales_monthly")
        month = cur.fetchone()[0]
        cur.execute(f"SELECT sum(revenue) FROM {ctx.raw}.fact_sales_monthly WHERE month_start = %s", (month,))
        raw = float(cur.fetchone()[0])
        cur.execute(f"SELECT value FROM {ctx.mart}.metric_values('co', 'self', 'month', %s) WHERE metric = 'revenue'",
                    (month,))
        mart = float(cur.fetchone()[0])
    return [CheckResult("RECALC_revenue", f"Выручка сети за {month}: витрина = сырой слой", "scenario",
                        abs(raw - mart) < 0.01, round(raw, 2), round(mart, 2))]
