"""Рейтинг объектов и лента сигналов (hooks.build_marts). Правила и пороги — config.yaml → signals; на каждую дату
отчёта D считаются по данным до «вчера» = D − 1. Один сигнал на объект: правило направления (revenue_dev) не
выводится, если у направления уже есть сигнал объекта. Порядок в ленте — влияние в рублях.

Таблицы в витрине: rating_day (день × объект: рейтинг последних N отзывов, негативные за 3 дня) и signal
(дата отчёта × место в ленте)."""
from __future__ import annotations

import json
from datetime import date, timedelta

import numpy as np
import pandas as pd

NAMES = {"pool": "Бассейн", "rink": "Каток", "trails": "Лыжные трассы", "restaurant": "Ресторан",
         "grill": "Grill & Lounge", "course": "Гольф-поле", "houses": "Гостевые дома"}
ORD = {1: "первый", 2: "второй", 3: "третий", 4: "четвёртый", 5: "пятый", 6: "шестой", 7: "седьмой"}
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября",
          "декабря"]


def _q(conn, sql: str) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [c.name for c in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)


def _rub(x: float) -> str:
    return f"{x / 1e6:.2f} млн ₽".replace(".", ",") if abs(x) >= 1e6 else f"{x / 1e3:.0f} тыс. ₽"


def _pct(x: float) -> str:
    return f"{x:+.0f}%".replace("-", "−")


def _num(x: float, k=1) -> str:
    return f"{x:.{k}f}".replace(".", ",")


def _dd(d: date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}"


def rating_day(conn, cfg, mart) -> pd.DataFrame:
    r = _q(conn, f"SELECT review_id, d, object, rating, topic FROM {mart}.review ORDER BY object, d, review_id")
    cal = _q(conn, f"SELECT d FROM {mart}.cal ORDER BY d").d
    w = cfg["reviews"]["window"]
    out = []
    for obj, x in r.groupby("object"):
        x = x.copy()
        x["roll"] = x.rating.rolling(w, min_periods=1).mean()
        last = x.groupby("d").roll.last()
        neg = x[x.rating <= 3].groupby("d").size()
        s = last.reindex(cal).ffill()
        n3 = neg.reindex(cal, fill_value=0).rolling(3, min_periods=1).sum()
        out.append(pd.DataFrame({"d": cal.values, "object": obj, "rating": s.values.round(2), "neg_3d": n3.values}))
    df = pd.concat(out).dropna(subset=["rating"])
    df["neg_3d"] = df.neg_3d.astype(int)
    return df


