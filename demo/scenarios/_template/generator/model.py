"""Модель сценария: измерения и факт «месяц × магазин × категория». Все числа — из config.yaml, случайность —
только из переданного генератора (один seed — те же данные)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass
class Dataset:
    regions: pd.DataFrame
    stores: pd.DataFrame
    categories: pd.DataFrame
    sales: pd.DataFrame


def months(cfg: dict) -> list[pd.Timestamp]:
    return list(pd.date_range(cfg["start_month"], periods=cfg["months"], freq="MS"))


def build(cfg: dict, rng: np.random.Generator) -> Dataset:
    regions = pd.DataFrame({"region_id": range(1, len(cfg["regions"]) + 1),
                            "region_name": [r["name"] for r in cfg["regions"]]})
    rows = []
    for rid, r in enumerate(cfg["regions"], 1):
        for k in range(1, r["stores"] + 1):
            rows.append({"store_id": len(rows) + 1, "store_name": f"{r['name']} — магазин {k}", "region_id": rid,
                         "base": r["base_revenue"] * rng.lognormal(0, cfg["store_sigma"])})
    stores = pd.DataFrame(rows)
    cats = pd.DataFrame({"category_id": range(1, len(cfg["categories"]) + 1),
                         "category_name": list(cfg["categories"]), "share": list(cfg["categories"].values())})

    region_name = dict(zip(regions.region_id, regions.region_name))
    out = []
    for t, m in enumerate(months(cfg)):
        year = t // 12
        season = cfg["seasonality"][m.month - 1]
        growth = (1 + cfg["growth_per_year"]) ** (t / 12)
        check = cfg["avg_check"] * (1 + cfg["check_inflation_per_year"]) ** (t / 12)
        for s in stores.itertuples():
            story = cfg["stories"].get(region_name[s.region_id], 1.0) if year >= 1 else 1.0
            for c in cats.itertuples():
                rev = s.base * c.share * season * growth * story * rng.lognormal(0, cfg["noise_sigma"])
                chk = max(1, int(round(rev / (check * rng.lognormal(0, cfg["noise_sigma"] / 2)))))
                out.append((m.date(), s.store_id, c.category_id, round(rev, 2), chk))
    sales = pd.DataFrame(out, columns=["month_start", "store_id", "category_id", "revenue", "checks"])
    return Dataset(regions, stores.drop(columns="base"), cats.drop(columns="share"), sales)


def checks(ds: Dataset, cfg: dict) -> list[dict]:
    """Проверки модели до загрузки: полнота грейна и положительность значений."""
    n_expected = cfg["months"] * len(ds.stores) * len(ds.categories)
    return [
        {"check_id": "MODEL_grain", "check_name": "Факт полный: месяц × магазин × категория", "expected": n_expected,
         "actual": len(ds.sales), "passed": len(ds.sales) == n_expected},
        {"check_id": "MODEL_positive", "check_name": "Выручка и чеки положительны", "expected": "> 0",
         "actual": f"мин. выручка {ds.sales.revenue.min():.0f}, мин. чеков {ds.sales.checks.min()}",
         "passed": bool((ds.sales.revenue > 0).all() and (ds.sales.checks > 0).all())},
    ]
