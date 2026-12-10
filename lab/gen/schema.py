"""Фиксированный контракт raw-таблиц retail_small: имена, поля, типы, DDL ClickHouse.

Единый источник истины для генератора, manifest, проверок и загрузчика: здесь
заданы порядок и типы колонок (они же — порядок CSV-колонок), собранный из них
DDL и разбор значений CSV в типы Python для clickhouse-driver. Имена и схемы
фиксированы для всех seed (скрытых seed в кейсе нет, ADR-040); менять их можно только вместе
с lab/docs/case.md, lab/docs/dataset.md и версией генератора.
"""

from datetime import date, datetime
from decimal import Decimal

CASE = "retail_small"  # имя набора; по нему loader выбирает контракт (см. loader.contract_for)

# (колонка, тип ClickHouse) в порядке CSV; Nullable — единственное место, где
# в CSV допустима пустая строка.
COLUMN_TYPES = {
    "raw_customer": [
        ("customer_id", "UInt32"),
        ("city", "LowCardinality(String)"),
        ("segment", "LowCardinality(String)"),
        ("signup_date", "Date"),
    ],
    "raw_product": [
        ("product_id", "UInt32"),
        ("category", "LowCardinality(String)"),
        ("brand", "LowCardinality(String)"),
        ("unit_cost", "Decimal(12, 2)"),
    ],
    "raw_order": [
        ("order_id", "UInt32"),
        ("customer_id", "UInt32"),
        ("channel", "LowCardinality(String)"),
        ("campaign", "String"),
        ("status", "LowCardinality(String)"),
        ("ordered_at", "DateTime"),
        ("completed_at", "Nullable(DateTime)"),
    ],
    "raw_order_item": [
        ("order_id", "UInt32"),
        ("line_no", "UInt16"),
        ("product_id", "UInt32"),
        ("qty", "UInt16"),
        ("unit_price", "Decimal(12, 2)"),
        ("discount_pct", "UInt8"),
    ],
    "raw_payment": [
        ("payment_id", "UInt32"),
        ("order_id", "UInt32"),
        ("paid_at", "DateTime"),
        ("amount", "Decimal(12, 2)"),
        ("method", "LowCardinality(String)"),
    ],
    "raw_refund": [
        ("refund_id", "UInt32"),
        ("order_id", "Nullable(UInt32)"),
        ("refunded_at", "DateTime"),
        ("amount", "Decimal(12, 2)"),
        ("reason", "LowCardinality(String)"),
    ],
    "raw_ad_spend": [
        ("spent_at", "Date"),
        ("channel", "LowCardinality(String)"),
        ("campaign", "String"),
        ("cost", "Decimal(12, 2)"),
    ],
}

# Имена колонок в порядке CSV — для генератора и списка колонок INSERT.
TABLES = {name: [col for col, _ in cols] for name, cols in COLUMN_TYPES.items()}

# Грейн ad_spend — день × канал × кампания, поэтому campaign в ключе сортировки.
ORDER_BY = {
    "raw_customer": "customer_id",
    "raw_product": "product_id",
    "raw_order": "order_id",
    "raw_order_item": "(order_id, line_no)",
    "raw_payment": "payment_id",
    "raw_refund": "refund_id",
    "raw_ad_spend": "(spent_at, channel, campaign)",
}

DDL = {
    name: (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        + ", ".join(f"{col} {ctype}" for col, ctype in cols)
        + f") ENGINE = MergeTree ORDER BY {ORDER_BY[name]}"
    )
    for name, cols in COLUMN_TYPES.items()
}

# Обязательные ключи каждой таблицы (грейн) — колонки в порядке CSV; проверяются
# verify.report_check до разрушающей замены. Грейн рекламы «день × канал ×
# кампания» — предметное требование case.md, менять вместе с ним.
GRAIN = {
    "raw_customer": ["customer_id"],
    "raw_product": ["product_id"],
    "raw_order": ["order_id"],
    "raw_order_item": ["order_id", "line_no"],
    "raw_payment": ["payment_id"],
    "raw_refund": ["refund_id"],
    "raw_ad_spend": ["spent_at", "channel", "campaign"],
}


def report_check(name: str, cols: list[str], rows: list[list[str]]) -> list[list[str]]:
    """Строки CSV с дубликатами ключа (cols) для проверок verify."""
    return report_check_with(TABLES, name, cols, rows)


def report_check_with(tables: dict, name: str, cols: list[str], rows: list[list[str]]) -> list[list[str]]:
    """report_check для произвольного контракта колонок (другой набор — larch_valley)."""
    idx = [tables[name].index(c) for c in cols]
    seen = set()
    dup = []
    for row in rows:
        key = tuple(row[i] for i in idx)
        if key in seen:
            dup.append(row)
        else:
            seen.add(key)
    return dup


def csv_name(table: str) -> str:
    """Имя файла датасета: совпадает с именем таблицы (raw_customer.csv)."""
    return table + ".csv"


TS_FORMAT = "%Y-%m-%d %H:%M:%S"
# диапазоны целых типов контракта: значение вне диапазона не вставляется
_INT_RANGES = {
    "UInt8": (0, 255),
    "UInt16": (0, 65535),
    "UInt32": (0, 4294967295),
    "Int16": (-32768, 32767),
    "Int32": (-2147483648, 2147483647),
    "Int64": (-9223372036854775808, 9223372036854775807),
}
_STRING_TYPES = ("String", "LowCardinality(String)")
_BOOL_VALUES = {"true": True, "false": False}


