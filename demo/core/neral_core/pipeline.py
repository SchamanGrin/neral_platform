"""Конвейер сборки сценария: всё собирается и проверяется на staging, затем одна атомарная подмена raw + mart.

build: dashboard.yaml → generate (или --reuse-raw: рабочий raw без перегенерации) → витрины (scenario.yaml → marts,
       затем hooks.build_marts) → cfg_dashboard → функции (scenario.yaml → functions, затем hooks.install_functions)
       → export (staging) → проверки платформы, виджетов и сценария → подмена (или отказ; рабочая версия не тронута)
       → функции заново в рабочей схеме → реестр.
SQL-файлы сценария исполняет ядро с подстановкой {mart} и {raw} — именами схем из ctx.
verify: те же проверки (кроме проверок модели из generate) по рабочим схемам.
"""
from __future__ import annotations

import importlib
import json
import os
import shutil
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import admin, api, checks as chk, dashboard, db, interfaces, widgets
from .checks import CheckResult
from .scenario import REPO, Scenario

GEO_ROOT = Path(os.environ.get("NERAL_GEO_DIR", REPO / "web" / "data" / "geo"))

REPORT_DDL = """
CREATE TABLE {mart}.validation_report (
    check_id   text PRIMARY KEY,
    check_name text NOT NULL,
    level      text NOT NULL CHECK (level IN ('platform', 'widget', 'scenario')),
    expected   text,
    actual     text,
    passed     boolean NOT NULL,
    details    text
);
"""


def log(msg: str):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


@dataclass
class Ctx:
    scenario: Scenario
    cfg: dict
    conn: object
    raw: str
    mart: str
    geo_dir: Path
    dashboard: dict | None = None
    seed: int | None = None
    log: object = field(default=log)


def hooks(s: Scenario):
    return importlib.import_module(f"{s.module}.hooks")


def run_sql_part(ctx: Ctx, part: str):
    for f in ctx.scenario.sql_files(part):
        db.run_sql(ctx.conn, f, mart=ctx.mart, raw=ctx.raw)


def build_marts(ctx: Ctx, h):
    run_sql_part(ctx, "marts")
    if hasattr(h, "build_marts"):  # наполнение из Python (конфиг, пороги), если сценарию нужно
        h.build_marts(ctx)


def install_functions(ctx: Ctx, h):
    """Функции витрины. Тело plpgsql хранит имена схем текстом — после подмены ставятся заново в рабочей схеме."""
    run_sql_part(ctx, "functions")
    if hasattr(h, "install_functions"):
        h.install_functions(ctx)


def manifest_check(s: Scenario) -> CheckResult:
    name = "scenario.yaml: SQL-части на месте, объявление api без ошибок"
    errs = api.spec(s.manifest)[1]
    for part in ("marts", "functions"):
        try:
            s.sql_files(part)
        except FileNotFoundError as e:
            errs.append(str(e))
    return CheckResult("P_manifest", name, "platform", not errs, "без ошибок", f"{len(errs)} ошибок" if errs else "ок",
                       "; ".join(errs) or None)


def geo_dirs(s: Scenario) -> tuple[Path, Path]:
    return GEO_ROOT / s.id, GEO_ROOT / f".{s.id}.staging"


# ---------------------------------------------------------------- проверки

def platform_checks(ctx: Ctx) -> list[CheckResult]:
    """Функции api сценария на месте; интерфейсы, нужные виджетам сценария, реализованы; контракты используемых
    виджетов выполнены."""
    used = widgets.used(ctx.dashboard)
    out = [interfaces.CATALOG[i](ctx.conn, ctx.mart, ctx.dashboard, ctx.geo_dir) for i in widgets.interfaces(ctx.dashboard)]
    if all(r.passed for r in out):  # контракт виджета имеет смысл, только если интерфейсы на месте
        for t, views in used.items():
            out += widgets.CATALOG[t][1](ctx.conn, ctx.mart, ctx.dashboard, ctx.geo_dir, views)
    return api.check_functions(ctx.conn, ctx.mart, api.spec(ctx.scenario.manifest)[0]) + out


