"""Интерфейс сценария Ауревии для платформы (neral_core.pipeline). ctx — neral_core.pipeline.Ctx:
cfg, conn, raw, mart (имена схем: staging при сборке, рабочие при verify), geo_dir, seed, dashboard, log."""
from __future__ import annotations

import copy
import time
from datetime import datetime, timezone

from neral_core.checks import CheckResult, from_legacy

from . import __main__ as model_run, geo_export, marts, verify


def _cfg(ctx) -> dict:
    """Конфиг с именами схем ctx: модули генератора читают их из cfg["db"]."""
    cfg = copy.deepcopy(ctx.cfg)
    cfg["db"] = {**cfg["db"], "schema": ctx.raw, "mart_schema": ctx.mart}
    return cfg


def generate(ctx) -> list[CheckResult]:
    started, t0 = datetime.now(timezone.utc), time.time()
    cfg_orig = copy.deepcopy(ctx.cfg)
    seed = ctx.seed if ctx.seed is not None else ctx.cfg["seed"]
    ctx.log(f"Ауревия {model_run.__version__}: seed={seed}")
    d, m, results, iterations, _ = model_run.run_model(ctx.cfg, seed)
    rows = model_run.load(ctx.conn, ctx.raw, ctx.cfg, cfg_orig, seed, d, m, results, iterations, started, t0)
    return from_legacy(rows)


def build_marts(ctx):
    """Витрины (sql/marts.sql) уже собраны платформой; здесь — конфиг метрик и views из dashboard.yaml."""
    marts.build(ctx.conn, ctx.cfg, ctx.dashboard, ctx.raw, ctx.mart, log=ctx.log)


def export(ctx):
    geo_export.build(_cfg(ctx), ctx.geo_dir, log=ctx.log)


def checks(ctx) -> list[CheckResult]:
    """Нетиповые проверки смысла: независимый SQL-пересчёт сценариев по raw и сверка витрин с ним."""
    rc = verify.main(["--schema", ctx.raw])
    out = [CheckResult("VERIFY", "Сценарии A–H, PV: независимый SQL-пересчёт по сырым фактам", "scenario",
                       rc == 0, "все сценарии подтверждены", "ок" if rc == 0 else "есть расхождения (см. лог)")]
    ok = marts.check(ctx.conn, _cfg(ctx), ctx.raw, ctx.mart, log=ctx.log)
    out.append(CheckResult("MARTS", "Витрины = независимый пересчёт на срезах сценариев и уровне точек", "scenario",
                           ok, "сходятся", "ок" if ok else "есть расхождения (см. лог)"))
    return out
