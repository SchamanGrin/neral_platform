"""Фиксированный контракт raw-таблиц retail_small: имена, поля, DDL ClickHouse.

Единый источник истины для генератора, manifest и загрузчика. Имена и схемы
фиксированы для всех seed (открытых и скрытых); менять их можно только вместе
с lab/docs/case.md и версией генератора.
"""

TABLES = {
    "raw_customer": ["customer_id", "city", "segment", "signup_date"],
    "raw_product": ["product_id", "category", "brand", "unit_cost"],
    "raw_order": [
        "order_id", "customer_id", "channel", "campaign",
        "status", "ordered_at", "completed_at",
    ],
    "raw_order_item": [
        "order_id", "line_no", "product_id", "qty",
        "unit_price", "discount_pct",
    ],
    "raw_payment": ["payment_id", "order_id", "paid_at", "amount", "method"],
    "raw_refund": ["refund_id", "order_id", "refunded_at", "amount", "reason"],
    "raw_ad_spend": ["spent_at", "channel", "campaign", "cost"],
}


def csv_name(table: str) -> str:
    """Имя файла датасета: совпадает с именем таблицы (raw_customer.csv)."""
    return table + ".csv"

DDL = {
    "raw_customer": (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        "customer_id UInt32, "
        "city LowCardinality(String), "
        "segment LowCardinality(String), "
        "signup_date Date"
        ") ENGINE = MergeTree ORDER BY customer_id"
    ),
    "raw_product": (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        "product_id UInt32, "
        "category LowCardinality(String), "
        "brand LowCardinality(String), "
        "unit_cost Decimal(12, 2)"
        ") ENGINE = MergeTree ORDER BY product_id"
    ),
    "raw_order": (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        "order_id UInt32, "
        "customer_id UInt32, "
        "channel LowCardinality(String), "
        "campaign String, "
        "status LowCardinality(String), "
        "ordered_at DateTime, "
        "completed_at Nullable(DateTime)"
        ") ENGINE = MergeTree ORDER BY order_id"
    ),
    "raw_order_item": (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        "order_id UInt32, "
        "line_no UInt16, "
        "product_id UInt32, "
        "qty UInt16, "
        "unit_price Decimal(12, 2), "
        "discount_pct UInt8"
        ") ENGINE = MergeTree ORDER BY (order_id, line_no)"
    ),
    "raw_payment": (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        "payment_id UInt32, "
        "order_id UInt32, "
        "paid_at DateTime, "
        "amount Decimal(12, 2), "
        "method LowCardinality(String)"
        ") ENGINE = MergeTree ORDER BY payment_id"
    ),
    "raw_refund": (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        "refund_id UInt32, "
        "order_id Nullable(UInt32), "
        "refunded_at DateTime, "
        "amount Decimal(12, 2), "
        "reason LowCardinality(String)"
        ") ENGINE = MergeTree ORDER BY refund_id"
    ),
    "raw_ad_spend": (
        "CREATE TABLE IF NOT EXISTS {db}.{t} ("
        "spent_at Date, "
        "channel LowCardinality(String), "
        "campaign String, "
        "cost Decimal(12, 2)"
        ") ENGINE = MergeTree ORDER BY (spent_at, channel)"
    ),
}