def decimal_shape(col_type: str) -> tuple[int, int]:
    """(precision, scale) из типа Decimal(P, S)."""
    precision, scale = (int(x) for x in col_type[len("Decimal("):-1].split(","))
    return precision, scale


def parse_column(col_type: str, value: str):
    """Значение CSV → тип Python для clickhouse-driver (native protocol).

    Ошибка формата — ValueError: пустая строка допустима только в Nullable,
    целые — без знака и в диапазоне типа, деньги — не больше 2 знаков,
    дата/время — строго в формате контракта.
    """
    if col_type.startswith("Nullable("):
        if value == "":
            return None
        return parse_column(col_type[len("Nullable("):-1], value)
    if col_type in _STRING_TYPES:
        return value
    if col_type in _INT_RANGES:
        lo, hi = _INT_RANGES[col_type]
        n = int(value)
        if not lo <= n <= hi:
            raise ValueError(f"значение {value!r} вне диапазона {col_type}")
        return n
    if col_type == "Bool":
        try:
            return _BOOL_VALUES[value]
        except KeyError:
            raise ValueError(f"значение {value!r} не Bool (контракт: true | false)") from None
    if col_type == "Date":
        if len(value) != 10:
            raise ValueError(f"значение {value!r} не в формате YYYY-MM-DD")
        return date.fromisoformat(value)
    if col_type == "DateTime":
        # только strptime недостаточно: он принимает варианты с одним знаком
        # в месяце/дне, а контракт задаёт ровно «YYYY-MM-DD HH:MM:SS»
        if len(value) != len(TS_FORMAT) + 2 or value[4] != "-" or value[7] != "-" \
                or value[10] != " " or value[13] != ":" or value[16] != ":":
            raise ValueError(f"значение {value!r} не в формате YYYY-MM-DD HH:MM:SS")
        return datetime.strptime(value, TS_FORMAT)
    if col_type.startswith("Decimal("):
        precision, scale = decimal_shape(col_type)
        try:
            d = Decimal(value)
        except ArithmeticError as e:  # InvalidOperation: NaN-подобные, мусор
            raise ValueError(f"значение {value!r} не подходит под {col_type}") from e
        # денежная точность контракта; NaN/Inf, больший масштаб и переполнение
        # целой части Decimal(P, S) (значения ≥ 10^(P−S)) не вставляются
        if not d.is_finite() or -d.as_tuple().exponent > scale \
                or d.copy_abs() >= Decimal(10) ** (precision - scale):
            raise ValueError(f"значение {value!r} не подходит под {col_type}")
        return d
    raise ValueError(f"неизвестный тип колонки: {col_type}")


def read_row(name: str, row: list[str]) -> list:
    """Строка CSV таблицы → список значений в типах Python.

    Единый разбор для preflight-проверки verify и вставки loader: проверка
    перед заменой проверяет ровно то, что потом уйдёт в БД. Ошибка — ValueError
    с именем таблицы, колонкой и значением.
    """
    return read_row_with(COLUMN_TYPES, name, row)


def read_row_with(column_types: dict, name: str, row: list[str]) -> list:
    """read_row для произвольного контракта колонок (другой набор — larch_valley)."""
    cols = column_types[name]
    if len(row) != len(cols):
        raise ValueError(
            f"{name}: колонок {len(row)}, в контракте {len(cols)}"
        )
    try:
        return [parse_column(t, v) for (_c, t), v in zip(cols, row)]
    except ValueError as e:
        col = cols[min(len(row), len(cols)) - 1][0]
        raise ValueError(f"{name}, колонка {col}: {e}") from e


def _as_date(value) -> date:
    """date или datetime (в т.ч. pandas.Timestamp) → date; иначе ошибка."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise ValueError(f"значение {value!r} — не дата")


def format_value(col_type: str, value) -> str:
    """Значение модели → строка CSV по контракту: обратная операция к parse_column.

    Нужна экспорту подготовленного набора (lab/gen/larch_valley.py: DataFrame модели →
    CSV). None допустим только в Nullable (пустая строка). Значения не подгоняются
    молча: дата в другом виде, лишний масштаб Decimal или выход за диапазон типа —
    ValueError, а не округление в CSV.
    """
    if value is None:
        if col_type.startswith("Nullable("):
            return ""
        raise ValueError(f"None в не-Nullable колонке {col_type}")
    if col_type.startswith("Nullable("):
        return format_value(col_type[len("Nullable("):-1], value)
    if col_type in _STRING_TYPES:
        if not isinstance(value, str):
            raise ValueError(f"значение {value!r} — не строка для {col_type}")
        return value
    if col_type == "Bool":
        if value not in (True, False):
            raise ValueError(f"значение {value!r} не Bool")
        return "true" if value else "false"
    if col_type in _INT_RANGES:
        lo, hi = _INT_RANGES[col_type]
        n = int(value)
        if not lo <= n <= hi:
            raise ValueError(f"значение {value!r} вне диапазона {col_type}")
        return str(n)
    if col_type == "Date":
        return _as_date(value).isoformat()
    if col_type.startswith("Decimal("):
        _precision, scale = decimal_shape(col_type)
        d = value if isinstance(value, Decimal) else Decimal(str(value))
        if not d.is_finite() or -d.as_tuple().exponent > scale:
            raise ValueError(f"значение {value!r} не подходит под {col_type}")
        text = format(d, f".{scale}f")
        parse_column(col_type, text)  # диапазон целой части Decimal(P, S)
        return text
    raise ValueError(f"неизвестный тип колонки: {col_type}")
