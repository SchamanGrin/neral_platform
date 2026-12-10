"""Загрузчик подготовленного набора в ClickHouse: полная идемпотентная замена raw.

Набор выбирается по manifest: `case` = retail_small (lab/gen/schema.py) или
larch_valley (lab/gen/larch_valley.py) — см. contract_for. Для retail поведение
прежнее: контракт по умолчанию, база retail, те же шаги.

Порядок: manifest → sha256/строки CSV → открытые проверки → CREATE TABLE →
сверка существующей схемы (DESCRIBE TABLE) → TRUNCATE + проверка пустости →
INSERT с типизацией по contract.read_row → сверка фактических счётчиков
ClickHouse после записи. TRUNCATE в ClickHouse
синхронный, в отличие от асинхронной мутации ALTER … DELETE. Разрушение
начинается только после того, как все проверки прошли; при отказе на любом
шаге — явная ошибка. Проверен на живом ClickHouse (временная ВМ стенда A2, 2026-12-03);
после этого код не менялся. Клиент — clickhouse-driver (execute), данные передаются
типизированными параметрами.
"""

import argparse
import csv
import re
import sys
from pathlib import Path

import larch_valley
import schema
import verify

# Явный выбор контракта по имени набора из manifest. Общей регистрации датасетов нет:
# наборы Lab подключаются поимённо, каждый со своим контрактом raw.
CONTRACTS = {
    schema.CASE: schema,
    larch_valley.CASE: larch_valley,
}


def contract_for(case: str):
    """Модуль контракта набора (TABLES, COLUMN_TYPES, DDL, GRAIN, read_row) по manifest.case."""
    try:
        return CONTRACTS[case]
    except KeyError:
        raise ValueError(
            f"неизвестный набор {case!r}: загрузчик знает {', '.join(sorted(CONTRACTS))}"
        ) from None