def all_checks(ctx: Ctx, h) -> list[CheckResult]:
    out = platform_checks(ctx)
    out += chk.run_declared(ctx.conn, {"raw": ctx.raw, "mart": ctx.mart}, ctx.scenario.manifest.get("checks") or [])
    if hasattr(h, "checks"):
        out += h.checks(ctx)
    return out


def report(results: list[CheckResult], log=log):
    for level in ("platform", "widget", "scenario"):
        rs = [r for r in results if r.level == level]
        if rs:
            log(f"  {level}: {sum(r.passed for r in rs)}/{len(rs)}")
        for r in rs:
            if not r.passed:
                log(f"    FAIL {r.check_id}: {r.check_name} — {r.details or r.actual}")


def write_report(conn, mart: str, results: list[CheckResult]):
    with conn.cursor() as cur:
        cur.execute(f"DROP TABLE IF EXISTS {mart}.validation_report")
        cur.execute(REPORT_DDL.format(mart=mart))
        for r in results:
            d = r.row()
            cur.execute(f"INSERT INTO {mart}.validation_report VALUES (%s,%s,%s,%s,%s,%s,%s) "
                        f"ON CONFLICT (check_id) DO NOTHING",
                        (d["check_id"], d["check_name"], d["level"], d["expected"], d["actual"], d["passed"],
                         d["details"]))


# ---------------------------------------------------------------- реестр

