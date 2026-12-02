"""Эталонные формулы метрик retail_small.

Один модуль для платформенных проверок (загрузчик, evaluator в Trusted) и
unit-тестов. Тот же контракт задокументирован в lab/docs/case.md; кандидат
реализует формулы самостоятельно на dbt/SQL. День метрики — день заказа
(ordered_at), не день оплаты и не день возврата.

Возвраты (раздел «Возвраты и срезы» в case.md): связанный возврат
уменьшает показатели того периода (и того канала/кампании), в котором
находится заказ владельца; день внутри периода не меняется. Возврат без
ссылки нельзя корректно атрибутировать конкретному заказу, поэтому он
учитывается только в итогах полного периода по дате факта; в дневные
срезы и ROAS по кампаниям он не попадает. Дробление периода при таком
правиле консервативно: суммарный возврат среза не превосходит суммарного
возврата полного периода.

Статус правила о возвратах без ссылки: предложено при ревью блока 1 как
замена прежнего fallback «день самого раннего оплаченного заказа» и
ОЖИДАЕТ РЕШЕНИЯ ВЛАДЕЛЬЦА (issue #8, второй круг). До утверждения оно —
проверяемая реализация-кандидат, не утверждённый контракт; альтернатива —
исключать разорванные возвраты из метрик периода вовсе.
"""

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

DEC = Decimal
CENT = Decimal("0.01")
SCALE4 = Decimal("0.0001")


def _round(value: Decimal, scale: Decimal) -> Decimal:
    # контрактный HALF_UP (case.md); quantize без rounding дал бы HALF_EVEN
    return value.quantize(scale, rounding=ROUND_HALF_UP)


def _line_revenue(qty: str, unit_price: str, discount_pct: str) -> Decimal:
    """Выручка строки: цена × количество × скидка, до копеек HALF_UP.

    То же правило, по которому генератор считает payment.amount (case.md).
    """
    return (DEC(unit_price) * int(qty) * (100 - int(discount_pct)) / 100).quantize(
        CENT, rounding=ROUND_HALF_UP
    )


def compute_metrics(tables: dict[str, list[list]], first_day: str, last_day: str) -> dict:
    """Считает агрегаты и итоговые метрики полного периода [first_day, last_day].

    Аргументы: словарь «имя таблицы → строки» (ключи — имена из schema.TABLES,
    формат генератора/CSV), даты периода 'YYYY-MM-DD'. Аналог SQL по raw за
    полный период; для срезов по дню/каналу/кампании — helpers ниже.
    """
    order = _order_index(tables["raw_order"])
    product_cost = {r[0]: DEC(r[3]) for r in tables["raw_product"]}
    items_by_order = defaultdict(list)
    for row in tables["raw_order_item"]:
        items_by_order[row[0]].append(row)

    gross = Decimal(0)
    cogs = Decimal(0)
    completed = 0
    for order_id, o in order.items():
        if not _in_period(o["day"], first_day, last_day) or not o["completed"]:
            continue
        completed += 1
        for _order, _line, product_id, qty, unit_price, discount in items_by_order.get(order_id, []):
            gross += _line_revenue(qty, unit_price, discount)
            cogs += product_cost[product_id] * int(qty)

    refunds_in_period = Decimal(0)
    for _refund_id, order_id, refunded_at, amount, _reason in tables["raw_refund"]:
        amount = DEC(amount)
        if order_id != "":
            owner = order.get(order_id)
            if owner is not None and _in_period(owner["day"], first_day, last_day):
                refunds_in_period += amount
        else:
            # разорванная ссылка: факт возврата в периоде — единственный
            # корректный критерий, без приписывания чужим дням (см. докстринг)
            if _in_period(refunded_at[:10], first_day, last_day):
                refunds_in_period += amount

    payments_sum = sum((DEC(r[3]) for r in tables["raw_payment"]), Decimal(0))
    ad = sum(
        (DEC(cost) for spent_at, _ch, _camp, cost in tables["raw_ad_spend"]
         if _in_period(spent_at, first_day, last_day)),
        Decimal(0),
    )

    net = gross - refunds_in_period
    return {
        "gross_revenue": gross,
        "refunds": refunds_in_period,
        "net_revenue": net,
        "completed_orders": completed,
        "aov": _round(net / completed, CENT) if completed else None,
        "cogs": cogs,
        "gross_profit": net - cogs,
        "gross_margin": (net - cogs) / net if net != 0 else None,
        "ad_spend": ad,
        "roas": _round(net / ad, SCALE4) if ad != 0 else None,
        "payments_sum_check": payments_sum,
    }


