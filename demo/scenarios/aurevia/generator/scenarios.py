"""Расчёт метрик на срезах и проверка обязательных сценариев (раздел 12 ТЗ)."""
from __future__ import annotations

import numpy as np

from . import metrics as M
from .model import AUG26, JAN26

AUG25 = AUG26 - 12
JUL26, JUL25 = AUG26 - 1, AUG26 - 13
YTD26 = list(range(JAN26, AUG26 + 1))
YTD25 = [t - 12 for t in YTD26]
Q3_26, Q3_25 = [JUL26, AUG26], [JUL25, AUG25]


class Cube:
    """Агрегаты по срезам поверх массивов модели (те же данные, что грузятся в базу)."""

    def __init__(self, m):
        self.m = m
        self.ncat = len(m.cats)
        self._pres_cache = {}

    # маски
    def outlets(self, zone=None, fd=None, channel=None, territory=None, city=None):
        m = self.m
        mask = np.ones(m.n_out, bool)
        if zone is not None:
            mask &= m.o_zone == zone
        if fd is not None:
            mask &= m.o_fd == fd
        if channel is not None:
            mask &= m.o_ch == channel
        if territory is not None:
            mask &= m.o_terr == territory
        if city is not None:
            mask &= m.o_city == city
        return mask

    def pairs(self, omask, skus=None, cats=None):
        m = self.m
        mask = omask[m.p_out]
        if skus is not None:
            mask &= np.isin(m.p_sku, skus)
        if cats is not None:
            mask &= np.isin(m.p_cat, cats)
        return mask

    # суммы
    def brand(self, pmask, ts):
        m = self.m
        s = u = n = 0.0
        for t in ts:
            s += m.R[:, t][pmask].sum()
            ut = m.U[:, t][pmask]
            u += ut.sum()
            n += (ut > 0).sum()
        return s, u, n

    def market(self, omask, cats, ts):
        return self.m.market[omask][:, cats][:, :, ts].sum()

    def wd_parts(self, omask, pmask, cats, ts):
        m = self.m
        num = den = 0.0
        idx = m.p_out * self.ncat + m.p_cat
        for t in ts:
            sold = pmask & (m.U[:, t] > 0)
            pres = np.bincount(idx[sold], minlength=m.n_out * self.ncat).reshape(m.n_out, -1) > 0
            mk = m.market[:, :, t]
            num += (mk * pres)[omask][:, cats].sum()
            den += mk[omask][:, cats].sum()
        return num, den

    # метрики среза за период
    def kpi(self, omask, skus=None, cats=None, ts=YTD26):
        """cats — категории знаменателя доли/WD: категории SKU среза или все категории."""
        pm = self.pairs(omask, skus=skus, cats=cats)
        s, u, n = self.brand(pm, ts)
        if skus is not None:
            dcats = sorted(set(self.m.p_cat[np.isin(self.m.p_sku, skus)]))
        elif cats is not None:
            dcats = list(cats)
        else:
            dcats = list(range(self.ncat))
        mk = self.market(omask, dcats, ts)
        wn, wdn = self.wd_parts(omask, pm, dcats, ts)
        return {"sellout": s, "volume": u, "pairs": n, "market": mk,
                "share": float(M.market_share(s, mk)), "wd": float(M.weighted_distribution(wn, wdn)),
                "velocity": float(M.velocity(u, n))}

    def yoy(self, omask, ts_cur, ts_prev, **kw):
        c, p = self.kpi(omask, ts=ts_cur, **kw), self.kpi(omask, ts=ts_prev, **kw)
        return {
            "sellout": float(M.growth(c["sellout"], p["sellout"])),
            "volume": float(M.growth(c["volume"], p["volume"])),
            "velocity": float(M.growth(c["velocity"], p["velocity"])),
            "market_share": float(M.delta_pp(c["share"], p["share"])),
            "wd": float(M.delta_pp(c["wd"], p["wd"])),
            "cur": c, "prev": p,
        }


def _r(x, n=2):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), n)


