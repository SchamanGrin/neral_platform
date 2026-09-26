"""Unit-тесты формул контракта метрик: WD, Velocity, YoY и short-term trend."""
import math

import numpy as np
import pytest

from scenarios.aurevia.generator import metrics as M


def test_wd_single_sku_is_category_market_share_of_selling_outlets():
    # 3 точки, рынок категории 100/300/600; SKU продавался в 1-й и 3-й
    market = np.array([100.0, 300.0, 600.0])
    sold = np.array([True, False, True])
    assert M.weighted_distribution((market * sold).sum(), market.sum()) == pytest.approx(0.7)


def test_wd_is_additive_across_months_not_average_of_months():
    # месяц 1: WD = 50/100; месяц 2: WD = 900/900 → период: 950/1000, а не среднее 0,75
    num = np.array([50.0, 900.0])
    den = np.array([100.0, 900.0])
    assert M.weighted_distribution(num.sum(), den.sum()) == pytest.approx(0.95)
    assert M.weighted_distribution(num.sum(), den.sum()) != pytest.approx(np.mean(num / den))


def test_wd_set_of_skus_counts_outlet_once_per_category():
    # два SKU одной категории в одной точке — рынок точки учитывается один раз
    market = {("o1", "face"): 200.0, ("o2", "face"): 800.0}
    sales = {("o1", "SKU1"), ("o1", "SKU2")}
    present = {("o1", "face")}
    num = sum(v for k, v in market.items() if k in present)
    assert len(sales) == 2
    assert M.weighted_distribution(num, sum(market.values())) == pytest.approx(0.2)


def test_wd_zero_market_is_nan():
    assert math.isnan(float(M.weighted_distribution(0.0, 0.0)))


def test_velocity_units_per_selling_pair_summed_over_months():
    # месяц 1: 10 шт в 2 парах; месяц 2: 20 шт в 3 парах → 30 / 5 = 6
    assert M.velocity(10 + 20, 2 + 3) == pytest.approx(6.0)


def test_velocity_is_not_average_of_monthly_velocities():
    v = M.velocity(10 + 20, 2 + 3)
    assert v != pytest.approx(np.mean([10 / 2, 20 / 3]))


def test_growth_and_delta():
    assert M.growth(110.0, 100.0) == pytest.approx(0.10)
    assert M.delta_pp(0.045, 0.040) == pytest.approx(0.5)


def test_trend_growth_in_pp_and_arrows():
    # Growth YoY: июль −9%, август −5% → T = +4 п.п. → ↑
    t = M.trend(-0.05, -0.09, "growth")
    assert t == pytest.approx(4.0)
    assert M.arrow(t, 0.5) == "up"
    assert M.arrow(M.trend(0.04, 0.07, "growth"), 0.5) == "down"
    assert M.arrow(M.trend(0.050, 0.048, "growth"), 0.5) == "flat"


def test_trend_delta_uses_pp_difference():
    # Δ доли: июль −0,70 п.п., август −0,98 п.п. → T = −0,28 п.п.
    t = M.trend(-0.98, -0.70, "delta")
    assert t == pytest.approx(-0.28)
    assert M.arrow(t, 0.1) == "down"
    assert M.arrow(t, 0.5) == "flat"


def test_arrow_threshold_is_strict():
    assert M.arrow(0.5, 0.5) == "flat"
    assert M.arrow(-0.5, 0.5) == "flat"
    assert M.arrow(0.5001, 0.5) == "up"