class Rules:
    def __init__(self, conn, cfg, mart, ratings: pd.DataFrame):
        self.cfg, self.sc = cfg, cfg["signals"]
        sd = _q(conn, f"SELECT d, object, direction, item_id, sum(amount)::float AS amount, sum(lines)::int AS lines "
                      f"FROM {mart}.sale_day GROUP BY 1, 2, 3, 4")
        items = _q(conn, f"SELECT item_id, item FROM {mart}.item")
        sd = sd.merge(items, on="item_id")
        self.obj_rev = sd.groupby(["d", "object"]).amount.sum()
        # операционная выручка направления: без разовых оплат членств (одна оплата — сотни тысяч)
        self.dir_rev = sd[sd.object != "membership"].groupby(["d", "direction"]).amount.sum()
        self.item = sd.groupby(["d", "item"]).agg(amount=("amount", "sum"), lines=("lines", "sum"))
        chk = sd[sd["item"].str.startswith("check_")]
        self.fnb = chk.groupby("d").agg(amount=("amount", "sum"), lines=("lines", "sum"))
        self.bar = chk[chk["item"] == "check_bar"].groupby("d").lines.sum()
        occ = _q(conn, f"SELECT d, object, hour, people FROM {mart}.occupancy_hour")
        occ = occ.sort_values("people").groupby(["d", "object"]).tail(1)
        self.peak = occ.set_index(["d", "object"])
        gd = _q(conn, f"SELECT d, scope, sum(guests)::int AS guests FROM {mart}.guest_day GROUP BY 1, 2")
        self.guests = gd.set_index(["d", "scope"]).guests.sort_index()
        self.cap = _q(conn, f"SELECT object, capacity FROM {mart}.object WHERE capacity IS NOT NULL") \
            .set_index("object").capacity.to_dict()
        self.rating = ratings.set_index(["d", "object"]).sort_index()
        self.nights = _q(conn, f"SELECT d, house_no, created, price_night::float AS price FROM {mart}.house_night")
        self.events = _q(conn, f"SELECT event_id, name, kind, d, players FROM {mart}.event "
                               f"WHERE kind IN ('tournament', 'race')")
        self.regs = _q(conn, f"SELECT event_id, reg_date FROM {mart}.registration")
        self.mem = _q(conn, f"SELECT season, paid, amount::float AS amount, is_renewal FROM {mart}.membership")
        self.trial = _q(conn, f"SELECT d, converted FROM {mart}.trial")
        self.calls = _q(conn, f"SELECT d, missed, called_back FROM {mart}.contact WHERE kind = 'call'")
        self.paid_rate = _q(conn, f"SELECT avg((guest_id IS NOT NULL)::int)::float AS r FROM {mart}.contact").r[0]
        self.first = _q(conn, f"SELECT avg(amount)::float AS a FROM {mart}.guest_revenue").a[0]

    def rev(self, s: pd.Series, a: date, b: date, key) -> float:
        idx = pd.IndexSlice
        try:
            x = s.loc[idx[a:b, key]]
        except KeyError:
            return 0.0
        return float(x.sum())

    # ------------------------------------------------------------ правила; каждое → список сигналов
    def capacity(self, y: date) -> list[dict]:
        out = []
        for obj, cap in self.cap.items():
            if (y, obj) not in self.peak.index or obj == "course" or obj == "houses":
                continue
            streak, k = 0, y
            while (k, obj) in self.peak.index and self.peak.loc[(k, obj), "people"] / cap * 100 > self.sc["capacity"]["min_pct"]:
                streak += 1
                k -= timedelta(days=1)
            if not streak:
                continue
            p = self.peak.loc[(y, obj)]
            pct = p.people / cap * 100
            days = [y - timedelta(days=i) for i in range(streak)]
            rev = sum(self.rev(self.obj_rev, d, d, obj) for d in days)
            r1 = self.rating.loc[(y, obj)] if (y, obj) in self.rating.index else None
            r0 = self.rating.loc[(y - timedelta(days=streak), obj)] if (y - timedelta(days=streak), obj) in self.rating.index else None
            title = f"{NAMES[obj]} переполнен" + (f" {ORD.get(streak, f'{streak}-й')} день подряд" if streak > 1 else "")
            body = f"Пик {pct:.0f}% вместимости в {int(p.hour)}–{int(p.hour) + 1} ч."
            if r1 is not None and r1.neg_3d:
                body += f" Негативных отзывов на картах за 3 дня — {int(r1.neg_3d)}"
                body += f", рейтинг {_num(r0.rating)} → {_num(r1.rating)}." if r0 is not None else "."
            out.append(dict(rule="capacity", direction="leisure", object=obj, title=title, body=body,
                            impact=rev * (1 - 100 / pct) * streak, streak=streak))
        return out

    def rating_drop(self, y: date) -> list[dict]:
        rc = self.sc["rating_drop"]
        out = []
        for obj in NAMES:
            if (y, obj) not in self.rating.index:
                continue
            r1 = float(self.rating.loc[(y, obj), "rating"])
            drops = [(float(self.rating.loc[(y - timedelta(days=k), obj), "rating"]) - r1, k)
                     for k in range(1, rc["days"] + 1) if (y - timedelta(days=k), obj) in self.rating.index]
            if not drops or max(drops)[0] < rc["min_drop"]:
                continue
            drop, k = max(drops)
            w1 = self.rev(self.guests, y - timedelta(days=6), y, f"obj:{obj}")
            w0 = self.rev(self.guests, y - timedelta(days=13), y - timedelta(days=7), f"obj:{obj}")
            wow = (w1 / w0 - 1) * 100 if w0 else 0.0
            rev7 = self.rev(self.obj_rev, y - timedelta(days=6), y, obj)
            neg = int(self.rating.loc[(y, obj), "neg_3d"])
            body = f"Рейтинг на картах {_num(r1 + drop)} → {_num(r1)} за {k} дн., негативных отзывов за 3 дня — {neg}."
            if wow < 0:
                body += f" Посещения {_pct(wow)} к прошлой неделе."
            out.append(dict(rule="rating_drop", direction=self.direction_of(obj), object=obj,
                            title=f"{NAMES[obj]}: рейтинг падает", body=body,
                            impact=rev7 * max(-wow, 10) / 100, streak=k))
        return out

    def direction_of(self, obj):
        return {"pool": "leisure", "rink": "leisure", "trails": "leisure", "restaurant": "fnb", "grill": "fnb",
                "course": "golf", "houses": "houses"}[obj]

    def avg_check(self, y: date) -> list[dict]:
        rc = self.sc["avg_check"]
        a, b = y - timedelta(days=6), y
        la, lb = a - timedelta(days=364), b - timedelta(days=364)
        cur, ly = self.fnb.loc[a:b], self.fnb.loc[la:lb]
        if cur.lines.sum() == 0 or ly.lines.sum() == 0:
            return []
        c1, c0 = cur.amount.sum() / cur.lines.sum(), ly.amount.sum() / ly.lines.sum()
        g = (cur.lines.sum() / ly.lines.sum() - 1) * 100
        dc = (c1 / c0 - 1) * 100
        if dc > rc["max_yoy"] or g < rc["guests_min_yoy"]:
            return []
        bar = self.bar.loc[a:b].sum() / cur.lines.sum() * 100
        body = f"За 7 дней чеков {_pct(g)} к прошлому году, средний чек {_pct(dc)} ({c1:,.0f} ₽).".replace(",", " ")
        if bar >= 10:
            body += f" Доля чеков бара у бассейна — {bar:.0f}%."
        return [dict(rule="avg_check", direction="fnb", object="restaurant",
                     title="Ресторан и кафе: гостей больше, средний чек ниже", body=body,
                     impact=(c0 - c1) * cur.lines.sum(), streak=1)]

    def free_on_event(self, y: date) -> list[dict]:
        rc = self.sc["free_on_event"]
        dd = y + timedelta(days=1)
        ev = self.events[(self.events.d > dd) & (self.events.d <= dd + timedelta(days=rc["horizon_days"]))
                         & (self.events.kind == "tournament")]
        out = []
        for e in ev.itertuples():
            regs = int((self.regs[(self.regs.event_id == e.event_id) & (self.regs.reg_date <= y)]).shape[0])
            if regs < rc["min_players"]:
                continue
            nights = [e.d - timedelta(days=1), e.d, e.d + timedelta(days=1)]
            n = self.nights[self.nights.d.isin(nights) & (self.nights.created <= y)]
            booked = n.house_no.nunique()
            free = self.cfg["houses"]["count"] - booked
            if free < rc["min_free"]:
                continue
            price = self.cfg["houses"]["price_night"]["summer"]
            out.append(dict(rule="free_on_event", direction="houses", object="houses",
                            title="Дома свободны в выходные турнира",
                            body=f"{free} из {self.cfg['houses']['count']} домов свободны на {nights[0].day}–{_dd(nights[2])}, "
                                 f"а {_dd(e.d)} — {e.name}, регистраций — {regs}.",
                            impact=free * len(nights) * price, streak=1))
        return out

    def revenue_dev(self, y: date) -> list[dict]:
        rc = self.sc["revenue_dev"]
        out = []
        for dr in rc["directions"]:
            a = y - timedelta(days=6)
            cur = self.rev(self.dir_rev, a, y, dr)
            ly = self.rev(self.dir_rev, a - timedelta(days=364), y - timedelta(days=364), dr)
            if not ly:
                continue
            p = (cur / ly - 1) * 100
            if p <= rc["max_pct"] and ly - cur >= rc["min_rub"]:
                out.append(dict(rule="revenue_dev", direction=dr, object=None,
                                title=f"{self.cfg['directions'][dr]['name']}: выручка ниже прошлого года",
                                body=f"За 7 дней {_rub(cur)}, {_pct(p)} к прошлому году.", impact=ly - cur, streak=1))
        return out

    def rental_shift(self, y: date) -> list[dict]:
        rc = self.sc["rental_shift"]
        a1, a0 = y - timedelta(days=6), y - timedelta(days=13)

        def wk(item, a, b):
            try:
                return float(self.item.loc[(slice(a, b), item), "lines"].sum())
            except KeyError:
                return 0.0
        s1, s0 = wk("skis", a1, y), wk("skis", a0, a1 - timedelta(days=1))
        k1, k0 = wk("skates", a1, y), wk("skates", a0, a1 - timedelta(days=1))
        if not (s0 and k0):
            return []
        ps, pk = (s1 / s0 - 1) * 100, (k1 / k0 - 1) * 100
        if ps >= rc["min_pct"] and pk <= -rc["min_pct"]:
            price = self.cfg["leisure"]["rink"]["skates"]["price"] + self.cfg["leisure"]["rink"]["price"]
            return [dict(rule="rental_shift", direction="leisure", object="trails", title="Гости уходят с катка на трассы",
                         body=f"Прокат лыж {_pct(ps)} к прошлой неделе, прокат коньков {_pct(pk)}.",
                         impact=(k0 - k1) * price, streak=1)]
        return []

    def renewals_lag(self, y: date) -> list[dict]:
        mc = self.cfg["golf"]["membership"]
        lo = mc["renew_window"]
        md = f"{y.month:02d}-{y.day:02d}"
        if not (md >= lo[0] or md <= lo[1]):
            return []
        season = y.year + 1 if y.month >= 6 else y.year
        m = self.mem[self.mem.is_renewal]
        now = int(((m.season == season) & (m.paid <= y)).sum())
        ly = int(((m.season == season - 1) & (m.paid <= y - timedelta(days=364))).sum())
        base = int((self.mem.season == season - 1).sum()) or mc["members_2024"]
        if not ly or now / ly >= self.sc["renewals_lag"]["max_ratio"]:
            return []
        price = float(m.amount.mean())
        return [dict(rule="renewals_lag", direction="golf", object="membership", title="Продления членств отстают",
                     body=f"Продлено {now} из {base} членств на сезон {season}. Год назад к этой дате — {ly}.",
                     impact=(ly - now) * price, streak=1)]

    def conversion(self, y: date) -> list[dict]:
        w = self.cfg["golf"]["academy"]["convert_days"]

        def conv(b):
            a = b - timedelta(days=27)
            t = self.trial[(self.trial.d >= a) & (self.trial.d <= b)]
            if len(t) < 5:
                return None, len(t)
            return float(t.converted.notna().mean() * 100), len(t)
        c1, n1 = conv(y - timedelta(days=w))
        c0, _ = conv(y - timedelta(days=w + 364))
        if c1 is None or not c0 or c1 / c0 >= self.sc["conversion"]["max_ratio"]:
            return []
        price = self.cfg["golf"]["academy"]["abonement_price"]
        return [dict(rule="conversion", direction="golf", object="academy",
                     title="Академия: пробные занятия не превращаются в абонементы",
                     body=f"Пробное → абонемент за 4 недели: {c1:.0f}% (год назад {c0:.0f}%), пробных — {n1}.",
                     impact=(c0 - c1) / 100 * self.week_trials(y) * price, streak=1)]

    def week_trials(self, y: date) -> int:
        return int(((self.trial.d > y - timedelta(days=7)) & (self.trial.d <= y)).sum())

    def missed_calls(self, y: date) -> list[dict]:
        if y.weekday() not in (5, 6, 0):
            return []
        sun = y - timedelta(days=(y.weekday() + 1) % 7)
        c = self.calls[(self.calls.d >= sun - timedelta(days=1)) & (self.calls.d <= sun)]
        if len(c) < 10:
            return []
        p = c.missed.mean() * 100
        lost = int((c.missed & ~c.called_back).sum())
        if p <= self.sc["missed_calls"]["min_pct"]:
            return []
        return [dict(rule="missed_calls", direction=None, object=None, title="Пропущенные звонки в выходные",
                     body=f"Сб–вс: звонков — {len(c)}, пропущено {p:.0f}%, без перезвона — {lost}.",
                     impact=lost * self.paid_rate * self.first, streak=1)]

    def on(self, d: date) -> list[dict]:
        y = d - timedelta(days=1)
        sig = []
        for rule in ("capacity", "rating_drop", "avg_check", "free_on_event", "rental_shift", "renewals_lag",
                     "conversion", "missed_calls", "revenue_dev"):
            sig += getattr(self, rule)(y)
        seen_obj, seen_dir, out = set(), set(), []
        for s in sorted(sig, key=lambda s: (s["rule"] == "revenue_dev", -s["impact"])):   # сначала сигналы объектов
            if s["object"] and s["object"] in seen_obj:
                continue
            if s["rule"] == "revenue_dev" and s["direction"] in seen_dir:
                continue
            seen_obj.add(s["object"])
            seen_dir.add(s["direction"])
            out.append(s)
        out.sort(key=lambda s: -s["impact"])
        return out[: self.sc["limit"]]


