"""Загрузчик датасета retail_small в ClickHouse: полная идемпотентная замена raw.

Порядок: manifest → sha256/строки CSV → открытые проверки → CREATE TABLE →
TRUNCATE + проверка пустости → INSERT с типизацией по schema.parse_column →
сверка фактических счётчиков ClickHouse после записи. TRUNCATE в ClickHouse
синхронный, в отличие от асинхронной мутации ALTER … DELETE. Разрушение
начинается только после того, как все проверки прошли; при отказе на любом
шаге — явная ошибка. Живой ClickHouse не проверялся (блок B2); клиент —
clickhouse-driver (execute), данные передаются типизированными параметрами.
"""

import argparse
import csv
import re
import sys
from pathlib import Path

import verify
from schema import COLUMN_TYPES, DDL, TABLES, csv_name, parse_column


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
    return _load_verified(client, db, dataset_dir, manifest)


def _load_verified(client, db: str, dataset_dir: Path, manifest: dict) -> dict:
    """CREATE + TRUNCATE + INSERT + сверка; вызывается после проверок датасета."""
    client.execute(f"CREATE DATABASE IF NOT EXISTS {db}")
    for name in TABLES:  # порядок и состав — только из schema.TABLES
        client.execute(DDL[name].format(db=db, t=_quote_ident(name)))

    # Разрушающая замена: TRUNCATE в ClickHouse синхронный — после него таблица
    # гарантированно пуста, в отличие от асинхронной мутации ALTER DELETE.
    # Опустошение каждой таблицы перепроверяется SELECT count() непосредственно
    # перед записью: остатки первого набора исключены. INSERT идёт по порядку
    # TABLES (сначала справочники), поэтому проверка пустости всегда опережает
    # запись той же таблицы.
    for name in TABLES:
        client.execute(f"TRUNCATE TABLE {db}.{_quote_ident(name)}")
    for name in TABLES:
        before = client.execute(f"SELECT count() FROM {db}.{_quote_ident(name)}")[0][0]
        if before != 0:
            raise RuntimeError(
                f"{name}: перед записью в таблице {before} строк вместо 0; "
                "замена не начата — устраните причину и перезапустите загрузку"
            )
        _insert_one(client, db, name, dataset_dir)

    # Сверка с manifest — по фактическим счётчикам ClickHouse (SELECT count()),
    # а не по числу строк CSV: часть вставок могла не дойти до БД.
    counts = {}
    for name in TABLES:
        got = client.execute(f"SELECT count() FROM {db}.{_quote_ident(name)}")[0][0]
        expected = manifest["tables"][name]["rows"]
        if got != expected:
            raise RuntimeError(
                f"{name}: после загрузки в таблице {got} строк, в manifest {expected}; "
                "raw в состоянии частичной замены — устраните причину и перезапустите загрузку"
            )
        counts[name] = got
    return {"manifest": manifest, "counts": counts}


def _insert_one(client, db: str, name: str, dataset_dir: Path) -> int:
    """Загрузка одной таблицы: строки разбираются по типам schema.parse_column.

    Значения проходят проверку типов до INSERT (данные недоверенные): ошибка
    формата прерывает загрузку до отправки таблицы в БД.
    """
    types = [t for _col, t in COLUMN_TYPES[name]]
    with open(dataset_dir / csv_name(name), newline="", encoding="utf-8") as f:
        typed = [
            [parse_column(t, v) for t, v in zip(types, row)]
            for row in csv.reader(f)
        ]
    if typed:
        client.execute(
            f"INSERT INTO {db}.{_quote_ident(name)} ({', '.join(TABLES[name])}) VALUES",
            typed,
        )
    return len(typed)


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
