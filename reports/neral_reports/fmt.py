"""Форматирование чисел кодом (R13): формат задаёт факт и описание данных, а не модель. Локаль ru-RU."""

NBSP = " "
UNITS = {"rub": "₽", "pct": "%", "units": "шт.", "usd": "$", "eur": "€"}


def _group(int_part: str) -> str:
    neg = int_part.startswith("-")
    d = int_part.lstrip("-")
    groups = []
    while len(d) > 3:
        groups.insert(0, d[-3:])
        d = d[:-3]
    groups.insert(0, d)
    return ("−" if neg else "") + NBSP.join(groups)


def number(value, decimals: int) -> str:
    s = f"{float(value):.{decimals}f}" if decimals > 0 else str(int(round(float(value))))
    if s in ("-0", "-0.0") or s.startswith("-0.") and float(s) == 0:
        s = s[1:]
    if "." in s:
        i, f = s.split(".")
        return _group(i) + "," + f
    return _group(s)


def fact(f: dict) -> str:
    v = f.get("value")
    if v is None:
        return "—"
    if isinstance(v, str):
        return v
    fmt = f.get("format") or {}
    if fmt.get("style") == "percent" or f.get("unit") == "ratio":
        return number(float(v) * 100, int(fmt.get("decimals", 1))) + NBSP + "%"
    if isinstance(v, int) or float(v).is_integer():
        dec = int(fmt.get("decimals", 0))
    else:
        dec = int(fmt.get("decimals", 2))
    out = number(v, dec)
    unit = UNITS.get(f.get("unit") or "", "")
    return out + (NBSP + unit if unit else "")