def build(conn, cfg: dict, mart: str, log=print):
    ratings = rating_day(conn, cfg, mart)
    with conn.cursor() as cur:
        cur.execute(f"""CREATE TABLE {mart}.rating_day (d date NOT NULL, object text NOT NULL, rating numeric(3, 2) NOT NULL,
                        neg_3d integer NOT NULL, PRIMARY KEY (d, object))""")
        cur.executemany(f"INSERT INTO {mart}.rating_day VALUES (%s, %s, %s, %s)",
                        [(r.d, r.object, float(r.rating), int(r.neg_3d)) for r in ratings.itertuples()])
        cur.execute(f"""CREATE TABLE {mart}.signal (d date NOT NULL, rank smallint NOT NULL, rule text NOT NULL,
                        direction text, object text, title text NOT NULL, body text NOT NULL, impact numeric(14, 2) NOT NULL,
                        streak smallint NOT NULL, PRIMARY KEY (d, rank))""")
    rules = Rules(conn, cfg, mart, ratings)
    period = _q(conn, f"SELECT (value ->> 'min')::date AS a, (value ->> 'max')::date AS b FROM {mart}.meta WHERE key = 'period'")
    a, b = period.a[0] + timedelta(days=21), period.b[0] + timedelta(days=1)
    rows, d = [], a
    while d <= b:
        for k, s in enumerate(rules.on(d), 1):
            rows.append((d, k, s["rule"], s["direction"], s["object"], s["title"], s["body"], round(float(s["impact"]), 2),
                         int(s["streak"])))
        d += timedelta(days=1)
    with conn.cursor() as cur:
        cur.executemany(f"INSERT INTO {mart}.signal VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", rows)
    log(f"  лента сигналов: {len(rows)} сигналов на {(b - a).days + 1} дат отчёта")
