"""Загрузчик датасета retail_small в ClickHouse: полная идемпотентная замена raw.

Порядок: manifest → sha256/строки CSV → открытые проверки → CREATE TABLE →
ALTER DELETE старых строк → INSERT из CSV → сверка счётчиков. Разрушающая
замена начинается только после того, как все проверки прошли; при отказе на
любом шаге — ненулевой код выхода и явная ошибка без «тихой» частичной
загрузки. Живой ClickHouse не проверялся (блок B2); клиент — clickhouse-driver
(DB API-подобный execute), данные передаются параметрами.
"""

import argparse
import csv
import re
import sys
from pathlib import Path

import verify
from schema import DDL, TABLES, csv_name


def connect(dsn: str):
    """Подключение по DSN вида clickhouse://user:pass@host:9000/db.

    clickhouse-driver нужен только для живого запуска (проверяется в B2 на
    стенде A2); без БД модуль импортируется и тестируется локально.
    """
    try:
        from clickhouse_driver import Client
    except ImportError as e:
        raise RuntimeError(
            "нет пакета clickhouse-driver; живая загрузка выполняется на стенде A2 (блок B2)"
        ) from e
    from urllib.parse import unquote, urlparse

    u = urlparse(dsn)
    if u.scheme != "clickhouse":
        raise ValueError("ожидается DSN clickhouse://user:pass@host:9000/db")
    return Client(
        host=u.hostname,
        port=u.port or 9000,
        user=unquote(u.username or "default"),
        password=unquote(u.password or ""),
        database=u.path.lstrip("/") or "default",
    )


def _quote_ident(name: str) -> str:
    """Допускает только [A-Za-z_][A-Za-z0-9_]* — защита инъекций в DDL."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"недопустимый идентификатор: {name!r}")
    return name


def load_dataset(client, dataset_dir: Path, db: str) -> dict:
    """Полная замена набора в базе db; возвращает сводку (manifest, счётчики)."""
    db = _quote_ident(db)
    manifest = verify.load_manifest(dataset_dir)
    verify.verify_files(dataset_dir, manifest)
    problems = verify.preflight_checks(dataset_dir, manifest)
    if problems:
        raise ValueError("проверки датасета не прошли:\n- " + "\n- ".join(problems))

    client.execute(f"CREATE DATABASE IF NOT EXISTS {db}")
    for name in TABLES:  # порядок и состав — только из schema.TABLES
        client.execute(DDL[name].format(db=db, t=_quote_ident(name)))

    # Разрушающая замена: сначала мутируем старые строки, потом пишем новые.
    for name in TABLES:
        client.execute(f"ALTER TABLE {db}.{name} DELETE WHERE 1")

    counts = _insert_tables(client, db, dataset_dir)

    for name in TABLES:
        expected = manifest["tables"][name]["rows"]
        got = counts[name]
        if got != expected:
            raise RuntimeError(
                f"{name}: после загрузки {got} строк, в manifest {expected}; "
                "raw в состоянии частичной замены — устраните причину и перезапустите загрузку"
            )
    return {"manifest": manifest, "counts": counts}


def _insert_tables(client, db: str, dataset_dir: Path) -> dict:
    """Построчная параметризованная загрузка CSV (данные недоверенные)."""
    counts = {}
    for name in TABLES:
        with open(dataset_dir / csv_name(name), newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        if rows:
            client.execute(
                f"INSERT INTO {db}.{name} ({', '.join(TABLES[name])}) VALUES",
                rows,
            )
        counts[name] = len(rows)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="Загрузка retail_small в ClickHouse")
    parser.add_argument("--dsn", required=True, help="clickhouse://user:pass@host:9000/db")
    parser.add_argument("--dataset", type=Path, required=True, help="каталог датасета (вне git)")
    parser.add_argument("--db", default="retail", help="база ClickHouse (по умолчанию retail)")
    args = parser.parse_args()
    client = connect(args.dsn)
    summary = load_dataset(client, args.dataset, args.db)
    m = summary["manifest"]
    total = sum(summary["counts"].values())
    print(f"загружено: база {args.db}, seed {m['seed']}, "
          f"генератор {m['generator_version']}, строк {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
