"""Интерфейс сценария Larch Valley для платформы (neral_core.pipeline). ctx: cfg, conn, raw, mart (имена схем:
staging при сборке, рабочие при verify), geo_dir, seed, dashboard, log. Схемы не придумывать — только из ctx."""
from __future__ import annotations

import json
from pathlib import Path

from neral_core import db
from neral_core.checks import CheckResult, from_legacy

from . import model, signals, stories

SQL = Path(__file__).resolve().parent.parent / "sql"

# Таблицы сырого слоя в порядке загрузки и индексы после загрузки
INDEXES = [
    "fact_sale (d, item_id)", "fact_sale (guest_id)", "fact_sale (visit_id)", "fact_visit (visit_id)",
    "fact_visit (d)", "fact_session (d, object)", "fact_start (d)", "fact_contact (d)", "fact_contact (guest_id)",
    "fact_review (object, d)", "fact_ad_cost (d)", "fact_plan (d)",
]


def generate(ctx) -> list[CheckResult]:
    seed = ctx.seed if ctx.seed is not None else ctx.cfg["seed"]
    ds, scale, it = model.calibrate(ctx.cfg, seed, log=ctx.log)
    ctx.log(f"  модель: seed {seed}, подгонка сюжетных дней — {it} итераций")
    db.run_sql(ctx.conn, SQL / "raw.sql", schema=ctx.raw)
    for name, df in ds.tables.items():
        db.copy_df(ctx.conn, ctx.raw, name, df)
        ctx.log(f"  {name}: {len(df):,} строк")
    with ctx.conn.cursor() as cur:
        for ix in INDEXES:
            cur.execute(f"CREATE INDEX ON {ctx.raw}.{ix}")
        for t in ("fact_sale", "fact_visit", "fact_session", "fact_contact"):
            cur.execute(f"ANALYZE {ctx.raw}.{t}")
    return from_legacy(model.checks(ds, ctx.cfg))


def build_marts(ctx):
    """Витрины sql/marts.sql уже собраны платформой; здесь — рейтинг объектов (окно из config.yaml) и лента
    сигналов по правилам config.yaml → signals на каждую дату отчёта."""
    with ctx.conn.cursor() as cur:
        cur.execute(f"INSERT INTO {ctx.mart}.meta VALUES ('seasons', %s::jsonb)",
                    (json.dumps({k: {"from": v["from"], "to": v["to"]} for k, v in ctx.cfg["seasons"].items()}),))
    signals.build(ctx.conn, ctx.cfg, ctx.mart, log=ctx.log)


def checks(ctx) -> list[CheckResult]:
    """Сюжеты брифа через функции страницы и независимый пересчёт по сырому слою."""
    return stories.run(ctx.conn, ctx.cfg, ctx.raw, ctx.mart, log=ctx.log)
