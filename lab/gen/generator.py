"""Детерминированный генератор retail_small: seed → таблицы → каталог датасета.

Зависимости — только stdlib. seed задаёт всё разнообразие; структура таблиц от
seed не зависит. Профиль «дней недели» общий (окт 2026: пн-чт база, пт-сб
подъём, вс провал) — различаются масштаб шума, состав активных кампаний и
весовые распределения; см. lab/docs/case.md.
"""

import argparse
import csv
import hashlib
import json
import random
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from schema import TABLES, csv_name

VERSION = "0.1.0"

FIRST_DAY = date(2026, 10, 1)          # четверг
LAST_DAY = date(2026, 10, 31)
HORIZON_DAYS = 31
# Эпоха дней без часовых поясов: все метки строятся в «наивном» времени,
# согласованном с реконструкцией в _ts_str (день = 86400 с).
TS_MIN = (FIRST_DAY - date(1970, 1, 1)).days * 86400
EPOCH = datetime(1970, 1, 1)

CUSTOMERS = 3000
PRODUCTS = 120
ORDERS = 9000

CITIES = ["Москва", "Санкт-Петербург", "Казань", "Новосибирск", "Сочи"]
SEGMENTS = ["retail", "wholesale"]
CHANNELS = ["web", "mobile_app", "marketplace"]
CATEGORIES = ["одежда", "обувь", "аксессуары"]
BRANDS = ["Aurora", "Baltica", "Cerera", "Delta", "Erid"]
METHODS = ["card", "cash", "online"]
REFUND_REASONS = ["defect", "wrong_item", "changed_mind"]
ORDER_STATUSES = ["completed", "cancelled"]

# Кампании: базовый состав, часть случайна от seed
BASE_CAMPAIGNS = ["brand_core", "retargeting"]
EXTRA_CAMPAIGNS = ["autumn_sale", "influencer_q4", "marketplace_promo", "email_october"]

# Профиль активности по дням недели: множитель спроса, общий для всех seed.
DOW_FACTOR = {0: 1.1, 1: 1.0, 2: 1.05, 3: 1.2, 4: 1.8, 5: 2.0, 6: 0.3}

DECAY = 0.85               # затухание спроса к концу месяца
RETURN_RATE = 0.06         # доля позиций с возвратом
UNLINKED_REFUND_SHARE = 0.25  # доля возвратов с разорванной ссылкой на заказ
REFUND_DELAY_DAYS = 5      # максимальная задержка возврата после оплаты
PAYMENT_DELAY_MAX_S = 3600  # максимальная задержка оплаты после заказа

# --- Намеренные проблемы качества данных кейса (открытый кейс ROMI, issue #8).
# Это часть бизнес-кейса, а не порча набора: техническая целостность (ключи,
# ссылочность обязательных связей, форматы значений) сохраняется — открытые
# проверки verify.py эти поля намеренно не проверяют. Описание влияния и
# допустимых стратегий — в приватной памятке интервьюера (вне репозитория;
# в публичной документации — только факт её отдельной передачи интервьюеру).
CHANNEL_NAMING_INCONSISTENCY = 0.10  # доля строк cshop вместо shop в названиях каналов
AD_DUPLICATE_GRAIN_SHARE = 0.08      # доля строк рекламы, продублированных как отдельные строки
UNKNOWN_CHANNEL_SHARE = 0.02         # доля заказов с каналом unknown (кампания известна)
UNTRACKED_CAMPAIGN = "organic"       # «органика»: заказы без кампании, рекламы для неё нет
UNTRACKED_ORDER_SHARE = 0.05         # доля заказов с пустой кампанией (органика)
LATE_STATUS_ORDERS = 5               # заказы месяца со статусом, исправленным после конца периода


