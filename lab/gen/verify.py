"""Контроль датасета перед разрушающей заменой raw в ClickHouse.

Модуль контракта (набор таблиц, типов, грейна и DDL) передаётся параметром
`contract`: по умолчанию retail_small (lab/gen/schema.py), для набора Larch Valley —
lab/gen/larch_valley.py. Предметные проверки розницы (ссылочность заказов, период)
касаются только retail_small: у Larch Valley ссылки и ограничения проверяет
model.checks исходной модели до экспорта.
"""

import csv
import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

import schema

REQUIRED_MANIFEST_KEYS = ("case", "seed", "generator_version", "period", "tables")
GRACE_DAYS = 7  # допустимый выход оплат/возвратов за конец периода (horizon_gap)


def load_manifest(dataset_dir: Path, contract=None) -> dict:
    """Читает manifest.json и проверяет структуру; ошибку оформляет явно.

    Без contract проверяются только обязательные ключи: контракт выбирается по
    manifest.case уже после чтения (loader.contract_for), и состав таблиц набора
    сверяется с этим контрактом в verify_files.
    """
    path = dataset_dir / "manifest.json"
    if not path.is_file():
        raise ValueError(f"нет manifest.json в {dataset_dir}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ValueError(f"manifest.json не читается: {e}") from e
    missing = [k for k in REQUIRED_MANIFEST_KEYS if k not in manifest]
    if missing:
        raise ValueError(f"в manifest нет ключей: {', '.join(missing)}")
    if contract is not None:
        missing_tables = [t for t in contract.TABLES if t not in manifest.get("tables", {})]
        if missing_tables:
            raise ValueError(f"в manifest нет таблиц: {', '.join(missing_tables)}")
    return manifest


def verify_files(dataset_dir: Path, manifest: dict, contract=schema) -> None:
    """Сверяет CSV с manifest: наличие, число строк, sha256."""
    for name in contract.TABLES:
        if name not in manifest["tables"]:
            raise ValueError(f"в manifest нет таблицы {name} (набор {manifest['case']})")
        info = manifest["tables"][name]
        path = dataset_dir / contract.csv_name(name)
        if not path.is_file():
            raise ValueError(f"{name}: файла нет на диске")
        if _sha256(path) != info["sha256"]:
            raise ValueError(f"{name}: sha256 не совпал с manifest")
        rows = _count_rows(path)
        if rows != info["rows"]:
            raise ValueError(f"{name}: строк на диске {rows}, в manifest {info['rows']}")


def preflight_checks(dataset_dir: Path, manifest: dict, contract=schema) -> list[str]:
    """Открытые базовые проверки содержимого CSV; возвращает список проблем.

    Служебная проверка платформы перед заменой raw; в кандидатский комплект не входит
    (allowlist выдачи — case.md). Она не дублирует встроенные ограничения генератора,
    а ловит повреждённый или подменённый набор до разрушающей замены raw. Без проверки
    уникальности грейна рекламы: задвоенная строка затрат — намеренная проблема кейса,
    не порча (см. _check_keys).
    """
    rows = {name: _read_csv(dataset_dir / contract.csv_name(name)) for name in contract.TABLES}
    problems: list[str] = []

    problems += _check_counts(rows, manifest, contract)
    problems += _check_keys(rows, contract)
    problems += _check_value_formats(rows, contract)
    if contract.CASE == "retail_small":
        problems += _check_order_refs(rows)
        problems += _check_period(rows, manifest)
    return problems


def _check_counts(rows, manifest, contract) -> list[str]:
    problems = []
    for name in contract.TABLES:
        actual = len(rows[name])
        expected = manifest["tables"][name]["rows"]
        if actual != expected:
            problems.append(f"{name}: строк {actual}, в manifest {expected}")
    return problems


def _check_keys(rows, contract) -> list[str]:
    """Уникальность обязательных ключей таблиц — из contract.GRAIN.

    Грейн рекламы (день × канал × кампания) на уникальность не проверяется:
    задвоенная строка расхода того же дня/канала/кампании — намеренная
    проблема качества данных кейса, не порча набора (различие намеренного
    дефекта от случайной порчи — часть verify, ADR-040). Загрузке она не
    мешает; обработать её по своей методике — работа кандидата.
    """
    problems = []
    for name, grain in contract.GRAIN.items():
        if name == "raw_ad_spend":  # только retail_small: намеренный дубль грейна рекламы
            continue
        dup = contract.report_check(name, grain, rows[name])
        if dup:
            problems.append(
                f"{name}: дубли ключа ({', '.join(grain)}), пример {dup[0]}"
            )
    return problems


def _check_value_formats(rows, contract) -> list[str]:
    """Все поля всех колонок разбираются contract.read_row — той же функцией,
    которой loader типизирует строки перед INSERT.

    Единый разбор гарантирует: preflight ловит ровно то, что отклонил бы INSERT
    (отрицательные/переполненные UInt, NaN/Inf, переполнение целой части
    Decimal, лишние/недостающие колонки, битые даты), — CSV с подправленным
    manifest не доходит ни до TRUNCATE, ни до БД. Для компактного отчёта
    считается только первая плохая строка каждой таблицы.
    """
    problems = []
    for name in contract.TABLES:
        first_bad = None
        bad_count = 0
        for row in rows[name]:
            try:
                contract.read_row(name, row)
            except ValueError as e:
                bad_count += 1
                if first_bad is None:
                    first_bad = str(e)
        if bad_count:
            problems.append(
                f"{name}: {bad_count} строк не проходят разбор контракта, "
                f"первая ошибка: {first_bad}"
            )
    return problems


def _check_order_refs(rows) -> list[str]:
    """Полная ссылочная целостность там, где она обязательна контрактом."""
    problems = []
    order_ids = {r[0] for r in rows["raw_order"]}
    customer_ids = {r[0] for r in rows["raw_customer"]}
    product_ids = {r[0] for r in rows["raw_product"]}

    for table, col, ids, label in (
        ("raw_order", 1, customer_ids, "customer_id"),
        ("raw_order_item", 0, order_ids, "order_id"),
        ("raw_order_item", 2, product_ids, "product_id"),
        ("raw_payment", 1, order_ids, "order_id"),
    ):
        bad = {r[col] for r in rows[table] if r[col] not in ids}
        if bad:
            sample = ", ".join(sorted(bad)[:3])
            problems.append(f"{table}: {label} не найден в справочнике ({sample}…)")

    # refund.order_id — единственное поле с контрактными разрывами ссылки;
    # разрыв допустим только в виде пустой строки (NULL), не левого номера.
    bad = {r[1] for r in rows["raw_refund"] if r[1] != "" and r[1] not in order_ids}
    if bad:
        problems.append(f"raw_refund: заполненный order_id не найден в заказах ({sorted(bad)[:3]}…)")
    return problems


def _read_csv(path: Path) -> list[list[str]]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _count_rows(path: Path) -> int:
    with open(path, "rb") as f:
        return sum(1 for _ in f)


def _check_period(rows, manifest) -> list[str]:
    """Период: заказы — строго внутри периода; оплаты и возвраты могут выходить
    за конец периода (закрытие месяца, контрактный horizon_gap), но не дальше
    чем на GRACE_DAYS дней."""
    first, last = manifest["period"]["first_day"], manifest["period"]["last_day"]
    last_dt = date.fromisoformat(last) + timedelta(days=GRACE_DAYS)
    soft_last = last_dt.isoformat()
    problems = []
    bad = [r[5] for r in rows["raw_order"] if not (first <= r[5][:10] <= last)]
    if bad:
        problems.append(f"raw_order: {len(bad)} дат ordered_at вне периода {first}…{last}")
    for name, col in (("raw_payment", 2), ("raw_refund", 2)):
        bad = [r[col] for r in rows[name] if not (first <= r[col][:10] <= soft_last)]
        if bad:
            problems.append(f"{name}: {len(bad)} дат вне периода {first}…{soft_last}")
    return problems
