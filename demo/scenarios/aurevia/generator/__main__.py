"""Генерация Ауревии: python -m neral_core build aurevia [--seed 42] (или python -m scenarios.aurevia.generator)."""
from __future__ import annotations

import argparse
import copy
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from neral_core import scenario as platform

from . import __version__, db, dims as dims_mod, marts, metrics, osm, scenarios, validate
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


def main(argv=None):
    ap = argparse.ArgumentParser(prog="scenarios.aurevia.generator", description="Генератор синтетического датасета «Ауревия»")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--max-iter", type=int, default=10)
    ap.add_argument("--no-load", action="store_true", help="только генерация и проверка сценариев, без базы")
    args = ap.parse_args(argv)

    started = datetime.now(timezone.utc)
    t0 = time.time()
    cfg = platform.of_file(__file__).config()
    cfg_orig = copy.deepcopy(cfg)
    seed = args.seed if args.seed is not None else cfg["seed"]
    rng = np.random.default_rng(seed)
    log(f"Ауревия {__version__}: seed={seed}")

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

    log("4/6 Сценарии: генерация и проверка (до %d итераций)" % args.max_iter)
    results, ok = [], False
    for it in range(1, args.max_iter + 1):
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
    iterations = it

    if args.no_load:
        for r in results:
            log(f"  {r['scenario_id']}: {'OK' if r['passed'] else 'FAIL'} {r['actual']}")
        return 0 if ok else 1

    s_stage, s_prod = cfg["db"]["staging_schema"], cfg["db"]["schema"]
    log(f"5/6 Загрузка в {s_stage} (COPY, помесячно)")
    conn = db.connect()
    db.run_sql_file(conn, "schema.sql", s_stage)
    db.load_dims(conn, s_stage, cfg, d, m)
    db.load_facts(conn, s_stage, m, log=log)
    db.run_sql_file(conn, "constraints.sql", s_stage)

    log("6/6 Валидация по данным staging")
    checks = validate.run(conn, s_stage, cfg, d)
    for r in results:
        checks.append({"check_id": f"SCEN_{r['scenario_id']}", "check_name": f"Сценарий {r['scenario_id']}: {r['scenario_name']}",
                       "expected": r["expected"], "actual": r["actual"], "passed": r["passed"]})
    valid = all(c["passed"] for c in checks)
    db.write_registry(conn, s_stage, results)
    db.write_validation(conn, s_stage, checks)
    db.write_metadata(conn, s_stage, {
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
    failed = [c["check_id"] for c in checks if not c["passed"]]
    for c in checks:
        log(f"  {'OK  ' if c['passed'] else 'FAIL'} {c['check_id']}: {c['actual'] if not c['check_id'].startswith('SCEN') else ''}")
    if valid:
        db.swap(conn, s_stage, s_prod)
        log(f"Витрины дашборда: {cfg_orig['db']['mart_schema']} из {s_prod}")
        marts.build(conn, cfg_orig, log=log)
        log(f"Готово: схема {s_prod} обновлена, все {len(checks)} проверок пройдены, {time.time() - t0:.0f} с")
        return 0
    log(f"ОШИБКА: не пройдены {failed}. Рабочая схема {s_prod} не изменена, данные в {s_stage} помечены невалидными")
    return 1


if __name__ == "__main__":
    sys.exit(main())
