"""Измерения: география, сети, точки universe, коммерческая иерархия, ответственные."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.optimize import linear_sum_assignment
from sklearn.cluster import KMeans

from . import geo

STREET_ABBR = [
    (r"^улица\s+|\s+улица$", "ул. "), (r"^проспект\s+|\s+проспект$", "просп. "),
    (r"^переулок\s+|\s+переулок$", "пер. "), (r"^бульвар\s+|\s+бульвар$", "бул. "),
    (r"^шоссе\s+|\s+шоссе$", "ш. "), (r"^площадь\s+|\s+площадь$", "пл. "),
    (r"^набережная\s+|\s+набережная$", "наб. "), (r"^проезд\s+|\s+проезд$", "пр-д "),
    (r"^тупик\s+|\s+тупик$", "туп. "), (r"^микрорайон\s+|\s+микрорайон$", "мкр. "),
]


def short_street(s: str) -> str:
    s = " ".join(s.split())
    for pat, rep in STREET_ABBR:
        m = re.search(pat, s, flags=re.IGNORECASE)
        if m:
            rest = (s[:m.start()] + s[m.end():]).strip()
            return f"{rep.strip()} {rest}"
    return s


@dataclass
class Dims:
    cities: pd.DataFrame        # city_id, city_name, subject_name, federal_district, population, capacity, zone, region, x, y
    channels: pd.DataFrame
    retailers: pd.DataFrame
    outlets: pd.DataFrame       # outlet_id, outlet_name, retailer_id, channel_id, city_id, address, latitude, longitude, territory_id, is_brand
    units: pd.DataFrame         # dim_commercial_unit
    bridge: pd.DataFrame
    polygons: dict              # city_id -> geo polygon (list of rings)


# ---------------------------------------------------------------- распределение с округлением

def largest_remainder(total: int, weights: np.ndarray, minimum: int = 0) -> np.ndarray:
    w = np.asarray(weights, dtype=float)
    base = np.full(len(w), minimum, dtype=int)
    rest = total - base.sum()
    raw = w / w.sum() * rest
    out = np.floor(raw).astype(int)
    rem = rest - out.sum()
    order = np.argsort(-(raw - out))
    out[order[:rem]] += 1
    return base + out


# ---------------------------------------------------------------- ответственные

SURNAMES = ["Иванов", "Смирнов", "Кузнецов", "Попов", "Васильев", "Петров", "Соколов", "Михайлов", "Новиков",
            "Фёдоров", "Морозов", "Волков", "Алексеев", "Лебедев", "Семёнов", "Егоров", "Павлов", "Козлов",
            "Степанов", "Николаев", "Орлов", "Андреев", "Макаров", "Никитин", "Захаров", "Зайцев", "Соловьёв",
            "Борисов", "Яковлев", "Григорьев", "Романов", "Воробьёв", "Сергеев", "Кузьмин", "Фролов",
            "Александров", "Дмитриев", "Королёв", "Гусев", "Киселёв", "Ильин", "Максимов", "Поляков",
            "Сорокин", "Виноградов", "Ковалёв", "Белов", "Медведев", "Антонов", "Тарасов", "Жуков", "Баранов",
            "Филиппов", "Комаров", "Давыдов", "Беляев", "Герасимов", "Богданов", "Осипов", "Сидоров",
            "Матвеев", "Титов", "Марков", "Миронов", "Крылов", "Куликов", "Карпов", "Власов", "Мельников"]
MALE = ["Александр", "Дмитрий", "Максим", "Сергей", "Андрей", "Алексей", "Артём", "Илья", "Кирилл", "Михаил",
        "Никита", "Матвей", "Роман", "Егор", "Иван", "Павел", "Владимир", "Денис", "Евгений", "Константин"]
FEMALE = ["Анна", "Мария", "Елена", "Ольга", "Наталья", "Татьяна", "Ирина", "Екатерина", "Светлана", "Юлия",
          "Анастасия", "Дарья", "Марина", "Алина", "Ксения", "Виктория", "Полина", "Евгения", "Людмила", "Вера"]
PATRON = ["Александров", "Дмитриев", "Сергеев", "Андреев", "Алексеев", "Михайлов", "Иванов", "Павлов",
          "Владимиров", "Викторов", "Николаев", "Петров", "Юрьев", "Олегов", "Игорев", "Евгеньев",
          "Константинов", "Борисов", "Григорьев", "Анатольев"]


def _female_surname(s: str) -> str:
    return s + "а"


def _patronymic(base: str, female: bool) -> str:
    return base + ("на" if female else "ич")   # Сергеев → Сергеевич / Сергеевна


def make_people(n: int, rng: np.random.Generator) -> list[str]:
    seen, out = set(), []
    while len(out) < n:
        female = rng.random() < 0.45
        sur = SURNAMES[rng.integers(len(SURNAMES))]
        if sur in seen:
            continue
        name = (FEMALE if female else MALE)[rng.integers(20)]
        pat = _patronymic(PATRON[rng.integers(len(PATRON))], female)
        seen.add(sur)
        out.append(f"{_female_surname(sur) if female else sur} {name} {pat}")
    return out


# ---------------------------------------------------------------- территории

DIRS = ["Восток", "Северо-Восток", "Север", "Северо-Запад", "Запад", "Юго-Запад", "Юг", "Юго-Восток"]


def direction_names(centroids: np.ndarray, center: np.ndarray) -> list[str]:
    k = len(centroids)
    if k == 1:
        return [""]
    d = centroids - center
    if k == 2:
        dx, dy = centroids[1] - centroids[0]
        if abs(dx) >= abs(dy):
            return ["Запад", "Восток"] if dx > 0 else ["Восток", "Запад"]
        return ["Юг", "Север"] if dy > 0 else ["Север", "Юг"]
    names = [""] * k
    idx = list(range(k))
    if k >= 5:
        c = int(np.argmin(np.hypot(d[:, 0], d[:, 1])))
        names[c] = "Центр"
        idx.remove(c)
    ang = np.degrees(np.arctan2(d[idx, 1], d[idx, 0])) % 360
    dir_ang = np.arange(8) * 45.0
    cost = np.abs(((ang[:, None] - dir_ang[None, :]) + 180) % 360 - 180)
    r, cidx = linear_sum_assignment(cost)
    for i, j in zip(r, cidx):
        names[idx[i]] = DIRS[j]
    return names


# ---------------------------------------------------------------- построение

def build(cfg: dict, osm_data: dict, rng: np.random.Generator, log=print) -> Dims:
    cities = pd.DataFrame(cfg["cities"]).rename(columns={"subject": "subject_name", "fd": "federal_district"})
    city_zone, city_region = {}, {}
    for zone, regions in cfg["commercial"]["zones"].items():
        for region, cl in regions.items():
            for c in cl:
                city_zone[c], city_region[c] = zone, region
    cities["zone"] = cities.city_name.map(city_zone)
    cities["region"] = cities.city_name.map(city_region)
    assert cities.zone.notna().all(), "город без коммерческой зоны"
    cities["cap"] = cities.population * cities.capacity

    polygons = {cid: geo.geojson_rings(osm_data[cid]["boundary"]["geojson"]) for cid in cities.city_id}

    channels = pd.DataFrame({"channel_id": [int(k) for k in cfg["channels"]],
                             "channel_name": list(cfg["channels"].values())})
    retailers = pd.DataFrame([{k: r[k] for k in ("retailer_id", "name", "channel", "outlets", "brand_outlets",
                                                  "size", "price", "perf")} for r in cfg["retailers"]])
    retailers = retailers.rename(columns={"name": "retailer_name", "channel": "channel_id"})

    # --- точки по сетям и городам пропорционально ёмкости
    name2id = dict(zip(cities.city_name, cities.city_id))
    cap = dict(zip(cities.city_id, cities.cap))
    alloc = []  # (retailer_id, city_id, n)
    for r in cfg["retailers"]:
        fp = [c["city_id"] for c in cfg["cities"]] if r["footprint"] == "all" else [name2id[c] for c in r["footprint"]]
        n = largest_remainder(r["outlets"], np.array([cap[c] for c in fp]), minimum=1)
        alloc += [(r["retailer_id"], c, int(k)) for c, k in zip(fp, n)]
    alloc = pd.DataFrame(alloc, columns=["retailer_id", "city_id", "n"])
    need = alloc.groupby("city_id").n.sum()

    rows = []
    salon_names = cfg["salon_names"]
    rname = dict(zip(retailers.retailer_id, retailers.retailer_name))
    rchan = dict(zip(retailers.retailer_id, retailers.channel_id))
    for cid in cities.city_id:
        bl = pd.DataFrame(osm_data[cid]["buildings"])
        bl["street"] = bl.street.map(short_street)
        bl["house"] = bl.house.str.replace(r"\s+", " ", regex=True)
        bl["key"] = (bl.street.str.lower().str.replace("ё", "е") + "|" + bl.house.str.lower())
        bl = bl.drop_duplicates("key")
        inside = geo.points_in_rings(bl.lon.to_numpy(), bl.lat.to_numpy(), polygons[cid])
        bl = bl[inside]
        n = int(need[cid])
        if len(bl) < n:
            raise RuntimeError(f"{cid}: адресных зданий {len(bl)} < нужно {n}")
        pick = bl.iloc[rng.choice(len(bl), size=n, replace=False)].reset_index(drop=True)
        a = alloc[alloc.city_id == cid]
        rids = np.repeat(a.retailer_id.to_numpy(), a.n.to_numpy())
        rng.shuffle(rids)
        pick["retailer_id"] = rids
        pick["city_id"] = cid
        rows.append(pick)
    out = pd.concat(rows, ignore_index=True)
    out["channel_id"] = out.retailer_id.map(rchan)
    out["address"] = out.street + ", " + out.house
    sal = rng.integers(len(salon_names), size=len(out))
    out["outlet_name"] = np.where(
        out.channel_id == 3,
        [f"Салон красоты «{salon_names[i]}», {a}" for i, a in zip(sal, out.address)],
        out.retailer_id.map(rname) + ", " + out.address)
    out["latitude"] = out.lat.round(6)
    out["longitude"] = out.lon.round(6)
    # стабильный порядок: город, сеть, адрес
    out = out.sort_values(["city_id", "retailer_id", "address"]).reset_index(drop=True)
    out["outlet_id"] = np.arange(1, len(out) + 1)

    # --- точки бренда (август 2026) внутри каждой сети
    out["is_brand"] = False
    for r in cfg["retailers"]:
        idx = out.index[out.retailer_id == r["retailer_id"]].to_numpy()
        # вероятность выбора чуть выше в крупных городах — бренд начинал с миллионников
        w = out.loc[idx, "city_id"].map(dict(zip(cities.city_id, cities.millionaire))).map({True: 1.15, False: 1.0}).to_numpy()
        sel = rng.choice(idx, size=r["brand_outlets"], replace=False, p=w / w.sum())
        out.loc[sel, "is_brand"] = True

    # --- территории продаж: k-means по точкам города
    tp = cfg["territories_per_city"]
    x, y = geo.project(out.longitude.to_numpy(), out.latitude.to_numpy())
    out["x"], out["y"] = x, y
    terr_rows = []
    out["territory_key"] = ""
    for c in cities.itertuples():
        k = tp.get(c.city_name, tp["default_millionaire"] if c.millionaire else tp["default_other"])
        m = (out.city_id == c.city_id).to_numpy()
        pts = np.c_[out.x[m], out.y[m]]
        if k == 1:
            lab = np.zeros(len(pts), dtype=int)
            cent = pts.mean(axis=0, keepdims=True)
            names = [""]
        else:
            axis = cfg.get("territory_axis", {}).get(c.city_name)
            feat = pts[:, [0]] if axis == "x" else pts[:, [1]] if axis == "y" else pts
            km = KMeans(n_clusters=k, n_init=10, random_state=int(rng.integers(1 << 30))).fit(feat)
            lab = km.labels_
            cent = np.array([pts[lab == j].mean(axis=0) for j in range(k)])
            names = direction_names(cent, pts.mean(axis=0))
            if axis and k == 2:
                i = 0 if axis == "x" else 1
                lo_hi = ["Запад", "Восток"] if axis == "x" else ["Юг", "Север"]
                names = [lo_hi[int(cent[j, i] > cent[1 - j, i])] for j in range(2)]
        for j in range(k):
            tname = c.city_name if not names[j] else f"{c.city_name} — {names[j]}"
            terr_rows.append({"city_id": c.city_id, "unit_name": tname, "zone": c.zone, "region": c.region})
        out.loc[m, "territory_key"] = [c.city_name if not names[j] else f"{c.city_name} — {names[j]}" for j in lab]
    cities["x"], cities["y"] = geo.project(
        np.array([geo.rings_centroid(polygons[c])[0] for c in cities.city_id]),
        np.array([geo.rings_centroid(polygons[c])[1] for c in cities.city_id]))

    # --- коммерческие единицы
    cc = cfg["commercial"]
    units = []
    uid = 1
    units.append({"commercial_unit_id": uid, "parent_commercial_unit_id": None, "level": 1, "unit_name": cc["country"]["name"]})
    zone_id, region_id = {}, {}
    for zone, regions in cc["zones"].items():
        uid += 1
        zone_id[zone] = uid
        units.append({"commercial_unit_id": uid, "parent_commercial_unit_id": 1, "level": 2, "unit_name": zone})
    for zone, regions in cc["zones"].items():
        for region in regions:
            uid += 1
            region_id[region] = uid
            units.append({"commercial_unit_id": uid, "parent_commercial_unit_id": zone_id[zone], "level": 3, "unit_name": region})
    terr_id = {}
    for t in terr_rows:
        uid += 1
        terr_id[t["unit_name"]] = uid
        units.append({"commercial_unit_id": uid, "parent_commercial_unit_id": region_id[t["region"]], "level": 4,
                      "unit_name": t["unit_name"]})
    units = pd.DataFrame(units)
    units["parent_commercial_unit_id"] = units.parent_commercial_unit_id.astype("Int64")
    units["level_name"] = units.level.map({int(k): v for k, v in cc["level_names"].items()})
    pos = {1: cc["country"]["position"], **{int(k): v for k, v in cc["positions"].items()}}
    units["manager_position"] = units.level.map(pos)
    units["manager_name"] = make_people(len(units), rng)
    out["territory_id"] = out.territory_key.map(terr_id)
    bridge = out[["outlet_id", "territory_id"]].rename(columns={"territory_id": "commercial_unit_id"})

    log(f"  universe {len(out)} точек, точек бренда {int(out.is_brand.sum())}, территорий {len(terr_rows)}")
    return Dims(cities=cities, channels=channels, retailers=retailers, outlets=out, units=units,
                bridge=bridge, polygons=polygons)
