#!/usr/bin/env python3
"""Живая интеграционная проверка загрузчика retail_small на ClickHouse (issue #8, блок 2).

Запускается на временной ВМ A2 рецептом e2e/stand/a2/recipes/lab.sh (функция check) под
venv с clickhouse-driver; на машине разработки не запускается (Docker и скачивания пакетов —
только на ВМ стенда). Детали приёмки — e2e/tests/lab/b1_case/test_b1_live.py.

Сценарий:
1. Контейнер ClickHouse (TZ=UTC, одноразовый пароль, loopback-порт ВМ).
2. Генерация датасетов: seed 1 дважды (s1a, s1b) и seed 2 (s2) — generator.py.
3. Замены одним lab/gen/loader.py в ОДНУ базу: seed1 → seed2 → seed2 (повтор) → seed1 (возврат).
4. После каждой загрузки — фактические SELECT count() (loader сверяет с manifest; здесь повторно)
   и отпечаток содержимого каждой таблицы: SELECT * по порядку ключа грейна, sha256 строк в
   контрактном строковом виде — против отпечатка, вычисленного из CSV через schema.read_row.
   Так доказывается отсутствие строк прошлого набора и совпадение типов, а не только счётчиков.
5. Метрики: независимая SQL-реализация контракта по raw (выручка строки в копейках целочисленно,
   связанный/разорванный возврат по правилу «Возвраты и срезы» case.md) против
   metrics.compute_metrics по CSV — на seed1 и seed2: gross_revenue, refunds, net_revenue,
   completed_orders, aov, cogs, gross_profit, gross_margin, ad_spend, roas, payments_sum_check.

Итог — строка «B1 LIVE OK» (код 0, все проверки зелёные) или «B1 LIVE FAIL: …» (код 1).
Контейнер и рабочий каталог удаляются при любом исходе; пароль ClickHouse не печатается.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

GEN = Path(__file__).resolve().parent
sys.path.insert(0, str(GEN))

import generator  # noqa: E402
import loader  # noqa: E402
import metrics  # noqa: E402
import schema  # noqa: E402
import verify  # noqa: E402
from schema import ORDER_BY, TABLES, csv_name  # noqa: E402

CONTAINER = "b1-live-clickhouse"
PORT = 4918  # loopback-порт ВМ
IMAGE = "clickhouse/clickhouse-server:24.8"  # строку находит pull-шаг стенда (remote/images.py)
DB = "retail"
SEED_MAIN, SEED_OTHER = 1, 2

METRIC_KEYS = ("gross_revenue", "refunds", "net_revenue", "completed_orders", "aov", "cogs",
               "gross_profit", "gross_margin", "ad_spend", "roas", "payments_sum_check")
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"[{'OK' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def docker() -> list[str]:
    for pre in ([], ["sudo"]):
        try:
            r = subprocess.run([*pre, "docker", "info", "--format", "ok"],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                return [*pre, "docker"]
        except (OSError, subprocess.TimeoutExpired):
            continue
    raise RuntimeError("docker недоступен (ни напрямую, ни через sudo)")


def start_clickhouse(dk: list[str]) -> str:
    subprocess.run([*dk, "rm", "-f", CONTAINER], capture_output=True)  # остаток сорванного круга
    pw = secrets.token_urlsafe(24)
    subprocess.run([*dk, "run", "-d", "--name", CONTAINER, "-p", f"127.0.0.1:{PORT}:9000",
                    "-e", "TZ=UTC", "-e", "CLICKHOUSE_DB=" + DB, "-e", f"CLICKHOUSE_PASSWORD={pw}", IMAGE],
                   capture_output=True, text=True, timeout=1200, check=True)
    return pw

def wait_clickhouse(dsn: str):
    """Ждём готовности сервера и базы (её создаёт entrypoint контейнера, CLICKHOUSE_DB):
    при старте возможны сброс соединения и отказ, пока база не создана, — повторяем всё
    в пределах 180 с; устойчивая ошибка (например, неверный пароль) исчерпает срок ожидания."""
    deadline = time.monotonic() + 180
    last = None
    while True:
        try:
            client = loader.connect(dsn)
            client.execute("SELECT 1")
            return client
        except Exception as e:
            last = e
            if time.monotonic() > deadline:
                raise RuntimeError(f"ClickHouse не ответил за 180 с: {type(last).__name__}: {last}") from last
            time.sleep(3)


def generate(work: Path) -> dict[str, Path]:
    out = {}
    for key, seed in (("s1a", SEED_MAIN), ("s1b", SEED_MAIN), ("s2", SEED_OTHER)):
        t = time.monotonic()
        manifest = generator.write_dataset(generator.generate(seed), work / key, seed)
        rows = sum(t["rows"] for t in manifest["tables"].values())
        print(f"  генерация {key}: seed={seed}, строк={rows}, {time.monotonic() - t:.1f} с")
        out[key] = work / key
    return out


def dir_digest(d: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(d.iterdir())}


def _hash_rows(rows) -> tuple[int, str]:
    h = hashlib.sha256()
    for row in rows:
        h.update((";".join(norm(v) for v in row) + "\n").encode("utf-8"))
    return len(rows), h.hexdigest()


def norm(v) -> str:
    """Значение из БД или schema.read_row → строка контрактного вида (для отпечатка)."""
    if v is None:
        return ""
    if isinstance(v, datetime):
        if v.tzinfo is not None:  # driver возвращает наивное время при TZ=UTC; на всякий случай
            v = v.astimezone(timezone.utc).replace(tzinfo=None)
        return v.strftime(schema.TS_FORMAT)
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        # деньги контракта — 2 знака: driver может вернуть Decimal без хвостового нуля
        # («123.4» из «123.40»), отпечаток — по контрактному виду
        return f"{v.quantize(Decimal('0.01')):f}"
    return str(v)


def db_state(client, name: str, order: str) -> tuple[int, str]:
    rows = client.execute(f"SELECT * FROM {DB}.{name}")
    if order == "SET":
        rows = sorted(rows, key=lambda r: tuple(norm(v) for v in r))
    else:
        rows = client.execute(f"SELECT * FROM {DB}.{name} ORDER BY {order}")
    return _hash_rows(rows)


def csv_state(dataset: Path, name: str, order: str) -> tuple[int, str]:
    with open(dataset / csv_name(name), newline="", encoding="utf-8") as f:
        rows = [schema.read_row(name, r) for r in csv.reader(f)]
    if order == "SET":  # порядок строк в CSV не задан контрактом — сравнение как мультимножество
        rows = sorted(rows, key=lambda r: tuple(norm(v) for v in r))
    return _hash_rows(rows)


def assert_state(client, dataset: Path, label: str) -> None:
    """В базе ровно содержимое dataset: счётчики manifest и отпечатки из CSV."""
    manifest = verify.load_manifest(dataset)
    counts = []
    for name in TABLES:
        # raw_ad_spend: порядок строк CSV не совпадает с сортировкой MergeTree
        # (генератор идёт по каналам, ORDER BY — (день, канал, кампания)); порядок
        # строк контрактом не задан, содержимое сравниваем как мультимножество
        order = "SET" if name == "raw_ad_spend" else ORDER_BY[name]
        n_db, fp_db = db_state(client, name, order)
        n_csv, fp_csv = csv_state(dataset, name, order)
        want = manifest["tables"][name]["rows"]
        counts.append(f"{name}={n_db}")
        check(f"{label}: {name}: строк {n_db} (manifest {want}, CSV {n_csv}), отпечаток = CSV",
              n_db == n_csv == want and fp_db == fp_csv,
              "" if n_db == n_csv == want and fp_db == fp_csv else f"db={fp_db[:12]} csv={fp_csv[:12]}")
    print("  счётчики: " + " ".join(counts))


def load(client, dataset: Path, label: str) -> None:
    t = time.monotonic()
    summary = loader.load_dataset(client, dataset, DB)
    total = sum(summary["counts"].values())
    print(f"  загрузка {label}: seed={summary['manifest']['seed']}, строк={total}, "
          f"{time.monotonic() - t:.1f} с")


def sql_metrics(client, first: str, last: str) -> dict:
    """Контракт case.md независимо от metrics.py: чистый SQL по raw."""
    q = lambda sql: client.execute(sql)[0][0]
    qd = lambda v: v if v is not None else Decimal(0)  # sum по пустому набору — NULL
    completed_ids = (f"SELECT order_id FROM {DB}.raw_order WHERE status = 'completed' "
                     f"AND toDate(ordered_at) BETWEEN '{first}' AND '{last}'")
    in_period = f"BETWEEN '{first}' AND '{last}'"
    # выручка строки в копейках: цена в сотых × qty × (100 − скидка), HALF_UP = (V + 50) // 100
    gross_cents = q(f"SELECT sum(intDiv(toInt64(unit_price * 100) * qty * (100 - discount_pct) + 50, 100)) "
                    f"FROM {DB}.raw_order_item WHERE order_id IN ({completed_ids})")
    completed = q(f"SELECT count() FROM {DB}.raw_order WHERE status = 'completed' "
                  f"AND toDate(ordered_at) {in_period}")
    cogs = qd(q(f"SELECT sum(toDecimal128(p.unit_cost, 2) * i.qty) FROM {DB}.raw_order_item i "
                f"JOIN {DB}.raw_product p ON i.product_id = p.product_id "
                f"WHERE i.order_id IN ({completed_ids})"))
    refunds = (
        qd(q(f"SELECT sum(amount) FROM {DB}.raw_refund WHERE order_id IS NOT NULL AND order_id IN "
             f"(SELECT order_id FROM {DB}.raw_order WHERE toDate(ordered_at) {in_period})"))
        + qd(q(f"SELECT sum(amount) FROM {DB}.raw_refund WHERE order_id IS NULL "
               f"AND toDate(refunded_at) {in_period}"))
    )
    ad = qd(q(f"SELECT sum(cost) FROM {DB}.raw_ad_spend WHERE spent_at {in_period}"))
    payments = qd(q(f"SELECT sum(amount) FROM {DB}.raw_payment"))

    def _round(v: Decimal, scale: Decimal) -> Decimal:
        return v.quantize(scale, rounding=ROUND_HALF_UP)

    gross = Decimal(int(gross_cents)) / 100
    net = gross - refunds
    return {
        "gross_revenue": gross,
        "refunds": refunds,
        "net_revenue": net,
        "completed_orders": int(completed),
        "aov": _round(net / completed, metrics.CENT) if completed else None,
        "cogs": cogs,
        "gross_profit": net - cogs,
        "gross_margin": (net - cogs) / net if net != 0 else None,
        "ad_spend": ad,
        "roas": _round(net / ad, metrics.SCALE4) if ad != 0 else None,
        "payments_sum_check": payments,
    }


def reference_metrics(dataset: Path, first: str, last: str) -> dict:
    tables = {}
    for name in TABLES:
        with open(dataset / csv_name(name), newline="", encoding="utf-8") as f:
            tables[name] = list(csv.reader(f))
    return metrics.compute_metrics(tables, first, last)


def compare_metrics(client, dataset: Path, first: str, last: str) -> None:
    seed = verify.load_manifest(dataset)["seed"]
    sql = sql_metrics(client, first, last)
    ref = reference_metrics(dataset, first, last)
    for key in METRIC_KEYS:
        ok = sql[key] == ref[key]
        check(f"метрики seed {seed}: {key}", ok, "" if ok else f"sql={sql[key]} ref={ref[key]}")
    print(f"  seed {seed}: net_revenue={ref['net_revenue']}, completed={ref['completed_orders']}, "
          f"aov={ref['aov']}, roas={ref['roas']}, ad_spend={ref['ad_spend']}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Живой прогон retail_small → ClickHouse (ВМ A2)")
    ap.add_argument("--work", type=Path, default=None,
                    help="рабочий каталог (по умолчанию временный, удаляется на выходе)")
    args = ap.parse_args()
    t0 = time.monotonic()
    work = args.work if args.work else Path(tempfile.mkdtemp(prefix="b1-live-"))
    work.mkdir(parents=True, exist_ok=True)
    dk = None
    try:
        import clickhouse_driver  # пакет есть только в venv ВМ; локально — явная ошибка
        dk = docker()
        print(f"образ {IMAGE}, контейнер {CONTAINER}, порт 127.0.0.1:{PORT}, база {DB}")
        pw = start_clickhouse(dk)
        client = wait_clickhouse(f"clickhouse://default:{pw}@127.0.0.1:{PORT}/{DB}")
        print(f"clickhouse-server {client.execute('SELECT version()')[0][0]}, "
              f"clickhouse-driver {clickhouse_driver.__version__}")
        ds = generate(work)
        check("replay seed1 побайтово (s1a == s1b)", dir_digest(ds["s1a"]) == dir_digest(ds["s1b"]))
        check("seed2 отличается от seed1", dir_digest(ds["s2"]) != dir_digest(ds["s1a"]))
        first, last = generator.FIRST_DAY.isoformat(), generator.LAST_DAY.isoformat()
        plan = (("seed1", "s1a", True), ("seed2", "s2", True),
                ("seed2 повтор", "s2", False), ("seed1 возврат", "s1a", False))
        for label, key, with_metrics in plan:
            load(client, ds[key], label)
            assert_state(client, ds[key], label)
            if with_metrics:
                compare_metrics(client, ds[key], first, last)
    except Exception as e:
        FAILED.append(f"{type(e).__name__}: {e}")
        if dk:
            try:
                logs = subprocess.run([*dk, "logs", "--tail", "40", CONTAINER],
                                      capture_output=True, text=True, timeout=30)
                print("— хвост логов контейнера —")
                print((logs.stdout + logs.stderr)[-2000:])
            except Exception:
                pass
    finally:
        if dk:
            subprocess.run([*dk, "rm", "-f", CONTAINER], capture_output=True)
        if args.work is None:
            shutil.rmtree(work, ignore_errors=True)
    if FAILED:
        print(f"B1 LIVE FAIL: проверок не прошло {len(FAILED)}: " + "; ".join(FAILED[:10]))
        return 1
    print(f"B1 LIVE OK за {time.monotonic() - t0:.0f} с")
    return 0


if __name__ == "__main__":
    sys.exit(main())
