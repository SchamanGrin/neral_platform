"""Контроль датасета перед разрушающей заменой raw в ClickHouse."""

import csv
import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import schema
from schema import COLUMN_TYPES, GRAIN, TABLES, TS_FORMAT, csv_name, report_check

_UINT_TYPES = set(schema._UINT_MAX)

REQUIRED_MANIFEST_KEYS = ("case", "seed", "generator_version", "period", "tables")
GRACE_DAYS = 7  # допустимый выход оплат/возвратов за конец периода (horizon_gap)


def load_manifest(dataset_dir: Path) -> dict:
    """Читает manifest.json и проверяет структуру; ошибку оформляет явно."""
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
    missing_tables = [t for t in TABLES if t not in manifest.get("tables", {})]
    if missing_tables:
        raise ValueError(f"в manifest нет таблиц: {', '.join(missing_tables)}")
    return manifest


def verify_files(dataset_dir: Path, manifest: dict) -> None:
    """Сверяет CSV с manifest: наличие, число строк, sha256."""
    for name in TABLES:
        info = manifest["tables"][name]
        path = dataset_dir / csv_name(name)
        if not path.is_file():
            raise ValueError(f"{name}: файла нет на диске")
        if _sha256(path) != info["sha256"]:
            raise ValueError(f"{name}: sha256 не совпал с manifest")
        rows = _count_rows(path)
        if rows != info["rows"]:
            raise ValueError(f"{name}: строк на диске {rows}, в manifest {info['rows']}")


def preflight_checks(dataset_dir: Path, manifest: dict) -> list[str]:
    """Открытые базовые проверки содержимого CSV; возвращает список проблем.

    Те же проверки кандидат может запустить по контракту case.md. Они не
    дублируют встроенные ограничения генератора, а ловят повреждённый или
    подменённый набор до разрушающей замены raw.
    """
    rows = {name: _read_csv(dataset_dir / csv_name(name)) for name in TABLES}
    problems: list[str] = []

    problems += _check_counts(rows, manifest)
    problems += _check_keys(rows)
    problems += _check_value_formats(rows)
    problems += _check_order_refs(rows)
    problems += _check_period(rows, manifest)
    return problems


def _check_counts(rows, manifest) -> list[str]:
    problems = []
    for name in TABLES:
        actual = len(rows[name])
        expected = manifest["tables"][name]["rows"]
        if actual != expected:
            problems.append(f"{name}: строк {actual}, в manifest {expected}")
    return problems


def _check_keys(rows) -> list[str]:
    """Уникальность обязательных ключей всех таблиц — из schema.GRAIN.

    Грейн рекламы — день × канал × кампания: без проверки дублей по нему
    повторная строка рекламы исказила бы и расходы, и ROAS кампании.
    """
    problems = []
    for name, grain in GRAIN.items():
        dup = report_check(name, grain, rows[name])
        if dup:
            problems.append(
                f"{name}: дубли ключа ({', '.join(grain)}), пример {dup[0]}"
            )
    return problems


def _check_value_formats(rows) -> list[str]:
    """Поля дат/времени и разорванной ссылки — в формате контракта (schema).

    Ловит CSV с подправленным manifest: без этого некорректные значения дошли
    бы до разбора типов в загрузчике или, что хуже, в БД кандидата.
    """
    problems = []
    for name, cols in COLUMN_TYPES.items():
        for idx, (col, ctype) in enumerate(cols):
            if ctype.startswith("Nullable("):
                inner = ctype[len("Nullable("):-1]
                bad = [r[idx] for r in rows[name]
                       if r[idx] != "" and not _value_matches(inner, r[idx])]
            else:
                bad = [r[idx] for r in rows[name] if not _value_matches(ctype, r[idx])]
            if bad:
                problems.append(f"{name}: колонка {col} — {len(bad)} значений не в формате {ctype}")
    return problems


def _value_matches(ctype: str, value: str) -> bool:
    if ctype in ("String", "LowCardinality(String)"):
        return True
    if ctype in _UINT_TYPES:
        return value.isdigit()
    if ctype == "Date":
        return len(value) == 10 and _safe(lambda: date.fromisoformat(value))
    if ctype == "DateTime":
        return len(value) == len("YYYY-MM-DD HH:MM:SS") and _safe(
            lambda: datetime.strptime(value, TS_FORMAT)
        )
    if ctype.startswith("Decimal("):
        return _safe(lambda: Decimal(value))
    return False


def _safe(fn) -> bool:
    """fn — ленивый вызов (lambda без аргументов): True, если он не бросил."""
    try:
        fn()
        return True
    except (ValueError, ArithmeticError, TypeError):
        return False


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