def generate(seed: int) -> dict[str, list[list]]:
    """Возвращает словарь «имя таблицы → строки»; одинаковый seed — одинаковый результат."""
    rng = random.Random(seed)
    noise = 0.6 + 0.3 * rng.random()          # амплитуда дневного шума
    weekend_spike = 1.5 + 0.7 * rng.random()  # множитель пятницы и субботы
    campaigns = BASE_CAMPAIGNS + rng.sample(EXTRA_CAMPAIGNS, rng.randint(1, len(EXTRA_CAMPAIGNS)))

    product_brand = {p: rng.choice(BRANDS) for p in range(1, PRODUCTS + 1)}
    product_category = {p: rng.choice(CATEGORIES) for p in range(1, PRODUCTS + 1)}
    brand_popularity = {b: rng.uniform(0.4, 1.0) for b in BRANDS}
    product_popularity = {
        p: brand_popularity[product_brand[p]] * rng.uniform(0.5, 1.5)
        for p in range(1, PRODUCTS + 1)
    }

    customers = [
        [
            cid,
            rng.choice(CITIES),
            rng.choices(SEGMENTS, weights=[0.85, 0.15])[0],
            (FIRST_DAY - timedelta(days=rng.randint(30, 720))).isoformat(),
        ]
        for cid in range(1, CUSTOMERS + 1)
    ]

    products = [
        [
            p,
            product_category[p],
            product_brand[p],
            f"{rng.randrange(150, 3500) / 100:.2f}",   # себестоимость 1.50–35.00
        ]
        for p in range(1, PRODUCTS + 1)
    ]

    popularity = list(product_popularity.values())
    category_popularity = [rng.uniform(0.5, 1.5) for _ in CATEGORIES]

    orders = []
    items = []
    payments = []
    refunds = []
    ad_spend = []
    refunds_by_order: dict[int, list[list]] = defaultdict(list)

    # каналы с «опечаткой» cshop: фиксированное подмножество на seed — несогласованные
    # названия каналов в заказах и рекламе (данные канала делятся между двумя именами)
    typo_channels = set(rng.sample(CHANNELS, max(1, len(CHANNELS) // 3)))

    for order_id in range(1, ORDERS + 1):
        day_offset = rng.choices(
            range(HORIZON_DAYS),
            weights=[
                max(DOW_FACTOR[(FIRST_DAY + timedelta(days=d)).weekday()] * weekend_spike, 0.01)
                * (DECAY ** (d / HORIZON_DAYS))
                * (1 + noise * rng.random())
                for d in range(HORIZON_DAYS)
            ],
        )[0]
        day = FIRST_DAY + timedelta(days=day_offset)
        # час: спад к вечеру, ночные заказы редки
        hour = min(23, int(abs(rng.gauss(12, 4.5))))
        ordered_ts = TS_MIN + day_offset * 86400 + hour * 3600 + rng.randint(0, 3599)
        customer_id = rng.randint(1, CUSTOMERS)
        channel = rng.choices(CHANNELS, weights=[0.55, 0.3, 0.15])[0]
        if rng.random() < CHANNEL_NAMING_INCONSISTENCY:
            channel = "c" + channel        # несогласованное имя канала
        elif rng.random() < UNKNOWN_CHANNEL_SHARE:
            channel = "unknown"            # канал неизвестен, кампания известна
        if rng.random() < UNTRACKED_ORDER_SHARE:
            campaign = UNTRACKED_CAMPAIGN  # органика: заказа реклама не касается
        else:
            campaign = rng.choice(campaigns)
        # отмены растут к концу месяца (вторая волна сюжета)
        status = "cancelled" if rng.random() < 0.02 + 0.08 * day_offset / HORIZON_DAYS else "completed"
        completed_ts = ordered_ts + rng.randint(0, 2) * 86400 if status == "completed" else None

        orders.append([order_id, customer_id, channel, campaign, status,
                       _ts_str(ordered_ts), _ts_str(completed_ts)])

        lines = rng.randint(1, 5)
        weights = [popularity[p - 1] * category_popularity[CATEGORIES.index(product_category[p])]
                   for p in range(1, PRODUCTS + 1)]
        order_line_nets = []   # чистая выручка строки, Decimal — как в метрике
        for line_no in range(1, lines + 1):
            product_id = rng.choices(range(1, PRODUCTS + 1), weights=weights)[0]
            qty = rng.choices([1, 2, 3], weights=[0.8, 0.15, 0.05])[0]
            unit_price = _round2(rng.uniform(5, 100))
            discount = rng.choices([0, 5, 10, 20], weights=[0.6, 0.2, 0.15, 0.05])[0]
            price_str = f"{unit_price:.2f}"
            line_net = (Decimal(price_str) * qty * (100 - discount) / 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            order_line_nets.append(line_net)
            items.append([order_id, line_no, product_id, qty, price_str, discount])
            # возврат: только по оплаченным позициям, с задержкой после оплаты;
            # последние заказы дают поздние возвраты за концом периода
            if status == "completed" and rng.random() < RETURN_RATE:
                pay_ts = completed_ts + rng.randint(0, PAYMENT_DELAY_MAX_S)
                # возврат позже оплаты; последние заказы месяца дают возвраты
                # в первых числах ноября (case.md: поздние возвраты)
                refund_ts = pay_ts + rng.randint(0, REFUND_DELAY_DAYS) * 86400
                # доля возвратов с разорванной ссылкой (заглушка 0) — нарушение ссылочности
                ref = order_id if rng.random() >= UNLINKED_REFUND_SHARE else None
                refund = [
                    ORDERS * 10 + len(refunds) + 1,
                    ref,
                    _ts_str(refund_ts),
                    f"{line_net:.2f}",
                    rng.choice(REFUND_REASONS),
                ]
                refunds.append(refund)
                refunds_by_order[order_id].append(refund)

        if status == "completed":
            paid_ts = completed_ts + rng.randint(0, PAYMENT_DELAY_MAX_S)
            total = sum(order_line_nets, Decimal(0))
            payments.append([order_id, order_id, _ts_str(paid_ts), f"{total:.2f}",
                             rng.choice(METHODS)])

    # Расходы на рекламу: дневные строки по (канал, кампания); масштаб подобран
    # под правдоподобный ROAS порядка 3–5 при текущей марже. Для каналов с
    # «опечаткой» часть строк рекламы получает то же имя — атрибуция требует
    # нормализации названий. Кампания органики рекламы не имеет.
    channel_weights = {"web": 3000, "mobile_app": 1800, "marketplace": 1400, "social": 1000}
    for day_offset in range(HORIZON_DAYS):
        day = FIRST_DAY + timedelta(days=day_offset)
        for channel in CHANNELS + ["social"]:
            for campaign in campaigns:
                if campaign == UNTRACKED_CAMPAIGN:
                    continue
                if rng.random() < 0.6:
                    cost = _round2(channel_weights[channel]
                                   * DOW_FACTOR[day.weekday()] * (0.5 + rng.random()))
                    ad_channel = "c" + channel if channel in typo_channels else channel
                    ad_spend.append([day.isoformat(), ad_channel, campaign, f"{cost:.2f}"])
                    if rng.random() < AD_DUPLICATE_GRAIN_SHARE:
                        # тот же грейн отдельной строкой: суммировать или дедуплицировать —
                        # решение кандидата; сумма затрат канала без обработки завышена
                        ad_spend.append([day.isoformat(), ad_channel, campaign, f"{cost:.2f}"])

    # Поздние правки статусов: часть заказов месяца «доехала» до отмены после
    # конца периода — fresh-выгрузка ещё считает их завершёнными (сдвиг метрик
    # между выгрузками в разные дни; поздний возврат — существующий дефект)
    completed_ids = [o[0] for o in orders if o[4] == "completed"]
    for oid in rng.sample(completed_ids, LATE_STATUS_ORDERS):
        orders[oid - 1][4] = "cancelled"

    return {
        "raw_customer": customers,
        "raw_product": products,
        "raw_order": orders,
        "raw_order_item": items,
        "raw_payment": payments,
        "raw_refund": refunds,
        "raw_ad_spend": ad_spend,
    }


def anomalies(tables: dict[str, list[list]]) -> dict[str, int]:
    """Намеренные проблемы качества в наборе — для тестов и самопроверки.

    Проверяется само наличие проблем в сгенерированных данных (они не должны
    теряться при правках генератора), не их «правильность» по какой-то
    методике. Описание влияния и допустимых стратегий — в приватной памятке
    интервьюера (вне репозитория).
    """
    channels = [r[2] for r in tables["raw_order"]]
    ad_grains: set[tuple] = set()
    dup_ad = 0
    for r in tables["raw_ad_spend"]:
        g = (r[0], r[1], r[2])
        if g in ad_grains:
            dup_ad += 1
        ad_grains.add(g)
    ad_channels = {r[1] for r in tables["raw_ad_spend"]}
    return {
        "channel_naming_inconsistency": sum(1 for c in channels if c not in ("unknown",) and c.startswith("c")),
        "unknown_channel_orders": sum(1 for c in channels if c == "unknown"),
        "untracked_campaign_orders": sum(1 for r in tables["raw_order"] if r[3] == UNTRACKED_CAMPAIGN),
        "ad_duplicate_grain_rows": dup_ad,
        "typo_ad_channels": sum(1 for c in ad_channels if c.startswith("c")),
        "unlinked_refunds": sum(1 for r in tables["raw_refund"] if r[1] == ""),
        "cancelled_orders": sum(1 for r in tables["raw_order"] if r[4] == "cancelled"),
    }


def _round2(x: float) -> float:
    # денежная точность цен/затрат: одна случайная величина, HALF_UP до копеек
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _ts_str(ts: int | None) -> str:
    if ts is None:
        return ""
    return (EPOCH + timedelta(seconds=ts)).strftime("%Y-%m-%d %H:%M:%S")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def write_dataset(tables: dict[str, list[list]], out_dir: Path, seed: int) -> dict:
    """Пишет CSV (LF, без BOM) и manifest.json; возвращает manifest."""
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "case": "retail_small",
        "seed": seed,
        "generator_version": VERSION,
        "period": {"first_day": FIRST_DAY.isoformat(), "last_day": LAST_DAY.isoformat()},
        "tables": {},
    }
    for name in TABLES:                     # порядок таблиц фиксирован контрактом
        rows = tables[name]
        path = out_dir / csv_name(name)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerows(rows)
        manifest["tables"][name] = {"rows": len(rows), "sha256": sha256_file(path)}
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Генератор retail_small")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True, help="Каталог датасета (вне git)")
    args = parser.parse_args()
    tables = generate(args.seed)
    manifest = write_dataset(tables, args.out, args.seed)
    total = sum(t["rows"] for t in manifest["tables"].values())
    print(f"case={manifest['case']} seed={args.seed} версия={VERSION} строк={total}")
    for name, info in manifest["tables"].items():
        print(f"  {name}: {info['rows']} строк, sha256 {info['sha256'][:12]}…")


if __name__ == "__main__":
    main()