def revenue_by_day(tables: dict[str, list[list]], first_day: str, last_day: str) -> dict[str, Decimal]:
    """Дневная выручка завершённых заказов периода; день — день заказа.

    Связанный возврат вычитается из дня заказа владельца (см. докстринг
    модуля), разорванный — в дневные срезы не попадает: без ссылки на заказ
    его нельзя корректно привязать к конкретному дню.
    """
    order = _order_index(tables["raw_order"])
    items_by_order = defaultdict(list)
    for row in tables["raw_order_item"]:
        items_by_order[row[0]].append(row)

    revenue: dict[str, Decimal] = defaultdict(Decimal)
    for order_id, o in order.items():
        if o["completed"] and _in_period(o["day"], first_day, last_day):
            for _order, _line, _product, qty, unit_price, discount in items_by_order.get(order_id, []):
                revenue[o["day"]] += _line_revenue(qty, unit_price, discount)
    for _refund_id, order_id, _refunded_at, amount, _reason in tables["raw_refund"]:
        owner = order.get(order_id) if order_id != "" else None
        if owner is not None and owner["completed"] and _in_period(owner["day"], first_day, last_day):
            revenue[owner["day"]] -= DEC(amount)
    return dict(revenue)


def revenue_by_campaign(tables: dict[str, list[list]], first_day: str, last_day: str) -> dict[str, Decimal]:
    """Выручка по кампаниям заказа; основа ROAS по кампаниям из case.md.

    Позиции считаются по завершённым заказам периода (день заказа); кампания —
    атрибут заказа, для ROAS JOIN с расходами по campaign. Связанный возврат
    вычитается из кампании заказа-владельца, разорванный — не атрибутируется
    никакой кампании (см. докстринг модуля).
    """
    order = _order_index(tables["raw_order"])
    items_by_order = defaultdict(list)
    for row in tables["raw_order_item"]:
        items_by_order[row[0]].append(row)

    revenue: dict[str, Decimal] = defaultdict(Decimal)
    for order_id, o in order.items():
        if o["completed"] and _in_period(o["day"], first_day, last_day):
            for _order, _line, _product, qty, unit_price, discount in items_by_order.get(order_id, []):
                revenue[o["campaign"]] += _line_revenue(qty, unit_price, discount)
    for _refund_id, order_id, _refunded_at, amount, _reason in tables["raw_refund"]:
        owner = order.get(order_id) if order_id != "" else None
        if owner is not None and owner["completed"] and _in_period(owner["day"], first_day, last_day):
            revenue[owner["campaign"]] -= DEC(amount)
    return dict(revenue)


def ad_spend_by_campaign(tables: dict[str, list[list]], first_day: str, last_day: str) -> dict[str, Decimal]:
    """Расходы на рекламу по кампаниям периода (день ad_spend внутри периода)."""
    spend: dict[str, Decimal] = defaultdict(Decimal)
    for spent_at, _channel, campaign, cost in tables["raw_ad_spend"]:
        if _in_period(spent_at, first_day, last_day):
            spend[campaign] += DEC(cost)
    return dict(spend)


def _order_index(raw_order: list[list]) -> dict[str, dict]:
    order = {}
    for order_id, _cust, _ch, campaign, status, ordered_at, _completed in raw_order:
        order[order_id] = {
            "campaign": campaign,
            "completed": status == "completed",
            "day": ordered_at[:10],
        }
    return order


def _in_period(day: str, first_day: str, last_day: str) -> bool:
    return first_day <= day <= last_day
