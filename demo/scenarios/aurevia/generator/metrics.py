"""Контракт метрик (раздел 11 ТЗ). Чистые функции — их же покрывают unit-тесты."""
from __future__ import annotations

import numpy as np

CONTRACT = {
    "sell_out": {"formula": "Σ brand_sales_rub", "display": "₽, Growth YoY %, стрелка"},
    "volume": {"formula": "Σ brand_units", "display": "шт, Growth YoY %, стрелка"},
    "market_share": {
        "formula": "Σ brand_sales_rub / Σ market_sales_rub",
        "denominator": "рынок тех же точек, месяцев и категорий среза; при фильтре по подкатегории/SKU — рынок всей их категории",
        "display": "%, Δ YoY п.п., стрелка"},
    "weighted_distribution": {
        "formula": "Σ_{m,o,c∈C(S)} M[o,c,m]·1[∃ s∈S∩c: units[o,s,m]>0] / Σ_{m,o,c∈C(S)} M[o,c,m]",
        "relevant_outlets": "точки среза с market_sales_rub категории > 0",
        "presence": "SKU представлен в точке в месяце = есть строка в fact_brand_sales_monthly",
        "display": "%, Δ YoY п.п., стрелка"},
    "velocity": {
        "formula": "Σ brand_units / число пар «точка × SKU» с продажами, просуммированное по месяцам периода",
        "display": "шт / SKU-точку / месяц, Growth YoY %, стрелка"},
    "yoy": {"growth": "текущий период / тот же период прошлого года − 1 (Sell-out, Volume, Velocity)",
            "delta": "текущее значение − значение год назад, п.п. (Market Share, WD)"},
    "short_term_trend": {
        "growth": "T = Growth YoY(M) − Growth YoY(M−1)",
        "delta": "T = Δ YoY(M) − Δ YoY(M−1)",
        "arrow": "↑ при T > +порог, ↓ при T < −порог, иначе →",
        "period_arrow": "для Quarter, YTD, MAT — тренд последнего месяца периода"},
    "periods": {"month": "календарный месяц", "quarter": "календарный квартал по фактическим месяцам",
                "ytd": "январь – выбранный месяц", "mat": "12 месяцев, включая выбранный",
                "yoy_base": "тот же набор календарных месяцев годом ранее"},
}


def ratio(num, den):
    num = np.asarray(num, dtype=float)
    den = np.asarray(den, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(den > 0, num / np.where(den > 0, den, 1), np.nan)


def market_share(brand_rub, market_rub):
    return ratio(brand_rub, market_rub)


def weighted_distribution(market_with_presence, market_total):
    """WD = Σ M·1[presence] / Σ M. Числитель и знаменатель аддитивны, агрегировать суммами."""
    return ratio(market_with_presence, market_total)


def velocity(units, selling_pairs):
    """Штук на пару «точка × SKU» с продажами на месяц (пары суммируются по месяцам периода)."""
    return ratio(units, selling_pairs)


def growth(cur, prev):
    return ratio(cur, prev) - 1.0


def delta_pp(cur, prev):
    """Разница долей в п.п. (доли на входе — в долях единицы)."""
    return (np.asarray(cur, dtype=float) - np.asarray(prev, dtype=float)) * 100.0


def trend(cur_yoy, prev_yoy, kind: str):
    """T в п.п.: для growth — разница темпов (доли → п.п.), для delta — разница Δ (уже в п.п.)."""
    if kind == "growth":
        return (np.asarray(cur_yoy, dtype=float) - np.asarray(prev_yoy, dtype=float)) * 100.0
    return np.asarray(cur_yoy, dtype=float) - np.asarray(prev_yoy, dtype=float)


def arrow(t_pp: float, threshold_pp: float) -> str:
    if t_pp > threshold_pp:
        return "up"
    if t_pp < -threshold_pp:
        return "down"
    return "flat"
