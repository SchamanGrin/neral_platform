"""Модель Larch Valley: гости, спрос объектов по дням, продажи по юрлицам, брони, мероприятия, обращения, отзывы,
план. Все числа — из config.yaml, случайность — только из переданного генератора (один seed — те же данные).

Порядок: календарь → гости и членства → события (турниры, свои) → брони домов и сделки мероприятий (вместе с их
обращениями) → обращения по каналам и кампаниям и новые гости из них → дневной цикл объектов → отзывы → план.
Сюжеты — локальные множители и ограничения на свой срез (config.yaml → stories)."""
from __future__ import annotations

import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd

from . import calendar, catalog, texts

IID = catalog.ITEM_ID


def _d(s) -> date:
    return pd.Timestamp(s).date()


def _in(d: date, story: dict) -> bool:
    return _d(story["from"]) <= d <= _d(story["to"])


@dataclass
class Dataset:
    tables: dict = field(default_factory=dict)   # имя таблицы raw → DataFrame


class Model:
    def __init__(self, cfg: dict, seed: int, day_scale: dict | None = None):
        self.cfg, self.seed = cfg, int(seed)
        self.day_scale = day_scale or {}       # сюжетные дни: множитель спроса (подгонка calibrate)
        self.rng = self.use("init")
        self.pinned = {_d(p["date"]) for p in cfg["stories"]["pinned_days"]}
        self.start, self.end = _d(cfg["start"]), _d(cfg["end"])
        self.legal = catalog.legal_of(cfg)
        self.guests: list[tuple] = []          # guest_id, segment, format, b2x, created, source
        self.visits: list[tuple] = []          # visit_id, d, guest_id, segment, format
        self.vkey: dict = {}                   # (d, guest_id) → visit_id
        self.sales: list[tuple] = []           # d, hour, visit_id, guest_id, item_id, legal, qty, amount, event_id
        self.sessions: list[tuple] = []
        self.starts: list[tuple] = []
        self.bookings: list[tuple] = []
        self.regs: list[tuple] = []
        self.members: list[tuple] = []
        self.trials: list[tuple] = []
        self.contacts: list[tuple] = []
        self.deals: list[tuple] = []
        self.events: list[tuple] = []
        self.ad_cost: list[tuple] = []
        self.sched = defaultdict(list)         # d → [(guest_id, interest, first)]: визиты новых гостей
        self.gseg: dict = {}
        self.gfmt: dict = {}

    def use(self, *key) -> np.random.Generator:
        """Свой поток случайности на ключ (день × объект и т. п.): правка одного среза не сдвигает остальные."""
        self.rng = np.random.default_rng([self.seed, zlib.crc32("|".join(map(str, key)).encode())])
        return self.rng

    # ------------------------------------------------------------ гости и визиты
    def new_guest(self, segment, fmt, b2x, created, source) -> int:
        gid = len(self.guests) + 1
        self.guests.append((gid, segment, fmt, b2x, created, source))
        self.gseg[gid], self.gfmt[gid] = segment, fmt
        return gid

    def fmt(self) -> str:
        f = self.cfg["guests"]["formats"]
        return self.rng.choice(list(f), p=np.array(list(f.values())) / sum(f.values()))

    def visit(self, d: date, gid: int | None = None) -> int:
        if gid is not None and (d, gid) in self.vkey:
            return self.vkey[(d, gid)]
        vid = len(self.visits) + 1
        seg = self.gseg[gid] if gid is not None else "guest"
        fmt = self.gfmt[gid] if gid is not None else self.fmt()
        self.visits.append((vid, d, gid, seg, fmt))
        if gid is not None:
            self.vkey[(d, gid)] = vid
        return vid

    def sale(self, d, hour, vid, gid, item, qty, amount, event_id=None, linked=True):
        self.sales.append((d, int(hour), vid, gid if linked else None, IID[item], self.legal[item], int(qty),
                           round(float(amount), 2), event_id))

    def pick(self, pool: np.ndarray, n: int) -> np.ndarray:
        n = min(n, len(pool))
        return self.rng.choice(pool, n, replace=False) if n > 0 else np.array([], dtype=int)

    # ------------------------------------------------------------ множители
    def years(self, d: date) -> float:
        return (d - self.start).days / 365.25

    def mult(self, d: date, direction: str, cal_row) -> float:
        c = self.cfg
        m = c["dow"][(c["holiday_dow"] if cal_row.is_holiday else cal_row.dow) - 1]
        m *= (1 + c["growth_per_year"][direction]) ** self.years(d) * self.scale(d, direction)
        ww = c["stories"]["winter_weak"]
        if _in(d, ww):
            m *= ww["mult"].get(direction, 1.0)
        return m

    def scale(self, d: date, direction: str) -> float:
        return self.day_scale.get((d, direction), 1.0)

    def noise(self) -> float:
        return float(self.rng.lognormal(0, self.cfg["noise_sigma"]))

    def day_noise(self, d: date) -> float:
        """Шум спроса дня; сюжетные дни (stories.pinned_days) — без шума, их подгоняет calibrate."""
        return 1.0 if d in self.pinned else self.noise()

    # ------------------------------------------------------------ сборка
    def build(self) -> Dataset:
        c = self.cfg
        self.cal = calendar.build(c, self.use("calendar"))
        self.cal_by_d = {r.d: r for r in self.cal.itertuples()}
        self.days = [d for d in self.cal.d if d <= self.end]
        self._guests_base()
        self._memberships()
        self._events_calendar()
        self._bookings()
        self._deals()
        self._contacts()
        for d in self.days:
            self._day(d)
        reviews = self._reviews()
        tables = {
            "dim_date": self.cal,
            "dim_forecast": calendar.forecast(self.cal, c, self.use("forecast")),
            "dim_direction": catalog.directions(c),
            "dim_object": catalog.objects(c),
            "dim_item": catalog.items(),
            "dim_legal": catalog.legal(c),
            "dim_guest": pd.DataFrame(self.guests, columns=["guest_id", "segment", "format", "b2x", "created", "source"]),
            "dim_event": pd.DataFrame(self.events, columns=["event_id", "name", "kind", "level", "d", "object", "players",
                                                            "value", "b2x"]),
            "dim_channel": catalog.channels(c),
            "dim_campaign": catalog.campaigns(c),
            "fact_visit": pd.DataFrame(self.visits, columns=["visit_id", "d", "guest_id", "segment", "format"]),
            "fact_sale": pd.DataFrame(self.sales, columns=["d", "hour", "visit_id", "guest_id", "item_id", "legal", "qty",
                                                           "amount", "event_id"]),
            "fact_session": pd.DataFrame(self.sessions, columns=["d", "object", "visit_id", "t_in", "t_out"]),
            "fact_start": pd.DataFrame(self.starts, columns=["d", "hour", "visit_id", "guest_id", "is_member", "holes"]),
            "fact_booking": pd.DataFrame(self.bookings, columns=["booking_id", "house_no", "created", "d_from", "d_to",
                                                                 "guest_id", "travel", "price_night"]),
            "fact_registration": pd.DataFrame(self.regs, columns=["event_id", "reg_date"]),
            "fact_membership": pd.DataFrame(self.members, columns=["guest_id", "season", "kind", "paid", "amount",
                                                                   "is_renewal"]),
            "fact_trial": pd.DataFrame(self.trials, columns=["guest_id", "d", "converted"]),
            "fact_review": reviews,
            "fact_contact": pd.DataFrame(self.contacts, columns=["contact_id", "d", "hour", "kind", "channel", "campaign",
                                                                 "b2x", "interest", "missed", "called_back", "lead",
                                                                 "guest_id", "paid_date"]),
            "fact_deal": pd.DataFrame(self.deals, columns=["deal_id", "contact_id", "created", "event_date", "kind", "value",
                                                           "status", "closed", "event_id"]),
            "fact_ad_cost": pd.DataFrame(self.ad_cost, columns=["d", "channel", "campaign", "clicks", "cost"]),
        }
        for df in tables.values():               # id с пропусками: целые, а не float (COPY в integer)
            for col in df.columns:
                if col.endswith("_id") and df[col].dtype != "Int64":
                    df[col] = df[col].astype("Int64")
        tables["fact_plan"] = self._plan(tables)
        return Dataset(tables)

    # ------------------------------------------------------------ гости, членства
    def _guests_base(self):
        g, created = self.cfg["guests"], self.start - timedelta(days=1)
        self.use("guests")
        self.residents = np.array([self.new_guest("resident", self.fmt(), "b2c", created, "base")
                                   for _ in range(g["residents"])])
        self.regulars = np.array([self.new_guest("guest", self.fmt(), "b2c", created, "base")
                                  for _ in range(g["regulars"])])

    def _memberships(self):
        """Члены клуба по сезонам: стартовый состав 2024 (оплачен до начала данных), продления и новые."""
        mc, rng = self.cfg["golf"]["membership"], self.use("members")
        created = self.start - timedelta(days=1)
        roster = []
        for _ in range(mc["members_2024"]):
            kind = "family" if rng.random() < mc["family_share"] else "individual"
            gid = self.new_guest("member", "family" if kind == "family" else rng.choice(["couple", "solo"]), "b2c",
                                 created, "base")
            roster.append((gid, kind))
        self.active = {2024: roster}
        lag = self.cfg["stories"]["renewals_lag"]
        for season in range(self.start.year, self.end.year + 2):
            prev = self.active.get(season)
            if prev is None:
                continue
            nxt = []
            share = lag["by_jan25_share"] if season + 1 == lag["season"] else mc["renew_by_jan25_share"]
            for gid, kind in prev:
                if rng.random() > mc["renew_rate"]:
                    continue
                if rng.random() < share:
                    paid = date(season, 12, 1) + timedelta(days=int(rng.integers(0, 56)))
                else:
                    paid = date(season + 1, 1, 26) + timedelta(days=int(rng.integers(0, 110)))
                self.members.append((gid, season + 1, kind, paid, mc["renew_price"][kind], True))
                nxt.append((gid, kind))
            for _ in range(mc["new_per_season"]):
                kind = "family" if rng.random() < mc["family_share"] else "individual"
                paid = date(season + 1, 5, 1) + timedelta(days=int(rng.integers(0, 92)))
                gid = self.new_guest("member", "family" if kind == "family" else rng.choice(["couple", "solo"]), "b2c",
                                     paid, "base")
                self.members.append((gid, season + 1, kind, paid, mc["price"][kind], False))
                nxt.append((gid, kind))
            self.active[season + 1] = nxt
        # сюжетные дни и их пары год назад — без разовых оплат членств (иначе одна оплата решает итог дня)
        pinned = set()
        for p in self.cfg["stories"]["pinned_days"]:
            pinned |= {_d(p["date"]), _d(p["date"]) - timedelta(days=364)}
        self.members = [m[:3] + (m[3] + timedelta(days=1) if m[3] in pinned else m[3],) + m[4:] for m in self.members]
        # строки продаж — только оплаты в периоде данных; члены сезона на поле — с даты оплаты
        self.members = [m for m in self.members if m[3] <= self.end]
        self.member_since = {(m[0], m[1]): m[3] for m in self.members}

    def members_on(self, d: date) -> np.ndarray:
        """Члены клуба, имеющие оплаченное членство на сезон d.year к дате d (2024 — стартовый состав)."""
        out = []
        for gid, _ in self.active.get(d.year, []):
            since = self.member_since.get((gid, d.year))
            if d.year == self.start.year or (since is not None and since <= d):
                out.append(gid)
        return np.array(out, dtype=int)

    # ------------------------------------------------------------ события
    def add_event(self, name, kind, level, d, obj, players, value, b2x) -> int:
        eid = len(self.events) + 1
        self.events.append((eid, name, kind, level, d, obj, int(players), round(float(value), 2), b2x))
        return eid

    def _events_calendar(self):
        tc, rng = self.cfg["tournament"], self.use("events")
        self.tourn_by_d = {}
        for t in self.cfg["tournaments"]:
            for ds in t["dates"]:
                d = _d(ds)
                if not (self.start <= d <= self.end + timedelta(days=30)):
                    continue
                players = int(round(t["players"] * rng.uniform(0.92, 1.05)))
                direction = t.get("direction", "golf")
                obj = "trails" if direction == "leisure" else "course"
                kind = "race" if direction == "leisure" else "tournament"
                eid = self.add_event(t["name"], kind, t["level"], d, obj, players, players * t["fee"], "b2c")
                self.tourn_by_d[d] = (eid, players, t["fee"], kind)
                lo, hi = tc["registration_days"]
                for k in range(players):        # регистрации: равномерно за lo–hi дней до старта
                    self.regs.append((eid, d - timedelta(days=int(rng.integers(lo, hi + 1)))))
        own = self.cfg["events"]["own"]
        self.own_by_d = {}
        m = date(self.start.year, self.start.month, 1)
        while m <= self.end:
            sats = [m + timedelta(days=i) for i in range(31) if (m + timedelta(days=i)).month == m.month
                    and (m + timedelta(days=i)).weekday() == 5]
            for o in own:
                d = sats[2]
                eid = self.add_event(o["name"], "own", None, d, "venues", o["guests"], o["value"], "b2c")
                self.own_by_d[d] = (eid, o["guests"], o["value"])
            m = (m + timedelta(days=32)).replace(day=1)

    # ------------------------------------------------------------ обращения: общая часть
    def contact(self, d, kind, channel, campaign, b2x, interest, lead, gid=None, paid=None, hour=None) -> int:
        mk, rng = self.cfg["marketing"], self.rng
        missed = called = False
        if kind == "call":
            missed = rng.random() < mk["missed"]["weekend" if d.weekday() >= 5 else "weekday"]
            called = missed and rng.random() < mk["callback"]
            if missed and not called and gid is None:
                lead = False
        cid = len(self.contacts) + 1
        hour = hour if hour is not None else int(np.clip(rng.normal(13, 3), 8, 21))
        self.contacts.append((cid, d, hour, kind, None if channel == "unknown" else channel, campaign, b2x, interest,
                              missed, called, bool(lead), gid, paid))
        return cid

    def kind(self) -> str:
        k = self.cfg["marketing"]["kinds"]
        return self.rng.choice(list(k), p=np.array(list(k.values())) / sum(k.values()))

    def channel_from(self, mix: dict) -> tuple[str, str | None]:
        ch = self.rng.choice(list(mix), p=np.array(list(mix.values())) / sum(mix.values()))
        camp = None
        if ch == "direct":
            camp = "houses" if mix is self.cfg["marketing"]["booking_channels"] else "weddings"
        return ch, camp

    # ------------------------------------------------------------ брони домов
    def _bookings(self):
        hc, rng, mk = self.cfg["houses"], self.rng, self.cfg["marketing"]
        story = self.cfg["stories"]["houses_free"]
        nights_v, nights_p = zip(*hc["nights"])
        horizon = self.end + timedelta(days=21)
        self.house_night = {}                  # (d, house) → booking_id
        tourn_days = {d for d, t in self.tourn_by_d.items() if t[3] == "tournament"}
        bid = 0
        for h in range(1, hc["count"] + 1):
            rng = self.use("bookings", h)
            d = self.start
            while d <= horizon:
                if (d, h) in self.house_night:
                    d += timedelta(days=1)
                    continue
                s = calendar.season(d, self.cfg)
                wk = "weekend" if d.weekday() >= 4 else "weekday"
                p = hc["occupancy"][f"{s}_{wk}"]
                if d.month == 12 and d.day >= 28 or d.month == 1 and d.day <= 8:
                    p = hc["occupancy"]["new_year"]
                near_t = any(abs((d - t).days) <= 1 for t in tourn_days)
                if near_t and self.cfg["tournament"]["houses_full"]:
                    p = 1.0
                p *= 1.0 / np.mean(nights_v)       # вероятность начала брони: заполненность ≈ p
                if rng.random() >= p:
                    d += timedelta(days=1)
                    continue
                n = int(rng.choice(nights_v, p=np.array(nights_p) / sum(nights_p)))
                if near_t:
                    n = max(n, 2)
                nights = [d + timedelta(days=k) for k in range(n)]
                if any((x, h) in self.house_night for x in nights):
                    n = next(k for k, x in enumerate(nights) if (x, h) in self.house_night)
                    nights = nights[:max(n, 1)]
                created = d - timedelta(days=int(rng.exponential(hc["lead_days_mean"])))
                if near_t:
                    created = min(created, d - timedelta(days=10))
                if created > self.end:
                    d += timedelta(days=1)
                    continue
                if _d(story["from"]) <= d <= _d(story["to"]) and created <= self.end:
                    booked = {hh for (x, hh) in self.house_night if _d(story["from"]) <= x <= _d(story["to"])}
                    if len(booked | {h}) > story["booked_max"]:
                        d += timedelta(days=1)
                        continue
                bid += 1
                travel = rng.random() < hc["travel_share"]
                ch, camp = ("travel", None) if travel else self.channel_from(mk["booking_channels"])
                if created < self.start:          # бронь до начала данных: обращения в данных нет
                    gid = self.new_guest("guest", self.fmt(), "b2c", created, "base")
                else:
                    gid = self.new_guest("guest", self.fmt(), "b2c", created, ch)
                    self.contact(created, "booking" if travel else self.kind(), ch, camp, "b2c", "houses", True, gid,
                                 created)
                price = hc["price_night"][calendar.season(d, self.cfg)]
                price = round(price * (0.85 if wk == "weekday" else 1.0) * rng.uniform(0.95, 1.05), -2)
                self.bookings.append((bid, h, created, nights[0], nights[-1] + timedelta(days=1), gid, travel, price))
                for x in nights:
                    self.house_night[(x, h)] = (bid, gid, price, travel)
                if travel:
                    self.ad_cost.append((created, "travel", None, 0, round(price * len(nights) * hc["travel_commission"], 2)))
                d = nights[-1] + timedelta(days=1)

    # ------------------------------------------------------------ сделки мероприятий
    def _deals(self):
        ec, mk, rng = self.cfg["events"], self.cfg["marketing"], self.rng
        self.event_by_d = defaultdict(list)    # d → [(event_id, kind, value, guests, guest_id)]
        self.deposits = []                     # (d, guest_id, item, amount, event_id)
        did = 0
        m = date(self.start.year, self.start.month, 1)
        last = self.end + timedelta(days=ec["lead_days"][1])
        while m <= last:
            for kind in ("private", "corporate"):
                rng = self.use("deals", m, kind)
                kc = ec[kind]
                n_won = rng.poisson(kc["per_month"].get(m.month, 0))
                n_lost = rng.poisson(n_won * (1 / mk["deal_win"] - 1))
                days = [m + timedelta(days=i) for i in range(31) if (m + timedelta(days=i)).month == m.month
                        and (m + timedelta(days=i)).weekday() in kc["dow"]]
                for k in range(n_won + n_lost):
                    won = k < n_won
                    ev_d = days[int(rng.integers(0, len(days)))]
                    created = ev_d - timedelta(days=int(rng.integers(*ec["lead_days"])))
                    if created > self.end or created < self.start:
                        continue
                    b2x = "b2b" if kind == "corporate" else "b2c"
                    ch, camp = self.channel_from(mk["deal_channels"][kind])
                    value = round(rng.uniform(*kc["value"]), -3)
                    gid = paid = None
                    if won:
                        paid = created + timedelta(days=int(rng.integers(*mk["deposit_lag_days"])))
                        if paid <= self.end:      # оплата за концом данных — гостя ещё нет
                            gid = self.new_guest("guest", "corporate" if b2x == "b2b" else self.fmt(), b2x, paid, ch)
                    cid = self.contact(created, self.kind(), ch, camp, b2x, "events", True, gid,
                                       paid if gid is not None else None)
                    did += 1
                    eid = None
                    if won:
                        guests = int(rng.integers(*kc["guests"]))
                        name = "Свадьба" if kind == "private" else "Корпоративное мероприятие"
                        if ev_d <= self.end + timedelta(days=ec["lead_days"][1]):
                            eid = self.add_event(name, kind, None, ev_d, "venues", guests, value, b2x)
                        if paid <= self.end:
                            self.deposits.append((paid, gid, f"event_{kind}", value * mk["deposit_share"], eid))
                        if ev_d <= self.end:
                            self.event_by_d[ev_d].append((eid, kind, value * (1 - mk["deposit_share"]), guests, gid))
                        closed = ev_d
                    else:
                        closed = created + timedelta(days=int(rng.integers(5, 30)))
                    self.deals.append((did, cid, created, ev_d, kind, value, "won" if won else "lost", closed, eid))
            m = (m + timedelta(days=32)).replace(day=1)

    # ------------------------------------------------------------ обращения по каналам и кампаниям
    def _contacts(self):
        mk, rng, c = self.cfg["marketing"], self.rng, self.cfg
        dow_norm = np.array(c["dow"]) / np.mean(c["dow"])
        interest = mk["interest"]
        ik, ip = list(interest), np.array(list(interest.values())) / sum(interest.values())
        for d in self.days:
            rng = self.use("contacts", d)
            si = mk["season_index"][d.month] * (0.6 + 0.4 * dow_norm[d.weekday()])
            plan = []
            for ch, cc in list(mk["channels"].items()) + [("unknown", mk["unknown"])]:
                if "contacts_day" not in cc:
                    continue
                for _ in range(rng.poisson(cc["contacts_day"] * si)):
                    plan.append((ch, None, str(rng.choice(ik, p=ip)), cc["lead"], cc["paid"]))
                if cc.get("budget_month"):
                    self.ad_cost.append((d, ch, None, 0, round(cc["budget_month"] / 30 * self.noise(), 2)))
            for camp, cc in mk["campaigns"].items():
                if d.month not in cc["months"] or ("from" in cc and d < _d(cc["from"])):
                    continue
                cost = cc["budget_month"] / 30 * self.noise()
                clicks = int(round(cost / cc["cpc"]))
                self.ad_cost.append((d, "direct", camp, clicks, round(cost, 2)))
                for _ in range(rng.poisson(clicks * cc["cr"])):
                    plan.append(("direct", camp, cc["interest"], cc["lead"], cc["paid"]))
            for ch, camp, intr, p_lead, p_paid in plan:
                kind = self.kind()
                lead = rng.random() < p_lead / (1 - 0.6 * mk["missed"]["weekday"])
                gid = paid = None
                if lead and intr not in ("houses", "events") and rng.random() < p_paid:
                    paid = d + timedelta(days=int(rng.integers(*mk["pay_lag_days"])))
                    real = self._acquired_interest(intr, paid)
                    if paid <= self.end and real:
                        gid = self.new_guest("guest", self.fmt(), "b2c", paid, ch)
                        self.sched[paid].append((gid, real, True))
                        for _ in range(rng.poisson(mk["repeat_visits_90d"][intr])):
                            rd = paid + timedelta(days=int(rng.integers(7, 90)))
                            r2 = self._acquired_interest(intr, rd)
                            if rd <= self.end and r2:
                                self.sched[rd].append((gid, r2, False))
                    else:
                        paid = None
                self.contact(d, kind, ch, camp, "b2c", intr, lead, gid, paid)

    def _acquired_interest(self, intr: str, d: date) -> str | None:
        """Что купит новый гость в день d: объект по интересу, если работает, иначе ресторан."""
        o = self.cfg["objects"]
        if intr == "golf":
            return "golf" if calendar.is_open(o["course"], d) else "fnb"
        if intr == "golf_academy":
            return "academy" if calendar.is_open(o["academy"], d) else None
        if intr == "leisure":
            for obj in ("pool", "rink"):
                if calendar.is_open(o[obj], d):
                    return obj
            return "fnb"
        return "fnb"

    # ------------------------------------------------------------ день
    def _day(self, d: date):
        r = self.cal_by_d[d]
        new = defaultdict(list)
        for gid, what, first in self.sched.get(d, []):
            new[what].append((gid, first))
        self.use(d, "golf")
        golfers = self._golf(d, r, new)
        visitors = {}
        for obj in ("pool", "rink", "trails"):
            self.use(d, obj)
            visitors[obj] = self._leisure(d, r, obj, new)
        houses = self._houses(d)
        self.use(d, "fnb")
        self._fnb(d, r, golfers, visitors, houses, new)
        self.use(d, "events")
        self._events_day(d)
        self.use(d, "members")
        for m in self.members:
            if m[3] == d:
                item = ("renew_" if m[5] else "member_new_") + m[2]
                self.sale(d, int(self.rng.integers(10, 19)), self.visit(d, m[0]), m[0], item, 1, m[4])

    def _hours(self, n, lo, hi, mean, sd) -> np.ndarray:
        return np.clip(self.rng.normal(mean, sd, n), lo, hi - 0.25)

    def _golf(self, d, r, new) -> list[int]:
        """Старты, рейндж, академия. Возвращает визиты гольфистов (для ресторана)."""
        gc, rng = self.cfg["golf"], self.rng
        if not calendar.is_open(self.cfg["objects"]["course"], d):
            return []
        mult = self.mult(d, "golf", r) * gc["month"].get(d.month, 0)
        t = self.tourn_by_d.get(d)
        n = int(round(gc["starts_peak"] * mult * self.day_noise(d)))
        if t and t[3] == "tournament":
            n = max(n, t[1])
        n = min(n, self.cfg["objects"]["course"]["capacity"]) if not t else n
        acq = new.get("golf", [])
        members = self.members_on(d)
        n_mem = int(round((n - len(acq)) * gc["member_share"]))
        players = [(g, True) for g in self.pick(members, n_mem)]
        n_guest = max(0, n - len(acq) - len(players))
        players += [(g, False) for g in self.pick(np.concatenate([self.regulars, self.residents]), n_guest)]
        players += [(g, False) for g, _ in acq]
        group = {g: int(rng.integers(*self.cfg["marketing"]["group_size"])) if first else 1 for g, first in acq}
        # часы стартов: предпочтение по профилю, не больше лимита в час (переполнение — в следующий свободный)
        h0, h1 = gc["hours"]
        prof = np.array(gc["hour_profile"], dtype=float)
        cnt = np.zeros(len(prof), dtype=int)
        weekend = r.dow >= 4                    # чт–вс — цена выходного дня (прайс pinecreek.ru)
        visits = []
        for g, is_mem in players:
            k = int(rng.choice(len(prof), p=prof / prof.sum()))
            if not t:
                for j in list(range(k, len(prof))) + list(range(0, k)):
                    if cnt[j] < gc["start_limit_hour"]:
                        k = j
                        break
            cnt[k] += 1
            hour = h0 + k
            vid = self.visit(d, int(g))
            visits.append(vid)
            holes = 9 if rng.random() < gc["nine_holes_share"] else 18
            self.starts.append((d, hour, vid, int(g), is_mem, holes))
            if t and t[3] == "tournament":
                self.sale(d, hour, vid, int(g), "tournament_fee", 1, t[2], t[0])
            elif not is_mem:
                gf = gc["green_fee"]
                price = (gf["weekend"] if weekend else gf["weekday"]) if holes == 18 else \
                        (gf["nine_weekend"] if weekend else gf["nine_weekday"])
                n_pl = group.get(int(g), 1)
                self.sale(d, hour, vid, int(g), "green_18" if holes == 18 else "green_9", n_pl, price * n_pl)
            if rng.random() < gc["buggy"]["share"]:
                self.sale(d, hour, vid, int(g), "buggy", 1, gc["buggy"]["member_price" if is_mem else "price"])
            if not is_mem and rng.random() < gc["clubs"]["share"]:
                self.sale(d, hour, vid, int(g), "clubs", 1, gc["clubs"]["price"])
            if rng.random() < gc["range"]["per_start"] and not is_mem and rng.random() > gc["range"]["member_share"]:
                self.sale(d, hour, vid, int(g), "range", 1, gc["range"]["price"])
        # рейндж без игры
        for g in self.pick(self.regulars, int(round(gc["range"]["extra_peak"] * mult * self.noise()))):
            self.sale(d, int(rng.integers(9, 19)), self.visit(d, int(g)), int(g), "range", 1, gc["range"]["price"])
        # академия: занятия учеников, пробные, абонементы после пробного, «СТАРТАП» новых гостей
        ac = gc["academy"]
        prices, probs = zip(*ac["lesson_mix"])
        for g in self.pick(self.regulars, int(round(ac["lessons_peak"] * mult * self.noise()))):
            self.sale(d, int(rng.integers(9, 19)), self.visit(d, int(g)), int(g), "lesson", 1,
                      rng.choice(prices, p=np.array(probs) / sum(probs)))
        conv = ac["conversion"]
        st = self.cfg["stories"]["academy_conversion"]
        if _in(d, st):
            conv = st["conversion"]
        n_tr = rng.poisson(ac["trials_per_week_peak"] / 7 * mult)
        k_conv = int(np.floor(conv * n_tr + rng.random()))       # купивших абонемент: конверсия без шума выборки
        for i in range(n_tr):
            g = self.new_guest("guest", self.fmt(), "b2c", d, "base")
            self.sale(d, int(rng.integers(9, 19)), self.visit(d, g), g, "trial", 1, ac["trial_price"])
            conv_d = d + timedelta(days=int(rng.integers(1, ac["convert_days"] + 1))) if i < k_conv else None
            self.trials.append((g, d, conv_d if conv_d and conv_d <= self.end else None))
            if conv_d and conv_d <= self.end:
                self.sched[conv_d].append((g, "abonement", False))
        for g, first in new.get("academy", []):
            price = self.rng.choice(self.cfg["marketing"]["startup_price"]) if first else prices[0]
            self.sale(d, int(rng.integers(9, 19)), self.visit(d, g), g, "startup" if first else "lesson", 1, price)
        for g, _ in new.get("abonement", []):
            self.sale(d, int(rng.integers(9, 19)), self.visit(d, g), g, "abonement", 1, ac["abonement_price"])
        return visits

    def _leisure(self, d, r, obj, new) -> list[tuple[int, bool]]:
        """Бассейн, каток, трассы: посещения, сессии, билеты и прокат. Возвращает (визит, идентифицирован)."""
        lc, rng, st = self.cfg["leisure"][obj], self.rng, self.cfg["stories"]
        if not calendar.is_open(self.cfg["objects"][obj], d) or (obj == "trails" and not r.snow):
            return []
        mult = self.mult(d, "leisure", r)
        if obj == "pool":
            tf = max(lc["min_factor"], 1 + lc["temp_slope"] * (r.temp_c - lc["temp_ref"]))
            mult *= tf
            if d >= _d(lc["package_from"]) and r.dow >= 6:
                mult *= lc["package_uplift"]
        else:
            mult *= lc["month"].get(d.month, 0.5)
            if obj == "rink" and _in(d, st["rink_ice"]):
                mult *= st["rink_ice"]["visits_mult"]
            if obj == "trails" and _in(d, st["trails_shift"]):
                mult *= st["trails_shift"]["visits_mult"]
        n = int(round(lc["base_visits"] * mult * self.noise()))
        for po, scaled in ((st["pool_overload"], False), (st["pool_last_year"], True)):
            if obj == "pool" and _in(d, po):    # год назад — множитель подгонки (calibrate) применяется
                n = int(round(po["visits"][(d - _d(po["from"])).days] * (self.scale(d, "leisure") if scaled else 1.0)))
        acq = [g for g, _ in new.get(obj, [])]
        known = np.concatenate([self.residents, self.regulars, self.members_on(d)])
        n_id = int(round(max(0, n - len(acq)) * lc["identified_share"]))
        ids = [int(g) for g in self.pick(known, n_id)] + acq
        n_anon = max(0, n - len(ids))
        grp = {g: int(rng.integers(*self.cfg["marketing"]["group_size"])) for g, first in new.get(obj, []) if first}
        people = [(g, True) for g in ids] + [(None, False)] * n_anon
        lo, hi = lc["open_hours"]
        t_in = self._hours(len(people), lo, hi - 0.5, lc["entry_hour"]["mean"], lc["entry_hour"]["sd"])
        stay = np.clip(rng.normal(lc["stay_hours"]["mean"], lc["stay_hours"]["sd"], len(people)), 0.5, None)
        t_out = np.minimum(t_in + stay, hi)
        out = []
        pkg_on = obj == "pool" and d >= _d(lc["package_from"]) and r.dow >= 6
        for (g, ident), a, b in zip(people, t_in, t_out):
            vid = self.visit(d, g)
            out.append((vid, ident))
            self.sessions.append((d, obj, vid, round(float(a), 2), round(float(b), 2)))
            hour = int(a)
            if obj == "pool" and g in grp:         # новый гость пришёл компанией: билеты на всех
                self.sale(d, hour, vid, g, "pool_adult", grp[g], lc["price"]["adult"] * grp[g])
            elif obj == "rink" and g in grp:
                self.sale(d, hour, vid, g, "rink_entry", grp[g], lc["price"] * grp[g])
                self.sale(d, hour, vid, g, "skates", grp[g], lc["skates"]["price"] * grp[g])
            elif obj == "pool":
                if rng.random() < lc["child_share"]:
                    self.sale(d, hour, vid, g, "pool_child", 1, lc["price"]["child"])
                elif pkg_on and rng.random() < lc["package_share_weekend"]:
                    self.sale(d, hour, vid, g, "pool_package", 1, lc["price"]["package"])
                else:
                    self.sale(d, hour, vid, g, "pool_adult", 1, lc["price"]["adult"])
            elif obj == "rink":
                self.sale(d, hour, vid, g, "rink_entry", 1, lc["price"])
                share = lc["skates"]["share"]
                if rng.random() < share:
                    self.sale(d, hour, vid, g, "skates", 1, lc["skates"]["price"])
            else:
                share = lc["skis"]["share"]
                if _in(d, st["trails_shift"]):
                    share = st["trails_shift"]["skis_share"]
                if rng.random() < share:
                    self.sale(d, hour, vid, g, "skis", 1, lc["skis"]["price"])
        if obj == "pool" and out:
            cb = lc["cabanas"]
            k = rng.binomial(cb["count"], cb["weekend_share"] if r.dow >= 6 else cb["weekday_share"])
            for i in rng.choice(len(out), min(k, len(out)), replace=False):
                vid, _ = out[i]
                self.sale(d, int(t_in[i]), vid, people[i][0], "cabana", 1, cb["price"])
        t = self.tourn_by_d.get(d)
        if obj == "trails" and t and t[3] == "race":
            for _ in range(t[1]):
                self.sale(d, 9, self.visit(d), None, "race_fee", 1, t[2], t[0])
        return out

    def _houses(self, d) -> list[tuple[int, int]]:
        out = []
        for h in range(1, self.cfg["houses"]["count"] + 1):
            b = self.house_night.get((d, h))
            if b:
                bid, gid, price, travel = b
                vid = self.visit(d, gid)
                self.sale(d, 15, vid, gid, "house_night", 1, price)
                out.append((vid, gid))
        return out

    def _fnb(self, d, r, golfers, visitors, houses, new):
        fc, rng = self.cfg["fnb"], self.rng
        link = fc["linked_share_identified"]
        story = self.cfg["stories"]["restaurant_check"]

        def check(obj, item, vid, gid, cfg_o, mult=1.0):
            lo, hi = cfg_o["hours"]
            amt = cfg_o["avg_check"] * mult * rng.lognormal(-cfg_o["sigma"] ** 2 / 2, cfg_o["sigma"])
            self.sale(d, int(rng.integers(lo, hi)), vid, gid, item, 1, max(250, round(amt, -1)),
                      linked=gid is not None and rng.random() < link)

        m = self.mult(d, "fnb", r)
        rc = fc["restaurant"]
        rm = story["mult"] if _in(d, story) else 1.0
        # ресторан: гольфисты, гости домов, участники турниров, гости «с улицы»
        for vid in golfers:
            if rng.random() < rc["per_golfer"]:
                check("restaurant", "check_restaurant", vid, self.visits[vid - 1][2], rc, rm)
        for vid, gid in houses:
            for _ in range(rng.poisson(rc["per_house_night"])):
                check("restaurant", "check_restaurant", vid, gid, rc, rm)
        t = self.tourn_by_d.get(d)
        extra = t[1] * self.cfg["tournament"]["restaurant_per_player"] if t and t[3] == "tournament" else 0
        cm = story["checks_mult"] if _in(d, story) else 1.0
        for _ in range(int(round(rc["base_checks"] * m * cm * self.noise() + extra))):
            check("restaurant", "check_restaurant", self.visit(d), None, rc, rm)
        for g, first in new.get("fnb", []):
            for _ in range(int(rng.integers(*self.cfg["marketing"]["group_size"])) if first else 1):
                check("restaurant", "check_restaurant", self.visit(d, g), g, rc, rm)
        # Grill & Lounge: гости катка и трасс + постоянный поток
        gc = fc["grill"]
        winter = visitors["rink"] + visitors["trails"]
        for vid, ident in winter:
            if rng.random() < gc["per_winter_visit"]:
                check("grill", "check_grill", vid, self.visits[vid - 1][2], gc)
        for _ in range(int(round(gc["base_checks"] * m * self.noise()))):
            check("grill", "check_grill", self.visit(d), None, gc)
        # бар у бассейна
        bc = fc["pool_bar"]
        for vid, ident in visitors["pool"]:
            if rng.random() < bc["per_pool_visit"]:
                check("pool_bar", "check_bar", vid, self.visits[vid - 1][2], bc)

    def _events_day(self, d):
        rng = self.rng
        for paid, gid, item, amount, eid in self.deposits:
            if paid == d:
                self.sale(d, 12, self.visit(d, gid), gid, item, 1, round(amount, -2), eid)
        for eid, kind, amount, guests, gid in self.event_by_d.get(d, []):
            vid = self.visit(d, gid)
            self.sale(d, 18, vid, gid, f"event_{kind}", 1, round(amount, -2), eid)
            for _ in range(guests - 1):
                self.visit(d)
        own = self.own_by_d.get(d)
        if own:
            eid, guests, value = own
            per = value / guests
            for _ in range(guests):
                g = int(rng.choice(np.concatenate([self.residents, self.regulars]))) if rng.random() < 0.5 else None
                self.sale(d, 19, self.visit(d, g), g, "event_own", 1, round(per, -1), eid)

    # ------------------------------------------------------------ отзывы
    def _reviews(self) -> pd.DataFrame:
        rc, rng, st = self.cfg["reviews"], self.rng, self.cfg["stories"]
        sess = pd.DataFrame(self.sessions, columns=["d", "object", "visit_id", "t_in", "t_out"])
        load = sess.groupby(["d", "object"]).size().to_dict()
        load.update({(d, "course"): n for d, n in pd.Series([s[0] for s in self.starts]).value_counts().items()})
        checks = {IID["check_restaurant"]: "restaurant", IID["check_grill"]: "grill"}
        for s in self.sales:
            if s[4] in checks:
                load[(s[0], checks[s[4]])] = load.get((s[0], checks[s[4]]), 0) + 1
            elif s[4] == IID["house_night"]:
                load[(s[0], "houses")] = load.get((s[0], "houses"), 0) + 4
        rows, rid = [], 0
        plat, pp = list(rc["platforms"]), np.array(list(rc["platforms"].values()))
        stories = {"pool": st["pool_reviews"], "rink": st["rink_reviews"]}
        for d in self.days:
            rng = self.use("reviews", d)
            for obj, base in rc["base_rating"].items():
                n = rng.poisson(rc["per_100_visits"] * load.get((d, obj), 0) / 100)
                story = stories.get(obj)
                neg = 0
                if story and _in(d, story):
                    days = (_d(story["to"]) - _d(story["from"])).days + 1
                    neg = int(story["negative"] // days + (1 if (d - _d(story["from"])).days < story["negative"] % days else 0))
                for k in range(n + neg):
                    if k < neg:
                        rating = int(np.clip(round(rng.normal(story["rating"], 0.7)), 1, 3))
                        topic = texts.STORY_TOPIC[obj]
                    else:
                        rating = int(np.clip(round(rng.normal(base, 0.55)), 1, 5))
                        topic = texts.topic(obj, rating, rng) if rating <= 3 else None
                    rid += 1
                    rows.append((rid, d, int(rng.integers(10, 21)), obj, str(rng.choice(plat, p=pp / pp.sum())), rating,
                                 topic, texts.body(obj, rating, topic, rng)))
        return pd.DataFrame(rows, columns=["review_id", "d", "hour", "object", "platform", "rating", "topic", "body"])

    # ------------------------------------------------------------ план
    def _plan(self, t: dict) -> pd.DataFrame:
        """План (Excel): факт прошлого года того же дня недели, сглаженный по трём неделям, × (1 + рост)."""
        pc = self.cfg["plan"]
        items = t["dim_item"].merge(t["dim_object"][["object", "direction"]], on="object")
        s = t["fact_sale"].merge(items[["item_id", "direction"]], on="item_id")
        fact = s.groupby(["d", "direction"]).amount.sum().unstack(fill_value=0.0)
        fact = fact.reindex(pd.Index(self.days, name="d"), fill_value=0.0)
        ww = self.cfg["stories"]["winter_weak"]
        k = pc["window_days"]
        roll = fact.rolling(2 * k + 1, center=True, min_periods=k + 1).mean()
        # вес дня недели направления в сезоне: средняя дня недели / средняя сезона (по всему факту)
        idx = pd.Index(fact.index)
        st = pd.Series([calendar.season(d, self.cfg) for d in idx], index=idx)
        dw = pd.Series([d.weekday() for d in idx], index=idx)
        weight = {}
        for direction in fact.columns:
            for sk in st.unique():
                x = fact.loc[st == sk, direction]
                base = x.mean() or 1.0
                for wd, v in x.groupby(dw[st == sk]).mean().items():
                    weight[(direction, sk, wd)] = v / base
        rows = []
        for d in self.days:
            ly = d - timedelta(days=364)
            if ly - timedelta(days=k) < self.start:
                continue
            sk = calendar.season(d, self.cfg)
            for direction in fact.columns:
                g = pc["growth"][direction] + (pc["winter_extra"] if _in(d, ww) else 0.0)
                w = weight.get((direction, sk, d.weekday()), 1.0)
                rows.append((d, direction, round(float(roll.at[ly, direction]) * w * (1 + g), 2)))
        return pd.DataFrame(rows, columns=["d", "direction", "amount"])


def build(cfg: dict, seed: int, day_scale: dict | None = None) -> Dataset:
    return Model(cfg, seed, day_scale).build()


def day_kpi(ds: Dataset, d: date, ly: date, direction: str | None = None) -> tuple[float, float, float]:
    """Выручка за день (курорт или направление), тот же день недели год назад и план дня."""
    t = ds.tables
    s, p = t["fact_sale"], t["fact_plan"]
    if direction:
        items = t["dim_item"].merge(t["dim_object"], on="object")
        ids = set(items.loc[items.direction == direction, "item_id"])
        s, p = s[s.item_id.isin(ids)], p[p.direction == direction]
    return float(s.loc[s.d == d, "amount"].sum()), float(s.loc[s.d == ly, "amount"].sum()), \
        float(p.loc[p.d == d, "amount"].sum())


def calibrate(cfg: dict, seed: int, log=print) -> tuple[Dataset, dict, int]:
    """Цикл подгонки сюжетных дней (config.yaml → stories.pinned_days). Множители спроса дня: всех направлений —
    к плану; направлений ly_directions год назад — к прошлому году; отдельного направления (direction_yoy) — к его
    прошлому году, с затуханием. Останов — все значения в коридорах брифа; иначе после всех итераций — последний
    вариант (тогда решают проверки сюжетов)."""
    st = cfg["stories"]
    scale: dict = {}
    dirs = list(cfg["directions"])
    damp = st["calibration_damping"]

    def inside(v, r):
        return r[0] <= v <= r[1]

    for it in range(1, st["calibration_iterations"] + 1):
        ds = build(cfg, seed, scale)
        ok = True
        for p in st["pinned_days"]:
            d = _d(p["date"])
            ly = d - timedelta(days=364)
            fact, base, plan = day_kpi(ds, d, ly)
            yoy, dev = (fact / base - 1) * 100, (fact / plan - 1) * 100
            msg = f"  подгонка {it}: {d} к прошлому году {yoy:+.1f}% (цель {p['yoy']:+.0f}), к плану {dev:+.1f}% " \
                  f"(цель {p['plan']:+.0f})"
            ok &= inside(yoy, p["yoy_range"]) and inside(dev, p["plan_range"])
            s1 = (1 + p["plan"] / 100) * plan / fact
            fixed = set(p.get("direction_yoy") or {})        # направления со своей целью — без общего множителя
            for dr in dirs:
                if dr not in fixed:
                    scale[(d, dr)] = scale.get((d, dr), 1.0) * s1
            ly_dirs = p.get("ly_directions") or []
            if ly_dirs:
                part = sum(day_kpi(ds, d, ly, dr)[1] for dr in ly_dirs)
                need = base - fact * s1 / (1 + p["yoy"] / 100)     # на сколько уменьшить прошлый год
                s0 = max(0.3, (part - need) / part) if part else 1.0
                for dr in ly_dirs:
                    scale[(ly, dr)] = scale.get((ly, dr), 1.0) * s0
            for dr, tg in (p.get("direction_yoy") or {}).items():
                f, b, _ = day_kpi(ds, d, ly, dr)
                g = (f / b - 1) * 100 if b else 0.0
                msg += f"; {dr} {g:+.1f}% (цель {tg['target']:+.0f})"
                ok &= inside(g, tg["range"])
                if b:       # направление — через день год назад: спрос сюжетного дня не раздувается
                    scale[(ly, dr)] = scale.get((ly, dr), 1.0) * (f / ((1 + tg["target"] / 100) * b)) ** damp
            log(msg)
        if ok:
            return ds, scale, it
    return ds, scale, it


def checks(ds: Dataset, cfg: dict) -> list[dict]:
    """Проверки модели до загрузки: продажи положительны, визит — один на гостя в день, дом — одна бронь в ночь."""
    t = ds.tables
    s = t["fact_sale"]
    v = t["fact_visit"].dropna(subset=["guest_id"])
    nights = []
    for b in t["fact_booking"].itertuples():
        nights += [(b.house_no, b.d_from + timedelta(days=k)) for k in range((b.d_to - b.d_from).days)]
    dup = len(nights) - len(set(nights))
    return [
        {"check_id": "MODEL_positive", "check_name": "Суммы продаж положительны", "expected": "> 0",
         "actual": f"мин. {s.amount.min():.0f}", "passed": bool((s.amount > 0).all())},
        {"check_id": "MODEL_visit_unique", "check_name": "Визит: один на гостя в день", "expected": 0,
         "actual": int(v.duplicated(["d", "guest_id"]).sum()), "passed": not v.duplicated(["d", "guest_id"]).any()},
        {"check_id": "MODEL_houses", "check_name": "Дом занят не более чем одной бронью в ночь", "expected": 0,
         "actual": dup, "passed": dup == 0},
    ]
