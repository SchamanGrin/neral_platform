"""Проверки сюжетов брифа (hooks.checks): вызывают функции страницы на датах показа и сравнивают с коридорами
config.yaml → story_checks; плюс независимый пересчёт выручки и бюджета по сырому слою."""
from __future__ import annotations

import json
from datetime import date, timedelta

from neral_core.checks import CheckResult


def _d(s) -> date:
    return date.fromisoformat(str(s))


class Ctx:
    def __init__(self, conn, mart):
        self.conn, self.mart = conn, mart

    def fn(self, name: str, **p) -> dict:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT {self.mart}.{name}(%s::jsonb)", (json.dumps(p, default=str),))
            return cur.fetchone()[0]

    def one(self, sql: str, *args):
        with self.conn.cursor() as cur:
            cur.execute(sql.replace("{mart}", self.mart), args)
            r = cur.fetchone()
            return r[0] if r and len(r) == 1 else r


def _in(v, r) -> bool:
    return v is not None and r[0] <= float(v) <= r[1]


def run(conn, cfg, raw, mart, log=print) -> list[CheckResult]:
    sc, c = cfg["story_checks"], Ctx(conn, mart)
    out: list[CheckResult] = []

    def add(cid, name, ok, expected, actual):
        out.append(CheckResult(f"STORY_{cid}", name, "scenario", bool(ok), expected, actual))

    summer, winter = sc["summer_date"], sc["winter_date"]
    so = c.fn("rev_overview", date=summer)
    k = so["kpi"]
    add("R1", "R1 Курорт растёт и выше плана (вчера, 14.06)", _in(k["revenue_yoy"], sc["R1"]["yoy"])
        and _in(k["revenue_vs_plan"], sc["R1"]["vs_plan"]), sc["R1"],
        {"yoy": k["revenue_yoy"], "vs_plan": k["revenue_vs_plan"]})
    # R2: пик бассейна в сюжетные дни и до них
    peaks = {d: (c.fn("rev_object", date=str(_d(d) + timedelta(days=1)), object="pool")["kpi"]["peak"] or {}).get("pct")
             for d in sc["R2"]["days"]}
    a, b = map(_d, sc["R2"]["before"])
    before = c.one("SELECT max(o.people * 100.0 / ob.capacity) FROM {mart}.occupancy_hour o JOIN {mart}.object ob "
                   "USING (object) WHERE o.object = 'pool' AND o.d BETWEEN %s AND %s", a, b)
    add("R2", "R2 Бассейн переполнен три дня подряд, до этого — нет",
        all(_in(v, sc["R2"]["peak_pct"]) for v in peaks.values()) and float(before) <= sc["R2"]["before_max"],
        sc["R2"], {"peaks": peaks, "before_max": round(float(before), 1)})
    po = c.fn("rev_object", date=summer, object="pool")["kpi"]
    r_before = c.one("SELECT rating FROM {mart}.rating_day WHERE object = 'pool' AND d = %s", _d(sc["R3"]["before_date"]))
    add("R3", "R3 Отзывы о бассейне ухудшаются", _in(po["rating"], sc["R3"]["rating"])
        and _in(r_before, sc["R3"]["rating_before"]) and _in(po["negative_3d"], sc["R3"]["negative"]), sc["R3"],
        {"rating": po["rating"], "rating_before": r_before, "negative": po["negative_3d"]})
    a, b = map(_d, sc["R4"]["days"])
    cur = c.one("SELECT sum(lines), sum(amount) FROM {mart}._rev(%s, %s, NULL, NULL) WHERE direction = 'fnb'", a, b)
    ly = c.one("SELECT sum(lines), sum(amount) FROM {mart}._rev(%s, %s, NULL, NULL) WHERE direction = 'fnb'",
               a - timedelta(days=364), b - timedelta(days=364))
    g = (cur[0] / ly[0] - 1) * 100
    ac = (float(cur[1]) / cur[0] / (float(ly[1]) / ly[0]) - 1) * 100
    add("R4", "R4 Ресторан и кафе: гостей больше, чек ниже (8–14.06)", _in(g, sc["R4"]["checks_yoy"])
        and _in(ac, sc["R4"]["avg_check_yoy"]), sc["R4"], {"checks_yoy": round(g, 1), "avg_check_yoy": round(ac, 1)})
    golf = c.fn("rev_direction", date=summer, direction="golf")
    ev = {e["name"]: e for e in golf["events"] or []}
    e5 = ev.get(sc["R5"]["event"], {})
    houses5 = c.one("SELECT count(DISTINCT house_no) FROM {mart}.house_night WHERE d BETWEEN %s AND %s AND created <= %s",
                    _d(e5["date"]) - timedelta(days=1), _d(e5["date"]) + timedelta(days=1),
                    _d(summer) - timedelta(days=1)) if e5 else None
    add("R5", "R5 Дома свободны в выходные турнира", e5 and houses5 <= sc["R5"]["booked_max"]
        and _in(e5["players"], sc["R5"]["registrations"]), sc["R5"], {"booked": houses5, "registrations": e5.get("players")})
    e6 = ev.get(sc["R6"]["event"], {})
    add("R6", "R6 Турнир разгоняет ресторан и дома", e6 and _in(e6["fnb_effect"], sc["R6"]["fnb_effect"])
        and e6["houses"] == sc["R6"]["houses"], sc["R6"], {"fnb_effect": e6.get("fnb_effect"), "houses": e6.get("houses")})
    acad = golf["extra"]["academy"]
    add("R7", "R7 Академия плохо конвертирует пробные", _in(acad["conversion"], sc["R7"]["conversion"])
        and _in(acad["conversion_ly"], sc["R7"]["conversion_ly"]), sc["R7"],
        {"conversion": acad["conversion"], "conversion_ly": acad["conversion_ly"]})
    gt = next(t for t in so["tiles"] if t["direction"] == "golf")
    add("R8", "R8 Гольф в плане", _in(gt["yoy"], sc["R8"]["yoy"]) and _in(gt["metric"]["load_pct"], sc["R8"]["load_pct"]),
        sc["R8"], {"yoy": gt["yoy"], "load_pct": gt["metric"]["load_pct"]})

    # ---- зима
    w1 = sc["W1"]
    rr = [c.one("SELECT rating FROM {mart}.rating_day WHERE object = 'rink' AND d = %s", _d(x))
          for x in (w1["before_date"], w1["days"][1])]
    a, b = map(_d, w1["days"])
    neg = c.one("SELECT count(*) FROM {mart}.review WHERE object = 'rink' AND rating <= 3 AND d BETWEEN %s AND %s", a, b)
    y = _d(winter) - timedelta(days=1)
    v1 = c.one("SELECT sum(guests) FROM {mart}.guest_day WHERE scope = 'obj:rink' AND d BETWEEN %s AND %s",
               y - timedelta(days=6), y)
    v0 = c.one("SELECT sum(guests) FROM {mart}.guest_day WHERE scope = 'obj:rink' AND d BETWEEN %s AND %s",
               y - timedelta(days=13), y - timedelta(days=7))
    wow = (v1 / v0 - 1) * 100
    add("W1", "W1 Каток: плохой лёд", _in(rr[0], w1["rating_before"]) and _in(rr[1], w1["rating"])
        and _in(neg, w1["negative"]) and _in(wow, w1["visits_wow"]), w1,
        {"rating_before": rr[0], "rating": rr[1], "negative": neg, "visits_wow": round(wow, 1)})

    def wk(item, a, b):
        return c.one("SELECT coalesce(sum(qty), 0) FROM {mart}._rev(%s, %s, NULL, NULL) r JOIN {mart}.item i "
                     "USING (item_id) WHERE i.item = %s", a, b, item)
    sk = (wk("skis", y - timedelta(days=6), y) / wk("skis", y - timedelta(days=13), y - timedelta(days=7)) - 1) * 100
    st = (wk("skates", y - timedelta(days=6), y) / wk("skates", y - timedelta(days=13), y - timedelta(days=7)) - 1) * 100
    add("W2", "W2 Гости уходят с катка на трассы", _in(sk, sc["W2"]["skis_wow"]) and _in(st, sc["W2"]["skates_wow"]),
        sc["W2"], {"skis_wow": round(sk, 1), "skates_wow": round(st, 1)})
    rn = c.fn("rev_direction", date=winter, direction="golf")["extra"]["renewals"]
    add("W3", "W3 Продления членств отстают", _in(rn["done"], sc["W3"]["done"]) and _in(rn["done_ly"], sc["W3"]["done_ly"]),
        sc["W3"], {"done": rn["done"], "done_ly": rn["done_ly"]})
    wk_ = c.fn("rev_overview", date=winter)["kpi"]
    add("W4", "W4 Зима ниже плана", _in(wk_["revenue_yoy"], sc["W4"]["yoy"]) and _in(wk_["revenue_vs_plan"], sc["W4"]["vs_plan"])
        and _in(wk_["season_plan_pct"], sc["W4"]["season_plan_pct"]), sc["W4"],
        {"yoy": wk_["revenue_yoy"], "vs_plan": wk_["revenue_vs_plan"], "season_plan_pct": wk_["season_plan_pct"]})

    # ---- маркетинг
    m = sc["marketing"]
    mo = c.fn("mkt_overview", **{"from": m["from"], "to": m["to"]})
    chs = {r["channel"]: r for r in mo["channels"]}
    d_ = chs["direct"]
    add("M1", "M1 Директ съедает бюджет", _in(d_["budget_share"], sc["M1"]["budget_share"])
        and _in(d_["revenue_share"], sc["M1"]["revenue_share"]) and _in(d_["revenue_per_rub"], sc["M1"]["revenue_per_rub"]),
        sc["M1"], {k: d_[k] for k in ("budget_share", "revenue_share", "revenue_per_rub")})
    known = sum(r["contacts"] for r in mo["channels"] if r["channel"] != "unknown")
    mp = chs["maps"]
    share = mp["contacts"] * 100 / known
    add("M2", "M2 Карты — лучший канал", _in(share, sc["M2"]["contacts_share_known"])
        and (mp["revenue_per_rub"] or 0) >= sc["M2"]["revenue_per_rub_min"], sc["M2"],
        {"contacts_share_known": round(share, 1), "revenue_per_rub": mp["revenue_per_rub"]})
    dc = c.fn("mkt_channel", **{"from": m["from"], "to": m["to"], "channel": "direct"})
    camp = next(x for x in dc["campaigns"] if x["campaign"] == sc["M3"]["campaign"])
    add("M3", "M3 Кампания-пылесос", _in(camp["budget_share"], sc["M3"]["budget_share"]) and camp["paid"] <= sc["M3"]["paid_max"],
        sc["M3"], {"budget_share": camp["budget_share"], "paid": camp["paid"]})
    unk = 100 - mo["kpi"]["known_pct"]
    add("M4", "M4 Источник не виден", _in(unk, sc["M4"]["unknown_pct"]), sc["M4"], {"unknown_pct": round(unk, 1)})
    k = mo["kpi"]
    add("M5", "M5 Теряем звонки в выходные", _in(k["missed_pct"], sc["M5"]["missed_pct"])
        and _in(k["missed_weekend_pct"], sc["M5"]["missed_weekend_pct"]) and _in(k["missed_no_callback"], sc["M5"]["no_callback"]),
        sc["M5"], {k_: k[k_] for k_ in ("missed_pct", "missed_weekend_pct", "missed_no_callback")})
    b2b = mo["b2b"]
    ratio = (b2b["avg_deal"] or 0) / (b2b["avg_b2c"] or 1)
    add("M6", "M6 B2B — дорогие сделки", _in(b2b["deals"], sc["M6"]["deals"]) and _in(ratio, sc["M6"]["ratio"]), sc["M6"],
        {"deals": b2b["deals"], "ratio": round(ratio, 1)})

    # ---- лента сигналов
    for key, dt in (("summer_top", summer), ("winter_top", winter)):
        items = c.fn("signals", date=dt, limit=3)["items"]
        got = [i["rule"] for i in items]
        add(f"SIG_{key}", f"Лента сигналов {dt}: первые три", sorted(got) == sorted(sc["signals"][key]),
            sc["signals"][key], got)

    # ---- независимый пересчёт по сырому слою
    y = _d(summer) - timedelta(days=1)
    raw_rev = float(c.one(f"SELECT sum(amount) FROM {raw}.fact_sale WHERE d = %s", y))
    add("RECALC_revenue", "Выручка курорта за день: функция = сырой слой", abs(raw_rev - float(so["kpi"]["revenue"])) < 0.01,
        round(raw_rev, 2), so["kpi"]["revenue"])
    raw_cost = float(c.one(f"SELECT sum(cost) FROM {raw}.fact_ad_cost WHERE channel = 'direct' AND d BETWEEN %s AND %s",
                           _d(m["from"]), _d(m["to"])))
    add("RECALC_budget", "Бюджет Директа за период: функция = сырой слой", abs(raw_cost - float(d_["budget"])) < 0.01,
        round(raw_cost, 2), d_["budget"])
    for r in out:
        if not r.passed:
            log(f"    {r.check_id}: {r.actual} (коридор {r.expected})")
    return out
