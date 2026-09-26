"""Модель Ауревии: генерация и загрузка в staging (вызывает hooks.generate при neral build aurevia).

python -m scenarios.aurevia.generator [--seed 42] [--max-iter 10] — только модель и проверка сценариев, без базы.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from neral_core import scenario as platform

from . import __version__, db, dims as dims_mod, metrics, osm, scenarios, validate
from .model import Model

ROOT = Path(__file__).resolve().parent.parent


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def initial_knobs(cfg):
    ce = cfg["ce_scenarios"]
    return {
        "E_new": ce["E"]["new_velocity"], "E_old": ce["E"]["old_velocity"],
        "G_new": ce["G"]["new_velocity"], "G_old": ce["G"]["old_velocity"],
        "F_mult": ce["F"]["velocity_mult"], "H_mult": ce["H"]["velocity_mult"],
        "H_face_other": ce["H"]["face_other_mult"],
        "targets": {k: list(sc["target_sellout"]) for k, sc in cfg["zone_scenarios"].items()},
        "brand_target": cfg["brand_sellout_target_2026"],
    }


def run_model(cfg, seed, max_iter=10):
    """Измерения, рынок, бренд, сценарии с подгонкой. → (dims, model, результаты сценариев, итераций, ok)."""
    rng = np.random.default_rng(seed)
    log("1/6 OSM: границы городов и адресные здания (кэш cache/osm)")
    osm_data = osm.load_all(cfg["cities"], ROOT / cfg["osm"]["cache_dir"], log=lambda m: None)
    log("2/6 Измерения: точки universe, территории продаж, ответственные")
    d = dims_mod.build(cfg, osm_data, rng, log=log)

    log("3/6 Рынок, ассортимент, цены, калибровка")
    m = Model(cfg, d, rng)
    m.prepare()
    m.build_market()
    m.build_assortment()
    m.build_prices()
    m.build_static()
    m.knobs = initial_knobs(cfg)
    m.calibrate_base(log=log)
    log(f"  пар «точка × SKU»: {m.n_pairs:,}".replace(",", " "))

    log("4/6 Сценарии: генерация и проверка (до %d итераций)" % max_iter)
    results, ok = [], False
    for it in range(1, max_iter + 1):
        m.solve_zones(log=log)
        m.sample(seed + it)
        m.reconcile_market()
        results = scenarios.evaluate(m, cfg)
        failed = [r["scenario_id"] for r in results if not r["passed"]]
        log(f"  итерация {it}: провалено {len(failed)} {failed if failed else ''}".rstrip())
        if not failed:
            ok = True
            break
        if not scenarios.adjust(m, results, log=log):
            break
    return d, m, results, it, ok


def load(conn, schema, cfg, cfg_orig, seed, d, m, results, iterations, started, t0):
    """Загрузка в schema (staging) и валидация раздела 13 ТЗ. cfg_orig — конфиг до прогона модели (в metadata).
    → проверки в формате validation_report."""
    log(f"5/6 Загрузка в {schema} (COPY, помесячно)")
    db.run_sql_file(conn, "schema.sql", schema)
    db.load_dims(conn, schema, cfg, d, m)
    db.load_facts(conn, schema, m, log=log)
    db.run_sql_file(conn, "constraints.sql", schema)

    log("6/6 Валидация по данным staging")
    checks = validate.run(conn, schema, cfg, d)
    for r in results:
        checks.append({"check_id": f"SCEN_{r['scenario_id']}", "check_name": f"Сценарий {r['scenario_id']}: {r['scenario_name']}",
                       "expected": r["expected"], "actual": r["actual"], "passed": r["passed"]})
    valid = all(c["passed"] for c in checks)
    db.write_registry(conn, schema, results)
    db.write_validation(conn, schema, checks)
    db.write_metadata(conn, schema, {
        "disclaimer": cfg["disclaimer"],
        "brand": cfg["brand"],
        "seed": seed,
        "generator_version": __version__,
        "run_started_at": started.isoformat(),
        "run_finished_at": datetime.now(timezone.utc).isoformat(),
        "run_seconds": round(time.time() - t0, 1),
        "period": {"start": "2024-01-01", "end": "2026-08-01", "months": 32, "grain": "calendar month, month_start"},
        "metrics_contract": metrics.CONTRACT | {"trend_threshold_pp": cfg["metrics"]["trend_threshold_pp"]},
        "config": cfg_orig,
        "calibrated_knobs": m.knobs,
        "zone_mu": m.mu,
        "scenario_iterations": iterations,
        "market_cells_raised_to_60pct_cap": m.market_bumped,
        "population_source": "Росстат, оценка на 01.01.2025 (тыс. чел., ru.wikipedia: «Список городов России с населением более 100 тысяч жителей»)",
        "osm_source": "OpenStreetMap contributors, ODbL; Nominatim (границы), Overpass API (адресные здания, выборка по последней цифре номера дома)",
        "dataset_valid": valid,
    })
    for c in checks:
        log(f"  {'OK  ' if c['passed'] else 'FAIL'} {c['check_id']}: {c['actual'] if not c['check_id'].startswith('SCEN') else ''}")
    return checks


def main(argv=None):
    ap = argparse.ArgumentParser(prog="scenarios.aurevia.generator", description="Модель Ауревии без загрузки в базу")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--max-iter", type=int, default=10)
    args = ap.parse_args(argv)
    cfg = platform.of_file(__file__).config()
    seed = args.seed if args.seed is not None else cfg["seed"]
    log(f"Ауревия {__version__}: seed={seed}")
    _, _, results, _, ok = run_model(cfg, seed, args.max_iter)
    for r in results:
        log(f"  {r['scenario_id']}: {'OK' if r['passed'] else 'FAIL'} {r['actual']}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