def evaluate(model, cfg) -> list[dict]:
    """Возвращает список сценариев с expected/actual/passed."""
    cb = Cube(model)
    thr = cfg["metrics"]["trend_threshold_pp"]
    res = []

    # ---------------- Commercial Director: зоны A–D
    for sid, sc in cfg["zone_scenarios"].items():
        om = cb.outlets(zone=sc["zone"])
        aug = cb.yoy(om, [AUG26], [AUG25])
        jul = cb.yoy(om, [JUL26], [JUL25])
        q3 = cb.yoy(om, Q3_26, Q3_25)
        act, ok = {}, True
        for met, (sign, arr) in sc["expect"].items():
            kind = "growth" if met in ("sellout", "volume") else "delta"
            v_aug, v_jul, v_q3 = aug[met], jul[met], q3[met]
            t_pp = float(M.trend(v_aug, v_jul, kind))
            a = M.arrow(t_pp, thr["growth"] if kind == "growth" else thr[met])
            unit = 100 if kind == "growth" else 1
            passed = (np.sign(v_aug) == sign) and (np.sign(v_q3) == sign) and a == arr
            ok &= bool(passed)
            act[met] = {"aug26_yoy": _r(v_aug * unit), "jul26_yoy": _r(v_jul * unit), "q3_26_yoy": _r(v_q3 * unit),
                        "trend_pp": _r(t_pp), "arrow": a, "passed": bool(passed)}
        # локальность: разброс территорий и (для Юга) ≥2 территории с Sell-out YoY ≥ 0
        terrs = sorted(set(model.o_terr[om]))
        ty = {t: cb.yoy(cb.outlets(territory=t), [AUG26], [AUG25])["sellout"] * 100 for t in terrs}
        spread = max(ty.values()) - min(ty.values())
        loc_ok = spread >= cfg["territory_spread_pp"]
        act["territory_sellout_yoy_aug26"] = {k: _r(v, 1) for k, v in ty.items()}
        act["territory_spread_pp"] = _r(spread, 1)
        if sid == "A":
            nonneg = sum(v >= 0 for v in ty.values())
            act["territories_nonnegative"] = nonneg
            loc_ok &= nonneg >= 2
        act["monthly_sellout_yoy_2026"] = [
            _r(cb.yoy(om, [t], [t - 12])["sellout"] * 100, 1) for t in YTD26]
        act["locality_passed"] = bool(loc_ok)
        ok &= bool(loc_ok)
        res.append({"scenario_id": sid, "scenario_name": sc["name"], "dashboard": "Commercial Director",
                    "scope": {"zone": sc["zone"], "focus": sc["focus"], "weights": sc["weights"],
                              "rule": {"period": "2026-01..2026-08", "curve": sc["shape"],
                                       "target_sellout_yoy": sc["target_sellout"],
                                       "mu_by_month": [_r(x, 3) for x in model.mu[sid]]}},
                    "period": "Август 2026 (знак — также Q3 2026)",
                    "expected": {k: {"sign": "+" if v[0] > 0 else "−", "arrow": v[1]} for k, v in sc["expect"].items()}
                    | {"territory_spread_pp_min": cfg["territory_spread_pp"]}
                    | ({"territories_nonnegative_min": 2} if sid == "A" else {}),
                    "actual": act, "passed": bool(ok)})

    # ---------------- Центр и Северо-Запад: умеренный рост
    for z in cfg["balancing_zones"]:
        om = cb.outlets(zone=z)
        aug, q3 = cb.yoy(om, [AUG26], [AUG25]), cb.yoy(om, Q3_26, Q3_25)
        ok = aug["sellout"] > 0 and q3["sellout"] > 0
        res.append({"scenario_id": f"CD-{z}", "scenario_name": f"{z}: умеренный рост", "dashboard": "Commercial Director",
                    "scope": {"zone": z, "rule": {"period": "2026-01..2026-08", "curve": "равномерный множитель, выравнивающий бренд",
                                                  "mu_by_month": [_r(x, 3) for x in model.mu["balancing"]]}},
                    "period": "Август 2026 и Q3 2026", "expected": {"sellout": {"sign": "+"}},
                    "actual": {"sellout": {"aug26_yoy": _r(aug["sellout"] * 100), "q3_26_yoy": _r(q3["sellout"] * 100)}},
                    "passed": bool(ok)})

    # ---------------- Price / Volume
    pv = cfg["price_volume"]
    allo = cb.outlets()
    a, y = cb.yoy(allo, [AUG26], [AUG25]), cb.yoy(allo, YTD26, YTD25)
    ok = all(pv["sellout"][0] <= r["sellout"] <= pv["sellout"][1] and pv["volume"][0] <= r["volume"] <= pv["volume"][1]
             for r in (a, y))
    res.append({"scenario_id": "PV", "scenario_name": "Price/Volume: рост денег при падении штук", "dashboard": "Commercial Director",
                "scope": {"brand": cfg["brand"], "rule": {"price_index": cfg["price_index"]}},
                "period": "Август 2026 и YTD 2026",
                "expected": {"sellout_yoy_pct": [x * 100 for x in pv["sellout"]], "volume_yoy_pct": [x * 100 for x in pv["volume"]]},
                "actual": {"aug26": {"sellout": _r(a["sellout"] * 100), "volume": _r(a["volume"] * 100)},
                           "ytd26": {"sellout": _r(y["sellout"] * 100), "volume": _r(y["volume"] * 100)}},
                "passed": bool(ok)})

    # ---------------- Commercial Excellence (YTD 2026 к YTD 2025)
    ce = cfg["ce_scenarios"]
    derma = [model.cat_idx["Дермокосметика"]]
    derma_skus = model.skus.index[model.skus.cat == derma[0]].to_numpy()

    def ce_row(sid, scope, expected, act, ok):
        res.append({"scenario_id": sid, "scenario_name": ce[sid]["name"], "dashboard": "Commercial Excellence",
                    "scope": scope, "period": "YTD 2026 (янв–авг) к YTD 2025", "expected": expected,
                    "actual": act, "passed": bool(ok)})

    def fmt(r):
        return {"wd_ytd26_pct": _r(r["cur"]["wd"] * 100), "wd_delta_pp": _r(r["wd"]),
                "velocity_yoy_pct": _r(r["velocity"] * 100), "share_ytd26_pct": _r(r["cur"]["share"] * 100, 3),
                "share_delta_pp": _r(r["market_share"], 3), "sellout_yoy_pct": _r(r["sellout"] * 100)}

    om = cb.outlets(fd=ce["E"]["fd"], channel=2)
    r = cb.yoy(om, YTD26, YTD25, skus=derma_skus)
    ce_row("E", {"federal_district": ce["E"]["fd"], "channel": "Аптеки", "category": "Дермокосметика",
                 "rule": {"from": "2026-01", "add_pharmacies_share": ce["E"]["add_share"],
                          "velocity_new": model.knobs["E_new"], "velocity_old": model.knobs["E_old"]}},
           {"wd_delta_pp": "> 0", "velocity_yoy": "< 0", "share_delta_pp": "< 0"}, fmt(r),
           r["wd"] > 0 and r["velocity"] < 0 and r["market_share"] < 0)

    om = cb.outlets(fd=ce["F"]["fd"])
    fsk = model.f_skus
    r = cb.yoy(om, YTD26, YTD25, skus=fsk)
    ce_row("F", {"federal_district": ce["F"]["fd"], "category": "Уход за волосами",
                 "skus": list(model.skus.sku_id[fsk]), "rule": {"from": "2026-01", "velocity_mult": model.knobs["F_mult"]}},
           {"wd_ytd26_pct": f"≤ {ce['F']['wd_max'] * 100:.0f}", "velocity_yoy_pct": "> 10", "share_delta_pp": "> 0"}, fmt(r),
           r["cur"]["wd"] <= ce["F"]["wd_max"] and r["velocity"] > 0.10 and r["market_share"] > 0)

    om = cb.outlets(channel=2)
    r = cb.yoy(om, YTD26, YTD25, skus=derma_skus)
    ce_row("G", {"geography": "Россия", "channel": "Аптеки", "category": "Дермокосметика",
                 "rule": {"from": "2026-01", "add_pharmacies_share_outside_siberia": ce["G"]["add_share"],
                          "velocity_new": model.knobs["G_new"], "velocity_old": model.knobs["G_old"]}},
           {"wd_delta_pp": "> 0", "velocity_yoy": "> 0", "share_delta_pp": "> 0"}, fmt(r),
           r["wd"] > 0 and r["velocity"] > 0 and r["market_share"] > 0)

    allo = cb.outlets()
    hero = [model.hero]
    face = [model.cat_idx["Уход за лицом"]]
    face_other = model.skus.index[(model.skus.cat == face[0]) & (model.skus.index != model.hero)].to_numpy()
    rh = cb.yoy(allo, YTD26, YTD25, skus=hero)
    rf = cb.yoy(allo, YTD26, YTD25, cats=face)
    ro = cb.yoy(allo, YTD26, YTD25, skus=face_other)
    # доля Hero в продажах Ухода за лицом 2024–2025
    hs = cb.brand(cb.pairs(allo, skus=hero), range(0, 24))[0] / cb.brand(cb.pairs(allo, cats=face), range(0, 24))[0]
    act = fmt(rh) | {"face_sellout_yoy_pct": _r(rf["sellout"] * 100), "face_ex_hero_sellout_yoy_pct": _r(ro["sellout"] * 100),
                     "hero_share_of_face_2024_25_pct": _r(hs * 100)}
    ok = (rh["wd"] >= -2 and rh["cur"]["wd"] >= 0.70 and -0.30 <= rh["velocity"] <= -0.20
          and rf["sellout"] < 0 and ro["sellout"] > 0 and 0.30 <= hs <= 0.35)
    ce_row("H", {"sku": cfg["hero_sku"], "sku_name": cfg["skus"][cfg["hero_sku"]][0], "geography": "Россия",
                 "rule": {"from": "2026-01", "velocity_mult": model.knobs["H_mult"]}},
           {"wd_delta_pp": "≥ −2", "wd_ytd26_pct": "≥ 70", "velocity_yoy_pct": "−30…−20",
            "face_sellout_yoy": "< 0", "face_ex_hero_sellout_yoy": "> 0", "hero_share_of_face_2024_25_pct": "30…35"}, act, ok)
    return res