def connect(dsn: str):
    """Подключение по DSN вида clickhouse://user:pass@host:9000/db.

    clickhouse-driver нужен только для живого запуска (живая проверка была на стенде A2;
    новая облачная проверка — только отдельным согласованным запуском); без БД модуль
    импортируется и тестируется локально.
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
    """Полная замена набора в базе db; возвращает сводку (manifest, счётчики).

    Контракт raw берётся из manifest.case: подменять имя набора в manifest нельзя —
    таблицы, типы и грейн проверяются по контракту именно этого набора.
    """
    db = _quote_ident(db)
    manifest = verify.load_manifest(dataset_dir)  # только структура manifest
    contract = contract_for(manifest["case"])
    verify.verify_files(dataset_dir, manifest, contract)
    problems = verify.preflight_checks(dataset_dir, manifest, contract)
    if problems:
        raise ValueError("проверки датасета не прошли:\n- " + "\n- ".join(problems))
    return _load_verified(client, db, dataset_dir, manifest, contract)


def _load_verified(client, db: str, dataset_dir: Path, manifest: dict, contract) -> dict:
    """CREATE + сверка существующей схемы + TRUNCATE + INSERT + сверка;
    вызывается после проверок датасета.

    Существующая таблица с другой схемой (тот же сервис, другой контракт)
    опаснее отсутствующей: CREATE IF NOT EXISTS её не трогает, а замена
    после TRUNCATE упала бы на INSERT и оставила бы базу обнуленной.
    Поэтому перед разрушением реальная схема сверяется с контрактом по
    DESCRIBE TABLE; при несовпадении — отказ до любого TRUNCATE.
    """
    client.execute(f"CREATE DATABASE IF NOT EXISTS {db}")
    for name in contract.TABLES:  # порядок и состав — только из контракта набора
        client.execute(contract.DDL[name].format(db=db, t=_quote_ident(name)))
    _check_existing_schema(client, db, contract)

    # Разрушающая замена: TRUNCATE в ClickHouse синхронный — после него таблица
    # гарантированно пуста, в отличие от асинхронной мутации ALTER DELETE.
    # Опустошение каждой таблицы перепроверяется SELECT count() непосредственно
    # перед записью: остатки первого набора исключены. INSERT идёт по порядку
    # контракта (сначала справочники), поэтому проверка пустости всегда опережает
    # запись той же таблицы.
    for name in contract.TABLES:
        client.execute(f"TRUNCATE TABLE {db}.{_quote_ident(name)}")
    for name in contract.TABLES:
        before = client.execute(f"SELECT count() FROM {db}.{_quote_ident(name)}")[0][0]
        if before != 0:
            raise RuntimeError(
                f"{name}: перед записью в таблице {before} строк вместо 0; "
                "замена не начата — устраните причину и перезапустите загрузку"
            )
        _insert_one(client, db, name, dataset_dir, contract)

    # Сверка с manifest — по фактическим счётчикам ClickHouse (SELECT count()),
    # а не по числу строк CSV: часть вставок могла не дойти до БД.
    counts = {}
    for name in contract.TABLES:
        got = client.execute(f"SELECT count() FROM {db}.{_quote_ident(name)}")[0][0]
        expected = manifest["tables"][name]["rows"]
        if got != expected:
            raise RuntimeError(
                f"{name}: после загрузки в таблице {got} строк, в manifest {expected}; "
                "raw в состоянии частичной замены — устраните причину и перезапустите загрузку"
            )
        counts[name] = got
    return {"manifest": manifest, "counts": counts}


def _check_existing_schema(client, db: str, contract) -> None:
    """Сверка реально существующих таблиц с контрактом до любого TRUNCATE.

    Для каждой таблицы: DESCRIBE TABLE (если таблица есть) должен дать ровно
    колонки contract.COLUMN_TYPES по порядку. CREATE IF NOT EXISTS молча сохраняет
    старую схему, поэтому существующая таблица с другим контрактом привела бы
    к обнулению данных и падению на INSERT; здесь — отказ до разрушения.
    """
    for name in contract.TABLES:
        existing = client.execute(f"SHOW TABLES FROM {db} LIKE '{_quote_ident(name)}'")
        if not existing:
            continue  # таблицы нет — CREATE выше её создал по контракту
        described = client.execute(f"DESCRIBE TABLE {db}.{_quote_ident(name)}")
        actual = [(row[0], row[1]) for row in described]
        expected = list(contract.COLUMN_TYPES[name])
        if actual != expected:
            raise RuntimeError(
                f"{name}: схема в базе не совпадает с контрактом набора "
                f"(ожидалось {expected}, в базе {actual}); "
                "замена отменена до разрушения — согласуйте схему базы"
            )


def _insert_one(client, db: str, name: str, dataset_dir: Path, contract) -> int:
    """Загрузка одной таблицы: строки разбираются contract.read_row — той же
    функцией, что и в preflight-проверке verify (один разбор на preflight
    и вставку; число колонок проверяется явно).

    Значения проходят проверку типов до INSERT (данные недоверенные): ошибка
    формата прерывает загрузку до отправки таблицы в БД.
    """
    with open(dataset_dir / contract.csv_name(name), newline="", encoding="utf-8") as f:
        typed = [contract.read_row(name, row) for row in csv.reader(f)]
    if typed:
        client.execute(
            f"INSERT INTO {db}.{_quote_ident(name)} ({', '.join(contract.TABLES[name])}) VALUES",
            typed,
        )
    return len(typed)


def main() -> int:
    parser = argparse.ArgumentParser(description="Загрузка подготовленного набора в ClickHouse")
    parser.add_argument("--dsn", required=True, help="clickhouse://user:pass@host:9000/db")
    parser.add_argument("--dataset", type=Path, required=True, help="каталог датасета (вне git)")
    parser.add_argument("--db", default="retail", help="база ClickHouse (по умолчанию retail)")
    args = parser.parse_args()
    client = connect(args.dsn)
    summary = load_dataset(client, args.dataset, args.db)
    m = summary["manifest"]
    total = sum(summary["counts"].values())
    print(f"загружено: база {args.db}, набор {m['case']}, seed {m['seed']}, "
          f"генератор {m['generator_version']}, строк {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
