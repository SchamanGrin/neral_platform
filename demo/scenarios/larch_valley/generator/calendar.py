"""Календарь курорта: дни, праздники, погода (максимум дня, снег), сезоны и дни работы объектов, прогноз."""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd


def _md(d: pd.Timestamp | date) -> str:
    return f"{d.month:02d}-{d.day:02d}"


def in_window(md: str, lo: str, hi: str) -> bool:
    """md ('MM-DD') в окне [lo, hi]; lo > hi — окно через Новый год."""
    return lo <= md <= hi if lo <= hi else (md >= lo or md <= hi)


def season(d, cfg) -> str:
    md = _md(d)
    for key in ("summer", "winter"):
        s = cfg["seasons"][key]
        if in_window(md, s["from"], s["to"]):
            return key
    return "shoulder"


def season_start(d, cfg) -> date:
    """Первый день текущего сезона (для межсезонья — начало межсезонья не нужно: None)."""
    d = pd.Timestamp(d).date()
    key = season(d, cfg)
    if key == "shoulder":
        return None
    m, dd = map(int, cfg["seasons"][key]["from"].split("-"))
    start = date(d.year, m, dd)
    return start if start <= d else date(d.year - 1, m, dd)


def is_open(obj: dict, d) -> bool:
    return in_window(_md(d), obj["open"][0], obj["open"][1])


def build(cfg: dict, rng: np.random.Generator) -> pd.DataFrame:
    start = pd.Timestamp(cfg["start"])
    end = pd.Timestamp(cfg["end"]) + timedelta(days=cfg["weather_tail_days"])
    days = pd.date_range(start, end, freq="D")
    w = cfg["weather"]
    doy = days.dayofyear.to_numpy()
    clim = w["mean_c"] + w["amp_c"] * np.cos(2 * np.pi * (doy - w["peak_doy"]) / 365.25)
    eps = np.zeros(len(days))
    shocks = rng.normal(0, w["sigma_c"], len(days))
    for i in range(1, len(days)):
        eps[i] = w["ar"] * eps[i - 1] + shocks[i] * np.sqrt(1 - w["ar"] ** 2)
    temp = clim + eps
    for o in w["overrides"]:
        m = (days >= o["from"]) & (days <= o["to"])
        temp[m] = o["temp"] + rng.normal(0, 0.6, m.sum())
    snow = pd.Series(temp).rolling(7, min_periods=1).mean().to_numpy() < w["snow_from_c"]
    hol = set(cfg["holidays"])
    cal = pd.DataFrame({
        "d": days.date,
        "dow": days.dayofweek + 1,
        "is_weekend": days.dayofweek >= 5,
        "is_holiday": [_md(x) in hol for x in days],
        "temp_c": np.round(temp, 1),
        "snow": snow,
        "season": [season(x, cfg) for x in days],
    })
    return cal


def forecast(cal: pd.DataFrame, cfg: dict, rng: np.random.Generator) -> pd.DataFrame:
    """Прогноз на 7 дней вперёд от каждого дня данных: факт + ошибка, растущая с горизонтом."""
    end = pd.Timestamp(cfg["end"]).date()
    temp = dict(zip(cal.d, cal.temp_c))
    rows = []
    for d in cal.d:
        if d > end + timedelta(days=1):
            break
        for h in range(1, 8):
            t = d + timedelta(days=h)
            if t in temp:
                rows.append((d, t, round(temp[t] + rng.normal(0, cfg["weather"]["forecast_sigma_c"] * np.sqrt(h) / 2), 1)))
    return pd.DataFrame(rows, columns=["issued", "target", "temp_c"])
