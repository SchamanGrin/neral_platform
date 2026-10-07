"""Стандартные тулы (R17): сравнение, разложение (additive / kitagawa / lmdi), топ вкладов, тренд.

Вход — строки запроса (значения уже декодированы: numeric → Decimal); выход — `Facts`. Аддитивные расчёты — в
Decimal (точно), структурные и логарифмические — в float. Тождество «сумма вкладов = Δ» проверяется здесь же.
"""

import math
from decimal import Decimal

from .api import Facts


class ToolError(Exception):
    pass


def _num(v):
    if v is None:
        return None
    if isinstance(v, (int, Decimal)):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(repr(v))
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        raise ToolError(f"значение {v!r} — не число") from None


def _col(rows, name, what):
    if rows and name not in rows[0]:
        raise ToolError(f"в строках запроса нет столбца {name} ({what}); есть: {', '.join(rows[0])}")


def _key(row, by):
    return "|".join(str(row[b]) for b in by)


def _by(args) -> list:
    b = args.get("by") or []
    return [b] if isinstance(b, str) else list(b)


def _tol(tol, *vals) -> float:
    return tol * max([1.0] + [abs(float(v)) for v in vals if v is not None])


def _ratio(a, b):
    if a is None or b is None or b == 0:
        return None
    return float(a / b)


def compare(rows, args, meta) -> Facts:
    pc, vc = meta["period_col"], meta["value_col"]
    _col(rows, pc, "период"), _col(rows, vc, "значение")
    cur = prev = None
    for r in rows:
        v = _num(r[vc])
        if str(r[pc]) == str(args["current"]) and v is not None:
            cur = (cur or 0) + v
        elif str(r[pc]) == str(args["previous"]) and v is not None:
            prev = (prev or 0) + v
    delta = None if cur is None or prev is None else cur - prev
    f = Facts()
    f.add("current", cur, **meta["unit"]).add("previous", prev, **meta["unit"]).add("delta", delta, **meta["unit"])
    f.add("delta_pct", _ratio(delta, prev), unit="ratio", format={"style": "percent", "decimals": 1})
    return f


def _by_element(rows, args, meta):
    pc, vc = meta["period_col"], meta["value_col"]
    by = _by(args)
    _col(rows, pc, "период"), _col(rows, vc, "значение")
    for b in by:
        _col(rows, b, "элемент")
    cur, prev = {}, {}
    for r in rows:
        v = _num(r[vc]) or Decimal(0)
        k = _key(r, by)
        if str(r[pc]) == str(args["current"]):
            cur[k] = cur.get(k, 0) + v
        elif str(r[pc]) == str(args["previous"]):
            prev[k] = prev.get(k, 0) + v
    elems = sorted(set(cur) | set(prev))
    contrib = {e: cur.get(e, 0) - prev.get(e, 0) for e in elems}
    total_c, total_p = sum(cur.values(), Decimal(0)), sum(prev.values(), Decimal(0))
    return elems, contrib, total_c - total_p, total_c, total_p


def decompose(rows, args, meta) -> Facts:
    method = args["method"]
    tol = meta["tolerance"]
    f = Facts()
    if method == "additive":
        elems, contrib, delta, tc, tp = _by_element(rows, args, meta)
        if abs(float(sum(contrib.values(), Decimal(0)) - delta)) > _tol(tol, tc, tp):
            raise ToolError("тождество нарушено: сумма вкладов ≠ Δ")
        f.add("delta", delta, **meta["unit"])
        for e in elems:
            f.add(f"contrib.{e}", contrib[e], **meta["unit"])
            f.add(f"share.{e}", _ratio(contrib[e], delta) if delta != 0 else None, unit="ratio",
                  format={"style": "percent", "decimals": 1})
        return f
    if method == "kitagawa":
        return _kitagawa(rows, args, meta)
    if method == "lmdi":
        return _lmdi(rows, args, meta)
    raise ToolError(f"метод {method} не известен")


def _kitagawa(rows, args, meta) -> Facts:
    pc, vc, wc = meta["period_col"], meta["value_col"], args.get("weight_col")
    if not wc:
        raise ToolError("kitagawa: нужен weight_col (ставка = значение / вес)")
    by = _by(args)
    _col(rows, wc, "вес")
    data = {"c": {}, "p": {}}
    for r in rows:
        side = "c" if str(r[pc]) == str(args["current"]) else "p" if str(r[pc]) == str(args["previous"]) else None
        if side:
            k = _key(r, by)
            v, w = data[side].get(k, (0.0, 0.0))
            data[side][k] = (v + float(_num(r[vc]) or 0), w + float(_num(r[wc]) or 0))
    sums = {s: (sum(v for v, _ in d.values()), sum(w for _, w in d.values())) for s, d in data.items()}
    if sums["c"][1] == 0 or sums["p"][1] == 0:
        raise ToolError("kitagawa: суммарный вес периода равен нулю")
    mix = rate = 0.0
    for e in sorted(set(data["c"]) | set(data["p"])):
        vc_, wc_ = data["c"].get(e, (0.0, 0.0))
        vp_, wp_ = data["p"].get(e, (0.0, 0.0))
        rc = vc_ / wc_ if wc_ else None
        rp = vp_ / wp_ if wp_ else None
        rc = rp if rc is None else rc         # элемента нет в периоде: ставка — из другого периода
        rp = rc if rp is None else rp
        if rc is None:
            continue
        Wc, Wp = wc_ / sums["c"][1], wp_ / sums["p"][1]
        mix += (Wc - Wp) * (rc + rp) / 2
        rate += (Wc + Wp) / 2 * (rc - rp)
    Rc, Rp = sums["c"][0] / sums["c"][1], sums["p"][0] / sums["p"][1]
    delta = Rc - Rp
    if abs(mix + rate - delta) > _tol(meta["tolerance"], Rc, Rp):
        raise ToolError("kitagawa: тождество нарушено: структура + ставка ≠ Δ")
    f = Facts()
    for k, v in (("delta", delta), ("mix", mix), ("rate", rate)):
        f.add(k, v, **meta["unit"])
    return f


