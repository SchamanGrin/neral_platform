"""Модель продаж: рынок, ассортимент, ожидаемый спрос, калибровка, сценарии, выборка.

Всё считается в памяти на уровне пар «точка бренда × SKU» × 32 месяца (~0,5 млн пар),
поэтому калибровка и итерации сценариев не требуют перезагрузки базы.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

T = 32
JAN26 = 24
AUG26 = 31


def year_of(t):
    return 2024 + np.asarray(t) // 12


@dataclass
class Model:
    cfg: dict
    dims: object
    rng: np.random.Generator
    knobs: dict = field(default_factory=dict)

    # ------------------------------------------------------------ справочники
    def prepare(self):
        cfg, d = self.cfg, self.dims
        self.cats = cfg["categories"]
        self.cat_idx = {c: i for i, c in enumerate(self.cats)}
        sk = pd.DataFrame([{"sku_id": k, "sku_name": v[0], "category": v[1], "subcategory": v[2],
                            "base_price": float(v[3]), "rel_velocity": float(v[4])} for k, v in cfg["skus"].items()])
        sk["cat"] = sk.category.map(self.cat_idx)
        self.skus = sk
        self.n_sku = len(sk)
        self.hero = int(sk.index[sk.sku_id == cfg["hero_sku"]][0])
        self.f_skus = sk.index[sk.sku_id.isin(cfg["scenario_f_skus"])].to_numpy()

        o = d.outlets
        cities = d.cities.set_index("city_id")
        self.n_out = len(o)
        self.o_city = o.city_id.to_numpy()
        self.o_ch = o.channel_id.to_numpy()
        self.o_ret = o.retailer_id.to_numpy()
        self.o_zone = o.city_id.map(cities.zone).to_numpy()
        self.o_fd = o.city_id.map(cities.federal_district).to_numpy()
        self.o_terr = o.territory_key.to_numpy()
        self.o_brand = o.is_brand.to_numpy()
        self.retcfg = {r["retailer_id"]: r for r in cfg["retailers"]}

        # сезонность
        prof = {k: np.asarray(v, float) / np.mean(v) for k, v in cfg["seasonality"].items()}
        smap = cfg["seasonality_map"]

        def profile(cat, sub):
            return smap.get(f"{cat}|{sub}") or smap.get(sub) or smap.get(f"category:{cat}") or "Базовый"

        self.sku_profile = [profile(r.category, r.subcategory) for r in sk.itertuples()]
        moy = np.arange(T) % 12
        self.sku_season = np.stack([prof[p][moy] for p in self.sku_profile])            # [sku, T]
        self.mkt_season = np.stack([prof[cfg["market_seasonality"][c]][moy] for c in self.cats])  # [cat, T]

    # ------------------------------------------------------------ рынок
    def build_market(self):
        cfg, d = self.cfg, self.dims
        mc = cfg["market"]
        cities = d.cities.set_index("city_id")
        size = np.array([self.retcfg[r]["size"] for r in self.o_ret])
        city_size = pd.Series(size).groupby(self.o_city).sum()
        K = (cities.population * cities.capacity * mc["per_capita_rub_month"])
        base = K.loc[self.o_city].to_numpy() * size / city_size.loc[self.o_city].to_numpy()
        w = np.zeros((self.n_out, len(self.cats)))
        for ch, cw in cfg["market_category_weights"].items():
            m = self.o_ch == int(ch)
            for c, v in cw.items():
                w[m, self.cat_idx[c]] = v
        self.has_market = w > 0                                                         # [o, c]
        g = np.ones((self.n_out, len(self.cats), T))
        g25 = 1 + mc["growth_2025"]
        g[:, :, 12:] = g25
        g26 = np.array([mc["growth_2026"].get(z, mc["growth_2026"]["default"]) for z in self.o_zone])
        add = np.zeros((self.n_out, len(self.cats)))
        for key, v in mc["growth_2026_addon"].items():
            ch, c = key.split("|")
            add[self.o_ch == int(ch), self.cat_idx[c]] += v
        g[:, :, JAN26:] = g25 * (1 + g26[:, None, None] + add[:, :, None])
        s = mc["noise_sigma"]
        noise = self.rng.lognormal(-s * s / 2, s, size=(self.n_out, len(self.cats), T))
        self.market_raw = (base[:, None, None] * w[:, :, None] * self.mkt_season[None] * g * noise) * self.has_market[:, :, None]
        self.market = self.market_raw
        ap = np.array([mc["avg_price"][c] for c in self.cats])
        chp = np.array([mc["avg_price_channel"][int(ch)] for ch in self.o_ch])
        yidx = (1 + mc["avg_price_index"]) ** (year_of(np.arange(T)) - 2024)
        self.market_price = chp[:, None, None] * ap[None, :, None] * yidx[None, None, :]

    # ------------------------------------------------------------ ассортимент и пары
    def build_assortment(self):
        cfg, rng = self.cfg, self.rng
        bm = cfg["brand_model"]
        sk = self.skus
        bo = np.flatnonzero(self.o_brand)
        nb = len(bo)
        # вход точки в бренд: большинство с января 2024, остальные равномерно позже
        entry = np.zeros(self.n_out, dtype=int)
        late = rng.random(nb) > bm["outlet_start_share"]
        entry[bo[late]] = rng.integers(1, T, size=late.sum())
        self.entry = entry

        # флаги: дерма в аптеке, наличие SKU сценария F
        pds = bm["pharmacy_derma_share"]
        pharm = self.o_ch[bo] == 2
        p_derma = np.array([pds.get(z, pds["default"]) for z in self.o_zone[bo]])
        self.has_derma = np.ones(self.n_out, bool)
        self.has_derma[bo] = ~pharm | (rng.random(nb) < p_derma)

        W = np.zeros((nb, self.n_sku))
        lo = np.zeros(nb, int)
        hi = np.zeros(nb, int)
        for i, r in enumerate(self.o_ret[bo]):
            rc = self.retcfg[r]
            W[i] = [rc["assort"].get(c, 0.0) for c in sk.category]
            lo[i], hi[i] = rc["sku"]
        W *= sk.rel_velocity.to_numpy()[None, :] ** 0.5
        derma = (sk.cat == self.cat_idx["Дермокосметика"]).to_numpy()
        W[np.ix_(~self.has_derma[bo], derma)] = 0
        # SKU сценария F — узкая дистрибуция
        fin = cfg["brand_model"]["f_skus_inclusion"]
        pf = np.array([fin.get(int(ch), fin.get(str(ch), 0)) for ch in self.o_ch[bo]])
        for j in self.f_skus:
            W[rng.random(nb) >= pf, j] = 0
        # размер ассортимента; аптекам оставляем запас на подключение дермы (E, G)
        hi_eff = np.where(self.o_ch[bo] == 2, hi - 3, hi)
        lo_eff = np.ceil(lo + bm["assortment_fill"] * (hi_eff - lo)).astype(int)
        n = rng.integers(lo_eff, hi_eff + 1)
        n = np.minimum(n, (W > 0).sum(1))
        keys = np.where(W > 0, np.log(rng.random(W.shape)) / np.where(W > 0, W, 1), -np.inf)
        face_ok = W[:, self.hero] > 0
        keys[face_ok & (self.o_ch[bo] != 3), self.hero] = np.inf   # Hero SKU — во всех точках розницы и аптек
        order = np.argsort(-keys, axis=1)
        take = np.arange(self.n_sku)[None, :] < n[:, None]
        rows = np.repeat(np.arange(nb), self.n_sku).reshape(nb, -1)
        p_out = bo[rows[take]]
        p_sku = order[take]
        kind = np.zeros(len(p_out), np.int8)          # 0 — базовый ассортимент
        start = entry[p_out].copy()

        # --- E и G: подключение дермы в аптеках с января 2026
        adds = []
        sib = self.o_fd == cfg["ce_scenarios"]["E"]["fd"]
        for tag, sc, geo_mask in (("E", cfg["ce_scenarios"]["E"], sib), ("G", cfg["ce_scenarios"]["G"], ~sib)):
            m_all = self.o_brand & (self.o_ch == 2) & geo_mask
            with_d = np.flatnonzero(m_all & self.has_derma)
            without = np.flatnonzero(m_all & ~self.has_derma)
            k = min(int(round(sc["add_share"] * len(with_d))), len(without))
            chosen = rng.choice(without, size=k, replace=False)
            wd = np.where(derma, sk.rel_velocity.to_numpy(), 0)
            for o in chosen:
                m = int(rng.integers(2, 4))
                js = rng.choice(self.n_sku, size=m, replace=False, p=wd / wd.sum())
                for j in js:
                    adds.append((o, j, 1 if tag == "E" else 2, max(JAN26, entry[o])))
        if adds:
            a = np.array(adds)
            p_out = np.r_[p_out, a[:, 0]]
            p_sku = np.r_[p_sku, a[:, 1]]
            kind = np.r_[kind, a[:, 2].astype(np.int8)]
            start = np.r_[start, a[:, 3]]
        self.p_out, self.p_sku, self.p_kind, self.p_start = p_out, p_sku, kind, start
        self.p_cat = sk.cat.to_numpy()[p_sku]
        self.n_pairs = len(p_out)
        self.avail = np.arange(T)[None, :] >= start[:, None]
        self.sku_range = {r: tuple(self.retcfg[r]["sku"]) for r in self.retcfg}

    # ------------------------------------------------------------ цены
    def build_prices(self):
        cfg, rng = self.cfg, self.rng
        pi = cfg["price_index"]
        zones = sorted(set(self.o_zone))
        self.zones = zones
        zi = {z: i for i, z in enumerate(zones)}
        idx = np.ones((len(zones), T))
        for z in zones:
            i25 = 1 + pi[2025].get(z, pi[2025]["default"])
            i26 = 1 + pi[2026].get(z, pi[2026]["default"])
            idx[zi[z], 12:] = i25
            idx[zi[z], JAN26:] = i25 * i26
        rets = sorted(self.retcfg)
        ri = {r: i for i, r in enumerate(rets)}
        pc = np.array([self.retcfg[r]["price"] for r in rets])
        s = cfg["price_noise_sigma"]
        noise = rng.lognormal(0, s, size=(len(rets), self.n_sku, T))
        base = self.skus.base_price.to_numpy()
        # цена[сеть, SKU, зона, месяц]
        self.price_tab = np.round(pc[:, None, None, None] * base[None, :, None, None] * idx[None, None, :, :]
                                  * noise[:, :, None, :], 2)
        self.zone_i = np.array([zi[z] for z in self.o_zone])
        self.ret_i = np.array([ri[r] for r in self.o_ret])
        o = self.p_out
        self.p_price = self.price_tab[self.ret_i[o], self.p_sku, self.zone_i[o], :].astype(np.float64)  # [p, T]

    # ------------------------------------------------------------ статическая скорость пары
    def build_static(self):
        cfg, rng = self.cfg, self.rng
        bm = cfg["brand_model"]
        sk = self.skus
        o, j = self.p_out, self.p_sku
        terrs = sorted(set(self.o_terr))
        s = bm["territory_strength_sigma"]
        ts = dict(zip(terrs, rng.lognormal(-s * s / 2, s, size=len(terrs))))
        self.terr_strength = ts
        perf = np.array([self.retcfg[r]["perf"] for r in self.o_ret])
        aff = np.array([[self.retcfg[r]["affinity"].get(c, 1.0) for c in self.cats] for r in self.o_ret])
        cf = np.array([bm["city_factor"].get(c, 1.0) for c in self.dims.cities.set_index("city_id").loc[self.o_city].city_name])
        terr = np.array([ts[t] for t in self.o_terr])
        ps = bm["pair_sigma"]
        self.p_static = (sk.rel_velocity.to_numpy()[j] * perf[o] * aff[o, self.p_cat] * cf[o] * terr[o]
                         * rng.lognormal(-ps * ps / 2, ps, size=self.n_pairs))
        # множитель «канал × категория» (калибровка) и Hero
        self.chcat_scale = np.ones((4, len(self.cats)))
        self.hero_factor = 1.0

    # ------------------------------------------------------------ сценарные множители 2026
    def zone_weights(self, sc: dict) -> np.ndarray:
        f, w = sc["focus"], sc["weights"]
        o = self.p_out
        tmatch = np.zeros(self.n_out, bool)
        for pat in f.get("territories", []):
            hit = np.array([fnmatch.fnmatch(t, pat) or t == pat.removesuffix(" — *") for t in self.o_terr])
            if not hit.any():
                raise RuntimeError(f"сценарий {sc['zone']}: территория «{pat}» не найдена")
            tmatch |= hit
        wt = np.where(tmatch[o], w["territory"][0], w["territory"][1]) if f.get("territories") else np.ones(self.n_pairs)
        cm = np.isin(self.p_cat, [self.cat_idx[c] for c in f.get("categories", [])])
        wc = np.where(cm, w["category"][0], w["category"][1]) if f.get("categories") else np.ones(self.n_pairs)
        rn = {self.retcfg[r]["name"]: r for r in self.retcfg}
        rm = np.isin(self.o_ret[o], [rn[x] for x in f.get("retailers", [])])
        wr = np.where(rm, w["retailer"][0], w["retailer"][1]) if f.get("retailers") else np.ones(self.n_pairs)
        chm = np.isin(self.o_ch[o], f.get("channels", []))
        wch = np.where(chm, w["channel"][0], w["channel"][1]) if f.get("channels") else np.ones(self.n_pairs)
        return wt * wc * wr * wch

    def scenario_mult(self) -> np.ndarray:
        """Множители E, F, G, H и годовые тренды (без зональных μ). [p, T]"""
        cfg, k = self.cfg, self.knobs
        bm = cfg["brand_model"]
        o = self.p_out
        m = np.ones((self.n_pairs, T))
        m[:, 12:] *= bm["volume_trend"][2025]
        m[:, JAN26:] *= bm["volume_trend"][2026]
        sib = self.o_fd[o] == cfg["ce_scenarios"]["E"]["fd"]
        derma_ph_old = (self.p_cat == self.cat_idx["Дермокосметика"]) & (self.o_ch[o] == 2) & (self.p_kind == 0)
        m[(self.p_kind == 1), JAN26:] *= k["E_new"]
        m[derma_ph_old & sib, JAN26:] *= k["E_old"]
        m[(self.p_kind == 2), JAN26:] *= k["G_new"]
        m[derma_ph_old & ~sib, JAN26:] *= k["G_old"]
        f_m = np.isin(self.p_sku, self.f_skus) & (self.o_fd[o] == cfg["ce_scenarios"]["F"]["fd"])
        m[f_m, JAN26:] *= k["F_mult"]
        m[self.p_sku == self.hero, JAN26:] *= k["H_mult"]
        face_other = (self.p_cat == self.cat_idx["Уход за лицом"]) & (self.p_sku != self.hero)
        m[face_other, JAN26:] *= k["H_face_other"]
        return m

    def lam_nozone(self) -> np.ndarray:
        o = self.p_out
        hero = np.where(self.p_sku == self.hero, self.hero_factor, 1.0)
        lam = (self.p_static * self.chcat_scale[self.o_ch[o], self.p_cat] * hero)[:, None] \
            * self.sku_season[self.p_sku] * self.scenario_mult()
        return lam * self.avail

    # ------------------------------------------------------------ калибровка
    def calibrate_base(self, log=print):
        """Hero-доля, доли категорий и сплит каналов на 2024–2025 (ожидаемые значения)."""
        cfg = self.cfg
        bm = cfg["brand_model"]
        base_t = slice(0, 24)
        mk_c = self.market[:, :, base_t].sum(axis=(0, 2))
        tgt_c = np.array([bm["target_category_share"][c] for c in self.cats]) * mk_c
        chs = cfg["channel_brand_sales_share"]
        tgt_ch = np.array([chs.get(ch, chs.get(str(ch))) for ch in (1, 2, 3)]) * tgt_c.sum()
        o = self.p_out
        for it in range(8):
            # Hero: доля в продажах Ухода за лицом
            lam = self.lam_nozone()[:, base_t]
            sales = (lam * self.p_price[:, base_t]).sum(1)
            face = self.p_cat == self.cat_idx["Уход за лицом"]
            h = sales[self.p_sku == self.hero].sum()
            f_other = sales[face & (self.p_sku != self.hero)].sum()
            s = bm["hero_share_of_face"]
            self.hero_factor *= (s / (1 - s)) * f_other / h
            # IPF: канал × категория
            sales = (self.lam_nozone()[:, base_t] * self.p_price[:, base_t]).sum(1)
            B = np.zeros((3, len(self.cats)))
            np.add.at(B, (self.o_ch[o] - 1, self.p_cat), sales)
            S = np.ones_like(B)
            for _ in range(200):
                X = B * S
                S *= (tgt_c / np.maximum(X.sum(0), 1e-9))[None, :]
                X = B * S
                S *= (tgt_ch / np.maximum(X.sum(1), 1e-9))[:, None]
            self.chcat_scale[1:4] *= S
        sales = (self.lam_nozone()[:, base_t] * self.p_price[:, base_t]).sum(1)
        B = np.zeros((3, len(self.cats)))
        np.add.at(B, (self.o_ch[o] - 1, self.p_cat), sales)
        log("  калибровка: доли категорий 2024–25 " + ", ".join(
            f"{c[:10]} {B[:, i].sum() / mk_c[i]:.3f}" for i, c in enumerate(self.cats)))
        log("  калибровка: сплит каналов " + ", ".join(f"{x:.3f}" for x in B.sum(1) / B.sum()))

    def solve_zones(self, log=print):
        """μ(m) для зон A–D и балансирующих зон на каждом месяце 2026 (ожидаемые значения)."""
        cfg = self.cfg
        lam = self.lam_nozone()
        rev = lam * self.p_price
        zmult = np.ones((self.n_pairs, T))
        z_of_p = self.o_zone[self.p_out]
        self.mu = {}
        for sid, sc in cfg["zone_scenarios"].items():
            zm = z_of_p == sc["zone"]
            w = self.zone_weights(sc)
            tg = self.knobs["targets"][sid]
            rest = sc["rest_sellout"]
            mus = []
            for i, t in enumerate(range(JAN26, T)):
                # фон зоны: приводим Sell-out YoY без фокуса к rest_sellout
                zmult[zm, t] = (1 + rest[i]) * rev[zm, t - 12].sum() / rev[zm, t].sum()
                rev[zm, t] *= zmult[zm, t]
                base = rev[zm, t].sum()
                foc = (rev[zm, t] * w[zm]).sum()
                target = (1 + tg[i]) * rev[zm, t - 12].sum()
                mu = 1 + (target - base) / foc
                mus.append(mu)
                zmult[zm, t] *= 1 + (mu - 1) * w[zm]
            self.mu[sid] = mus
            if min(mus) <= 0.05:
                raise RuntimeError(f"сценарий {sid}: недостижимая цель, μ={min(mus):.3f}")
        bal = np.isin(z_of_p, cfg["balancing_zones"])
        mus = []
        for t in range(JAN26, T):
            cur = (lam[:, t] * self.p_price[:, t] * zmult[:, t]).sum()
            target = (1 + self.knobs["brand_target"]) * rev[:, t - 12].sum()
            b = (lam[bal, t] * self.p_price[bal, t]).sum()
            mu = 1 + (target - cur) / b
            zmult[bal, t] = mu
            mus.append(mu)
        self.mu["balancing"] = mus
        self.lam = (lam * zmult).astype(np.float32)
        log("  μ зон: " + "; ".join(f"{k}: {mus[0]:.2f}…{mus[-1]:.2f}" for k, mus in self.mu.items()))

    # ------------------------------------------------------------ выборка
    def sample(self, seed: int):
        rng = np.random.default_rng(seed)
        U = rng.poisson(self.lam).astype(np.int32)
        U[~self.avail] = 0
        # гарантия минимального ассортимента: в точке бренда продаётся не меньше нижней границы типа
        lo = np.array([self.retcfg[r]["sku"][0] for r in self.o_ret])
        for t in range(T):
            sold = U[:, t] > 0
            cnt = np.bincount(self.p_out[sold], minlength=self.n_out)
            active = np.bincount(self.p_out[self.avail[:, t]], minlength=self.n_out) > 0
            short = active & (cnt < lo)
            if not short.any():
                continue
            cand = np.flatnonzero(short[self.p_out] & ~sold & self.avail[:, t])
            order = cand[np.lexsort((-self.lam[cand, t], self.p_out[cand]))]
            need = (lo - cnt)
            po = self.p_out[order]
            first = np.r_[True, po[1:] != po[:-1]]
            grp_start = np.maximum.accumulate(np.where(first, np.arange(len(po)), 0))
            rank = np.arange(len(po)) - grp_start
            fix = order[rank < need[po]]
            U[fix, t] = 1
        self.U = np.asfortranarray(U)
        self.R = np.asfortranarray(np.round(U * self.p_price, 2))

    def reconcile_market(self):
        """Доля бренда в ячейке «точка × категория × месяц» ≤ max_brand_share_cell (рубли и штуки)."""
        cap = self.cfg["market"]["max_brand_share_cell"]
        idx = self.p_out * len(self.cats) + self.p_cat
        n = self.n_out * len(self.cats)
        bumped = 0
        self.market = self.market_raw.copy()
        self.market_units = np.zeros_like(self.market)
        for t in range(T):
            br = np.bincount(idx, weights=self.R[:, t], minlength=n).reshape(self.n_out, -1)
            bu = np.bincount(idx, weights=self.U[:, t], minlength=n).reshape(self.n_out, -1)
            m = self.market[:, :, t]
            need = br / cap
            bump = need > m
            bumped += int(bump.sum())
            m[bump] = need[bump] * 1.01
            mu = np.maximum(np.round(m / self.market_price[:, :, t]), 1) * self.has_market
            mu = np.maximum(mu, np.ceil(bu / cap))
            self.market_units[:, :, t] = mu
            self.market[:, :, t] = np.round(m, 2)
        self.market_bumped = bumped
