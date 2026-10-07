"""Каноническая сериализация (В8): JSON без float-неоднозначностей, sha256; типизированные значения строк источника.

Значения строк кодируются обратимо: `numeric` → `{"$dec": "<нормализованная строка>"}`, дата → `{"$date": …}`,
время с поясом → `{"$ts": "…Z"}` (UTC). Тулы получают значения из этого кода — одинаково при прогоне и повторе.
"""

import datetime as dt
import hashlib
import json
from decimal import Decimal


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256(obj) -> str:
    return hashlib.sha256(dumps(obj).encode("utf-8")).hexdigest()


def _dec(d: Decimal) -> str:
    if d == 0:
        return "0"
    s = format(d.normalize(), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def encode(v):
    if v is None or isinstance(v, (bool, str)):
        return v
    if isinstance(v, int):
        return v if abs(v) <= 2 ** 53 - 1 else {"$dec": str(v)}
    if isinstance(v, Decimal):
        return {"$dec": _dec(v)}
    if isinstance(v, float):
        return {"$dec": _dec(Decimal(repr(v)))}
    if isinstance(v, dt.datetime):
        if v.tzinfo is not None:
            v = v.astimezone(dt.timezone.utc).replace(tzinfo=None)
            return {"$ts": v.isoformat() + "Z"}
        return {"$ts": v.isoformat()}
    if isinstance(v, dt.date):
        return {"$date": v.isoformat()}
    return str(v)


def decode(v):
    if isinstance(v, dict):
        if "$dec" in v:
            return Decimal(v["$dec"])
        if "$date" in v:
            return dt.date.fromisoformat(v["$date"])
        if "$ts" in v:
            return v["$ts"]
    return v


def plain(v):
    """Для передачи коду пакета через JSON: Decimal → int / float, дата → ISO."""
    v = decode(v) if isinstance(v, dict) else v
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return v
