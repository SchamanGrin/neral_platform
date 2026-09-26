"""Выгрузка границ городов и адресных зданий из OpenStreetMap с локальным кэшем.

Границы — Nominatim (polygon_geojson), здания — Overpass API: объекты building
с тегами addr:street и addr:housenumber, координата — центр (center) здания.
Всё кэшируется в cache/osm/, повторный запуск в сеть не ходит.
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

UA = "aurevia-gen/1.0 (Neral demo synthetic dataset)"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS_MIRRORS = [
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]


def _get(url: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _post(url: str, data: str, timeout: int = 900) -> bytes:
    body = urllib.parse.urlencode({"data": data}).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def city_boundary(city: dict, cache_dir: Path) -> dict:
    """Возвращает {'osm_id': int, 'geojson': {...}} для границы города."""
    path = cache_dir / f"boundary_{city['city_id']:02d}.json"
    if path.exists():
        return json.loads(path.read_text())
    params = {"format": "json", "polygon_geojson": 1, "limit": 5, "country": "Russia"}
    if city.get("osm_relation_id"):
        url = ("https://nominatim.openstreetmap.org/lookup?format=json&polygon_geojson=1&osm_ids=R"
               f"{city['osm_relation_id']}")
    else:
        params["city"] = city["osm_query"]
        url = NOMINATIM + "?" + urllib.parse.urlencode(params)
    res = json.loads(_get(url))
    res = [r for r in res if r.get("osm_type") == "relation"
           and r.get("geojson", {}).get("type") in ("Polygon", "MultiPolygon")]
    if not res:
        raise RuntimeError(f"Не найдена граница города {city['city_name']}")
    r = res[0]
    out = {"osm_id": int(r["osm_id"]), "display_name": r["display_name"], "geojson": r["geojson"]}
    path.write_text(json.dumps(out, ensure_ascii=False))
    time.sleep(1.1)  # политика Nominatim: не чаще 1 запроса в секунду
    return out


def city_buildings(city: dict, osm_id: int, cache_dir: Path) -> list[dict]:
    """Адресные здания в границах города: [{'osm', 'street', 'house', 'lat', 'lon'}].

    Чтобы не качать все здания мегаполиса, на сервере берётся псевдослучайная доля:
    номера домов, числовая часть которых оканчивается на цифры из city['osm_digits'].
    Такая выборка равномерна по территории и сохраняет пропорцию плотности застройки.
    """
    path = cache_dir / f"buildings_{city['city_id']:02d}.json"
    if path.exists():
        return json.loads(path.read_text())["items"]
    digits = city.get("osm_digits", "37")
    rx = f"^[0-9]*[{digits}]($|[^0-9])"
    q = f"""[out:csv(::type,::id,::lat,::lon,"addr:street","addr:housenumber";false)][timeout:1500];
area(id:{3600000000 + osm_id})->.a;
(way["building"]["addr:street"]["addr:housenumber"~"{rx}"](area.a);
 relation["building"]["addr:street"]["addr:housenumber"~"{rx}"](area.a););
out center;"""
    last = None
    for attempt in range(8):
        url = OVERPASS_MIRRORS[attempt % len(OVERPASS_MIRRORS)]
        try:
            raw = _post(url, q, timeout=3600).decode("utf-8")
            if raw.lstrip().startswith("<"):
                raise RuntimeError("HTML-ответ вместо CSV (перегрузка зеркала)")
            break
        except Exception as e:  # сеть/перегрузка зеркала — пробуем следующее
            last = e
            time.sleep(10 * (attempt + 1))
    else:
        raise RuntimeError(f"Overpass недоступен для {city['city_name']}: {last}")
    out = []
    for line in raw.splitlines():
        f = line.split("\t")
        if len(f) < 6 or not f[2] or not f[4] or not f[5]:
            continue
        out.append({"osm": f[0][0] + f[1], "street": f[4].strip(), "house": f[5].strip(),
                    "lat": float(f[2]), "lon": float(f[3])})
    path.write_text(json.dumps({"digits": digits, "items": out}, ensure_ascii=False))
    return {"digits": digits, "items": out}["items"]


def load_all(cities: list[dict], cache_dir: Path, log=print) -> dict[int, dict]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    res = {}
    for c in cities:
        b = city_boundary(c, cache_dir)
        bl = city_buildings(c, b["osm_id"], cache_dir)
        log(f"  OSM {c['city_name']}: relation {b['osm_id']}, адресных зданий {len(bl)}")
        res[c["city_id"]] = {"boundary": b, "buildings": bl}
    return res
