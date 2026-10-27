"""Разведка модели без базы: neral run larch_valley probe — строит датасет и печатает объёмы и сюжетные срезы.
Нужна для подгонки параметров config.yaml; база не используется."""
from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from . import model


def main(argv=None):
    cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text())
    t0 = time.time()
    ds, scale, it = model.calibrate(cfg, cfg["seed"])
    print(f"подгонка: {it} итераций, множители {({str(k): round(v, 3) for k, v in scale.items()})}")
    t = ds.tables
    print(f"сборка модели {time.time() - t0:.1f} с")
    for k, v in t.items():
        print(f"  {k:18s} {len(v):>9,}")
    items = t["dim_item"].merge(t["dim_object"][["object", "direction"]], on="object")
    s = t["fact_sale"].merge(items, on="item_id")
    s["d"] = pd.to_datetime(s["d"])

    def rev(day, direction=None):
        x = s[s.d == pd.Timestamp(day)]
        if direction:
            x = x[x.direction == direction]
        return x.amount.sum()

    for day in (date(2026, 6, 14), date(2026, 1, 25)):
        ly = day - timedelta(days=364)
        print(f"\n{day}: выручка {rev(day) / 1e6:.2f} млн, прошлый год {rev(ly) / 1e6:.2f} млн "
              f"({(rev(day) / max(rev(ly), 1) - 1) * 100:+.1f}%)")
        plan = t["fact_plan"]
        p = plan[plan.d == day].amount.sum()
        print(f"  план {p / 1e6:.2f} млн ({(rev(day) / max(p, 1) - 1) * 100:+.1f}%)")
        for dr in cfg["directions"]:
            print(f"  {dr:8s} {rev(day, dr) / 1e6:6.2f}  LY {rev(ly, dr) / 1e6:6.2f}")
    plan = t["fact_plan"].copy()
    plan["d"] = pd.to_datetime(plan["d"])
    for a, b in (("2026-05-01", "2026-06-14"), ("2025-12-01", "2026-01-25")):
        f = s[(s.d >= a) & (s.d <= b)].amount.sum()
        p = plan[(plan.d >= a) & (plan.d <= b)].amount.sum()
        print(f"сезон {a}…{b}: факт {f / 1e6:.1f} млн, план {p / 1e6:.1f} млн, {f / p * 100:.0f}% плана")
    fn = s[s.direction == "fnb"]
    for a, b in (("2026-06-08", "2026-06-14"), ("2025-06-09", "2025-06-15")):
        x = fn[(fn.d >= a) & (fn.d <= b)]
        print(f"ресторан и кафе {a}…{b}: чеков {len(x)}, средний чек {x.amount.mean():.0f}")
    # бассейн: пиковая загрузка по дням
    ss = t["fact_session"]
    pool = ss[ss.object == "pool"]
    print("\nбассейн, пик одновременно / 180:")
    for day in [date(2026, 6, k) for k in range(5, 15)] + [date(2025, 6, 15)]:
        x = pool[pool.d == day]
        peak = max(((x.t_in <= h + 0.5) & (x.t_out > h + 0.5)).sum() for h in range(9, 20)) if len(x) else 0
        print(f"  {day}: посещений {len(x):4d}, пик {peak:4d} = {peak / 180 * 100:5.0f}%")
    st = t["fact_start"]
    print(f"\nстарты 14.06.2026: {len(st[st.d == date(2026, 6, 14)])}")
    c = t["fact_contact"]
    c["d"] = pd.to_datetime(c["d"])
    w = c[(c.d >= "2026-05-18") & (c.d <= "2026-06-14")]
    print(f"\nобращения 18.05–14.06: {len(w)}, источник известен {w.channel.notna().mean() * 100:.0f}%")
    print(w.groupby(w.channel.fillna("unknown")).agg(n=("contact_id", "size"), lead=("lead", "sum"),
                                                     paid=("guest_id", "count")))
    ac = t["fact_ad_cost"]
    ac["d"] = pd.to_datetime(ac["d"])
    aw = ac[(ac.d >= "2026-05-18") & (ac.d <= "2026-06-14")]
    print(aw.groupby("channel").cost.sum().round(-3))


if __name__ == "__main__":
    main()