def _L(a: float, b: float) -> float:
    if a == b:
        return a
    return (a - b) / (math.log(a) - math.log(b))


def _lmdi(rows, args, meta) -> Facts:
    pc, factors = meta["period_col"], list(args.get("factors") or [])
    if len(factors) < 2:
        raise ToolError("lmdi: нужно не меньше двух множителей (factors)")
    for c in factors:
        _col(rows, c, "множитель")
    by = _by(args)
    data = {"c": {}, "p": {}}
    for r in rows:
        side = "c" if str(r[pc]) == str(args["current"]) else "p" if str(r[pc]) == str(args["previous"]) else None
        if side:
            k = _key(r, by)
            if k in data[side]:
                raise ToolError(f"lmdi: элемент {k} встречается в периоде больше одного раза")
            data[side][k] = [float(_num(r[c]) or 0) for c in factors]
    effects = {c: 0.0 for c in factors}
    total_c = total_p = 0.0
    for e in sorted(set(data["c"]) | set(data["p"])):
        xc = data["c"].get(e, [0.0] * len(factors))
        xp = data["p"].get(e, [0.0] * len(factors))
        if any(a < 0 or b < 0 for a, b in zip(xc, xp)) or any((a > 0 > b) or (b > 0 > a) for a, b in zip(xc, xp)):
            raise ToolError(f"lmdi: элемент {e}: смена знака или отрицательный множитель — метод неприменим")
        vc, vp = math.prod(xc), math.prod(xp)
        total_c += vc
        total_p += vp
        if vc == 0 and vp == 0:
            continue
        if vc > 0 and vp > 0:
            lw = _L(vc, vp)
            for c, a, b in zip(factors, xc, xp):
                effects[c] += lw * math.log(a / b)
            continue
        zero_side = xc if vc == 0 else xp        # конвенция модуля: изменение поровну между нулевыми множителями
        zeros = [c for c, x in zip(factors, zero_side) if x == 0]
        for c in zeros:
            effects[c] += (vc - vp) / len(zeros)
    delta = total_c - total_p
    if abs(sum(effects.values()) - delta) > _tol(meta["tolerance"], total_c, total_p):
        raise ToolError("lmdi: тождество нарушено: сумма эффектов ≠ Δ")
    f = Facts()
    f.add("delta", delta, **meta["unit"])
    for c in factors:
        f.add(f"effect.{c}", effects[c], **meta["unit"])
    return f


def top_contributors(rows, args, meta) -> Facts:
    elems, contrib, delta, tc, tp = _by_element(rows, args, meta)
    n = int(args.get("n") or 3)
    ups = sorted((e for e in elems if contrib[e] > 0), key=lambda e: (-contrib[e], e))[:n]
    downs = sorted((e for e in elems if contrib[e] < 0), key=lambda e: (contrib[e], e))[:n]
    f = Facts()
    for e in ups + downs:
        f.add(f"contrib.{e}", contrib[e], **meta["unit"])
        f.add(f"share.{e}", _ratio(contrib[e], delta) if delta != 0 else None, unit="ratio",
              format={"style": "percent", "decimals": 1})
    for i, e in enumerate(ups, 1):
        f.add(f"rank_up.{e}", i, unit="rank")
    for i, e in enumerate(downs, 1):
        f.add(f"rank_down.{e}", i, unit="rank")
    return f


def trend(rows, args, meta) -> Facts:
    pc, vc = meta["period_col"], meta["value_col"]
    _col(rows, pc, "период"), _col(rows, vc, "значение")
    series = {}
    for r in rows:
        series[str(r[pc])] = series.get(str(r[pc]), 0.0) + float(_num(r[vc]) or 0)
    ys = [series[k] for k in sorted(series)]
    f = Facts()
    if len(ys) < 2:
        return f.add("direction", "flat").add("slope", None).add("acceleration", None)
    n = len(ys)
    xm, ym = (n - 1) / 2, sum(ys) / n
    slope = sum((i - xm) * (y - ym) for i, y in enumerate(ys)) / sum((i - xm) ** 2 for i in range(n))
    acc = None
    if n >= 3:
        d2 = [ys[i + 2] - 2 * ys[i + 1] + ys[i] for i in range(n - 2)]
        acc = sum(d2) / len(d2)
    direction = "up" if slope > 0 else "down" if slope < 0 else "flat"
    return f.add("direction", direction).add("slope", slope, **meta["unit"]).add("acceleration", acc, **meta["unit"])


TOOLS = {"compare": compare, "decompose": decompose, "top_contributors": top_contributors, "trend": trend}
