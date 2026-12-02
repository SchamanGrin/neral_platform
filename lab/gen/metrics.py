"""Эталонные формулы метрик retail_small.

Один модуль для платформенных проверок (загрузчик, evaluator в Trusted) и
unit-тестов. Тот же контракт задокументирован в lab/docs/case.md; кандидат
реализует формулы самостоятельно на dbt/SQL. День метрики — день заказа
(ordered_at), не день оплаты и не день возврата.
"""

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

DEC = Decimal
CENT = Decimal("0.01")


def compute_metrics(tables: dict[str, list[list]], first_day: str, last_day: str) -> dict:
    """Считает метрики периода по строкам таблиц (формат генератора, строки из CSV).

    Аргументы: словарь «имя таблицы → строки» (ключи — имена из schema.TABLES), даты периода
    'YYYY-MM-DD'. Возвращает словарь по метрикам из case.md.
    """
    orders: dict[str, dict] = {}
    for order_id, _cust, _ch, campaign, status, ordered_at, completed_at in tables["raw_order"]:
        orders[order_id] = {
            "campaign": campaign,
            "completed": status == "completed",
            "day": ordered_at[:10],
        }

    # выручка и себестоимость по оплаченным позициям
    gross_by_day: dict[str, Decimal] = defaultdict(Decimal)
    returns_by_day: dict[str, Decimal] = defaultdict(Decimal)
    cogs_by_day: dict[str, Decimal] = defaultdict(Decimal)
    product_cost = {r[0]: DEC(r[3]) for r in tables["raw_product"]}

    items_by_order: dict[str, list[list]] = defaultdict(list)
    for row in tables["raw_order_item"]:
        items_by_order[row[0]].append(row)

    refunds_by_order: dict[str, list[list]] = defaultdict(list)
    for refund_id, order_id, refunded_at, amount, _reason in tables["raw_refund"]:
        if order_id != "":
            refunds_by_order[order_id].append([refund_id, order_id, refunded_at, amount, _reason])

    completed = 0
    revenue_by_day: dict[str, Decimal] = defaultdict(Decimal)
    for order_id, o in orders.items():
        if not o["completed"] or not (first_day <= o["day"] <= last_day):
            continue
        completed += 1
        day = o["day"]
        for _order, _line, product_id, qty, unit_price, discount in items_by_order.get(order_id, []):
            # строка выручки округляется до копеек (HALF_UP) — то же правило,
            # по которому генератор считает payment.amount (см. case.md)
            line_revenue = (DEC(unit_price) * int(qty) * (100 - int(discount)) / 100).quantize(
                CENT, rounding=ROUND_HALF_UP
            )
            gross_by_day[day] += line_revenue
            cogs_by_day[day] += product_cost[product_id] * int(qty)
        refunds = refunds_by_order.get(order_id, [])
        for refund in refunds:
            # связанный возврат списывается с дня заказа владельца
            returns_by_day[o["day"]] += DEC(refund[3])

    # возвраты без ссылки: списываются с дня самого раннего оплаченного заказа
    # датасета (fallback контракта); при оценке подынтервала попадают туда же
    first_completed_day = _earliest_completed_day(orders)
    for refund_id, order_id, refunded_at, amount, _reason in tables["raw_refund"]:
        if order_id == "":
            returns_by_day[first_completed_day] += DEC(amount)

    # платежи: сверка с выручкой позиций — контроль, не отдельная метрика
    payments_sum = sum((DEC(r[3]) for r in tables["raw_payment"]), Decimal(0))

    # реклама
    ad_by_day: dict[str, Decimal] = defaultdict(Decimal)
    for spent_at, _channel, _campaign, cost in tables["raw_ad_spend"]:
        ad_by_day[spent_at] += DEC(cost)

    def period_sum(daily: dict[str, Decimal]) -> Decimal:
        return sum((v for d, v in daily.items() if first_day <= d <= last_day), Decimal(0))

    gross = period_sum(gross_by_day)
    returns = period_sum(returns_by_day)
    cogs = period_sum(cogs_by_day)
    ad = period_sum(ad_by_day)
    net = gross - returns

    aov = (net / completed).quantize(Decimal("0.01")) if completed else None
    margin = (net - cogs) / net if net != 0 else None
    roas = (net / ad).quantize(Decimal("0.0001")) if ad != 0 else None

    return {
        "gross_revenue": gross,
        "refunds": returns,
        "net_revenue": net,
        "completed_orders": completed,
        "aov": aov,
        "cogs": cogs,
        "gross_profit": net - cogs,
        "gross_margin": margin,
        "ad_spend": ad,
        "roas": roas,
        "payments_sum_check": payments_sum,
    }


def _earliest_completed_day(orders: dict[str, dict]) -> str:
    days = [o["day"] for o in orders.values() if o["completed"]]
    return min(days) if days else ""