def adjust(model, results, log=print) -> bool:
    """Корректировка сценарных множителей после провала. Возвращает True, если что-то изменено."""
    k = model.knobs
    changed = False
    by = {r["scenario_id"]: r for r in results}
    for sid in ("A", "B", "C", "D"):
        r = by[sid]
        if r["passed"]:
            continue
        tg = k["targets"][sid]
        for met in ("sellout", "volume", "market_share"):
            a = r["actual"][met]
            if not a["passed"]:
                # усиливаем последний шаг кривой (август к июлю) — стрелка/знак
                step = 0.01 if a["arrow"] != r["expected"][met]["arrow"] else 0.0
                exp_arrow = r["expected"][met]["arrow"]
                if step:
                    tg[-1] += step if exp_arrow == "up" else -step
                    changed = True
        if not r["actual"]["locality_passed"]:
            sc = model.cfg["zone_scenarios"][sid]
            sc["weights"]["territory"][1] *= 0.7
            changed = True
    h = by["H"]
    if not h["passed"]:
        a = h["actual"]
        v = a["velocity_yoy_pct"]
        if v > -20 or a["face_sellout_yoy_pct"] >= 0:
            k["H_mult"] -= 0.02
            changed = True
        elif v < -30:
            k["H_mult"] += 0.02
            changed = True
        if a["face_ex_hero_sellout_yoy_pct"] <= 0:
            k["H_face_other"] *= 1.02
            changed = True
        hs = a["hero_share_of_face_2024_25_pct"]
        if not 30 <= hs <= 35:
            model.cfg["brand_model"]["hero_share_of_face"] = 0.325
    e = by["E"]
    if not e["passed"]:
        a = e["actual"]
        if a["velocity_yoy_pct"] >= 0:
            k["E_new"] *= 0.9
        if a["share_delta_pp"] >= 0:
            k["E_old"] *= 0.95
        changed = True
    f = by["F"]
    if not f["passed"]:
        k["F_mult"] += 0.05
        changed = True
    g = by["G"]
    if not g["passed"]:
        k["G_old"] += 0.03
        changed = True
    pv = by["PV"]
    if not pv["passed"]:
        vol = min(pv["actual"]["aug26"]["volume"], pv["actual"]["ytd26"]["volume"])
        vol_hi = max(pv["actual"]["aug26"]["volume"], pv["actual"]["ytd26"]["volume"])
        if vol_hi > -2:
            k["brand_target"] -= 0.004
        elif vol < -4:
            k["brand_target"] += 0.004
        changed = True
    for z in model.cfg["balancing_zones"]:
        if not by[f"CD-{z}"]["passed"]:
            k["brand_target"] += 0.005
            changed = True
    if changed:
        log(f"  корректировка: H={k['H_mult']:.3f} face_other={k['H_face_other']:.3f} E=({k['E_new']:.2f},{k['E_old']:.2f}) "
            f"F={k['F_mult']:.2f} G_old={k['G_old']:.2f} brand_target={k['brand_target']:.3f}")
    return changed