def register(conn, s: Scenario, status: str, results: list[CheckResult] | None = None, seed=None, built=False):
    admin.ensure_platform(conn)
    failed = [r.check_id for r in results or [] if not r.passed]
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO platform.scenario (id, slug, title, version, status, attempt_at, seed, checks_total,
                                              checks_failed, failed)
               VALUES (%(id)s, %(slug)s, %(title)s, %(version)s, %(status)s, now(), %(seed)s, %(total)s, %(nf)s,
                       %(failed)s::jsonb)
               ON CONFLICT (id) DO UPDATE SET slug = EXCLUDED.slug, title = EXCLUDED.title,
                   version = EXCLUDED.version, status = EXCLUDED.status, attempt_at = EXCLUDED.attempt_at,
                   seed = coalesce(EXCLUDED.seed, platform.scenario.seed),
                   checks_total = coalesce(EXCLUDED.checks_total, platform.scenario.checks_total),
                   checks_failed = coalesce(EXCLUDED.checks_failed, platform.scenario.checks_failed),
                   failed = coalesce(EXCLUDED.failed, platform.scenario.failed)""",
            {"id": s.id, "slug": s.slug, "title": s.title, "version": s.version, "status": status, "seed": seed,
             "total": len(results) if results is not None else None,
             "nf": len(failed) if results is not None else None,
             "failed": json.dumps(failed) if results is not None else None})
        if built:
            cur.execute("""UPDATE platform.scenario SET built_at = now(),
                               raw_bytes = (SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c
                                            WHERE c.relnamespace = %s::regnamespace),
                               mart_bytes = (SELECT sum(pg_total_relation_size(c.oid)) FROM pg_class c
                                             WHERE c.relnamespace = %s::regnamespace)
                           WHERE id = %s""", (s.schemas["schema"], s.schemas["mart_schema"], s.id))


def lock(conn, s: Scenario):
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext('neral:' || %s))", (s.id,))
        if not cur.fetchone()[0]:
            raise RuntimeError(f"Сборка сценария {s.id} уже идёт в другом процессе")


# ---------------------------------------------------------------- build / verify

def build(s: Scenario, seed: int | None = None, reuse_raw: bool = False) -> int:
    """reuse_raw — витрины, файлы виджетов и проверки поверх рабочего raw (правки витрин, конфига, проверок):
    генерации нет, подменяется только mart."""
    t0 = time.time()
    sch = s.schemas
    geo_live, geo_stage = geo_dirs(s)
    dash, dres = dashboard.load(s.dir, s.id)
    mres = manifest_check(s)
    conn = db.connect()
    lock(conn, s)
    if dash is None or not mres.passed:  # до 8-минутной генерации: конфиг с ошибкой не соберётся
        bad = [r for r in (dres, mres) if not r.passed]
        for r in bad:
            log(f"ОШИБКА: {r.check_name}: {r.details}")
        register(conn, s, "failed", bad, seed)
        return 1
    register(conn, s, "building", seed=seed)
    h = hooks(s)
    with conn.cursor() as cur:
        if reuse_raw:
            cur.execute("SELECT to_regnamespace(%s) IS NOT NULL", (sch["schema"],))
            if not cur.fetchone()[0]:
                log(f"ОШИБКА: --reuse-raw: нет рабочей схемы {sch['schema']}, нужна полная сборка")
                return 1
        else:
            cur.execute(f"DROP SCHEMA IF EXISTS {sch['staging_schema']} CASCADE")
        cur.execute(f"DROP SCHEMA IF EXISTS {sch['mart_staging_schema']} CASCADE")
    shutil.rmtree(geo_stage, ignore_errors=True)
    raw = sch["schema"] if reuse_raw else sch["staging_schema"]
    ctx = Ctx(s, s.config(), conn, raw, sch["mart_staging_schema"], geo_stage, dash, seed)
    results = [dres, mres]
    try:
        if reuse_raw:
            log(f"{s.id}: --reuse-raw — сырые данные из рабочей {raw}, генерации нет")
        else:
            log(f"{s.id}: генерация в {ctx.raw}")
            results += h.generate(ctx)
        if all(r.passed for r in results):
            log(f"{s.id}: витрины в {ctx.mart}")
            build_marts(ctx, h)
            dashboard.write(conn, ctx.mart, dash)
            api.write(conn, ctx.mart, api.spec(s.manifest)[0])
            install_functions(ctx, h)
            if hasattr(h, "export"):
                log(f"{s.id}: файлы виджетов в {geo_stage}")
                h.export(ctx)
            log(f"{s.id}: проверки на staging")
            results += all_checks(ctx, h)
            write_report(conn, ctx.mart, results)
    except Exception:
        traceback.print_exc()
        results.append(CheckResult("P_build", "Сборка завершилась без исключений", "platform", False, "", "исключение",
                                   traceback.format_exc(limit=3)))
    report(results)
    failed = [r for r in results if not r.passed]
    if failed:
        register(conn, s, "failed", results, seed)
        log(f"ОШИБКА: {s.id}: не пройдено {len(failed)} из {len(results)} проверок. Рабочие схемы "
            f"{sch['schema']}, {sch['mart_schema']} не изменены; staging оставлен для разбора")
        return 1
    live = Ctx(s, s.config(), conn, sch["schema"], sch["mart_schema"], geo_live, dash, seed)
    with conn.transaction():
        if not reuse_raw:
            db.swap(conn, sch["staging_schema"], sch["schema"])
        db.swap(conn, sch["mart_staging_schema"], sch["mart_schema"])
        install_functions(live, h)
    if geo_stage.exists():
        old = GEO_ROOT / f".{s.id}.old"
        shutil.rmtree(old, ignore_errors=True)
        if geo_live.exists():
            geo_live.rename(old)
        geo_stage.rename(geo_live)
        shutil.rmtree(old, ignore_errors=True)
    register(conn, s, "ready", results, seed, built=True)
    admin.grant(conn, s, log=log)
    files = f", {geo_live}" if geo_live.exists() else ""
    log(f"Готово: {s.id} подменён ({sch['schema']}, {sch['mart_schema']}{files}), "
        f"все {len(results)} проверок пройдены, {time.time() - t0:.0f} с")
    return 0


def verify(s: Scenario) -> int:
    """Проверки по рабочим схемам. Ничего не пишет."""
    dash, dres = dashboard.load(s.dir, s.id)
    results = [dres]
    if dash is not None:
        conn = db.connect()
        sch = s.schemas
        ctx = Ctx(s, s.config(), conn, sch["schema"], sch["mart_schema"], geo_dirs(s)[0], dash)
        results += all_checks(ctx, hooks(s))
    report(results)
    failed = [r for r in results if not r.passed]
    log(f"{s.id}: {len(results) - len(failed)}/{len(results)} проверок пройдено")
    return 1 if failed else 0
