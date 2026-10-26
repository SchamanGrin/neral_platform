"""Unit-тесты модели сценария: детерминизм и сюжет в данных до загрузки в базу."""
from pathlib import Path

import numpy as np
import yaml

from scenarios.larch_valley.generator import model  # noqa — в скелете larch_valley заменяет neral new

CFG = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text())


def test_same_seed_same_data():
    a = model.build(CFG, np.random.default_rng(1)).sales
    b = model.build(CFG, np.random.default_rng(1)).sales
    assert a.equals(b)


def test_story_region_declines_in_second_year():
    s = model.build(CFG, np.random.default_rng(CFG["seed"]))
    df = s.sales.merge(s.stores, on="store_id").merge(s.regions, on="region_id")
    df["year"] = [m.year for m in df.month_start]
    by = df.groupby(["region_name", "year"]).revenue.sum().unstack()
    yoy = by.iloc[:, 1] / by.iloc[:, 0] - 1
    for region, mult in CFG["stories"].items():
        assert yoy[region] < 0 < yoy.drop(region).min(), (region, mult, yoy.to_dict())
