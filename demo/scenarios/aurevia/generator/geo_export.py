"""Геометрия карты дашборда → GeoJSON для сервиса визуализации (web/data/geo).

python -m neral_core run aurevia geo_export [--out web/data/geo]

- background.geojson — все субъекты РФ, серая подложка;
- nodes.geojson — полигоны узлов обеих иерархий из aurevia_mart.geo_node (node_id, parent_id, view, level, name,
  lx/ly — точка подписи).

Коммерческая иерархия (cd): регион продаж = субъекты его городов, плюс субъекты без наших городов,
присоединённые к соседнему региону наращиванием по смежности (зоны и регионы сплошные и покрывают
страну); зона = объединение её регионов; территория продаж = ячейки Вороного точек территории внутри
границы города. Административная (ce): ФО и субъекты — границы OSM, город — граница города.
Границы субъектов и ФО берутся из OSM (Overpass — индекс, Nominatim — полигоны) с кэшем в scenarios/aurevia/cache/osm.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import MultiPoint, mapping, shape
from shapely.ops import unary_union, voronoi_diagram

from neral_core import scenario as platform

from . import db, osm

ROOT = Path(__file__).resolve().parent.parent

# Субъекты: коды RU-* из OSM плюс Крым и Севастополь (отдельные relation без ISO-кода; дубли UA-* не берём)
EXTRA_SUBJECTS = {3795586: "Республика Крым", 3788485: "Севастополь"}
INDEX_QUERY = """[out:json][timeout:600];
area["ISO3166-1"="RU"]["admin_level"="2"]->.ru;
rel(area.ru)["boundary"="administrative"]["admin_level"~"^(3|4)$"];
out tags;"""


def admin_index(cache: Path) -> dict:
    path = cache / "subjects_index.json"
    if not path.exists():
        last = None
        for url in osm.OVERPASS_MIRRORS:
            try:
                path.write_text(osm._post(url, INDEX_QUERY, timeout=900).decode("utf-8"))
                break
            except Exception as e:  # перегрузка зеркала — следующее
                last = e
        else:
            raise RuntimeError(f"Overpass недоступен: {last}")
    subjects, districts = {}, {}
    for e in json.loads(path.read_text())["elements"]:
        t = e["tags"]
        if t.get("admin_level") == "3":
            districts[e["id"]] = t["name"]
        elif t.get("ISO3166-2", "").startswith("RU-") or e["id"] in EXTRA_SUBJECTS:
            subjects[e["id"]] = EXTRA_SUBJECTS.get(e["id"], t.get("name:ru", t["name"]))
    return {"subjects": subjects, "districts": districts}


def admin_polygons(ids: list[int], cache: Path) -> dict[int, dict]:
    """Полигоны relation через Nominatim lookup (упрощение на сервере, пакеты по 50)."""
    path = cache / "admin_polygons.json"
    have = {int(k): v for k, v in json.loads(path.read_text()).items()} if path.exists() else {}
    need = [i for i in ids if i not in have]
    for k in range(0, len(need), 50):
        chunk = need[k:k + 50]
        q = urllib.parse.urlencode({"format": "json", "polygon_geojson": 1, "polygon_threshold": 0.005,
                                    "osm_ids": ",".join(f"R{i}" for i in chunk)})
        for r in json.loads(osm._get("https://nominatim.openstreetmap.org/lookup?" + q, timeout=600)):
            if r.get("osm_type") == "relation" and r["geojson"]["type"] in ("Polygon", "MultiPolygon"):
                have[int(r["osm_id"])] = r["geojson"]
        path.write_text(json.dumps(have))
        time.sleep(1.1)  # политика Nominatim
    missing = [i for i in ids if i not in have]
    if missing:
        raise RuntimeError(f"Nominatim не вернул полигоны: {missing}")
    return have


def unwrap_antimeridian(g):
    """Чукотка пересекает 180°: западные долготы переносим в 180…190, чтобы полигон не «рвался»."""
    return shapely.transform(g, lambda xy: np.c_[np.where(xy[:, 0] < 0, xy[:, 0] + 360, xy[:, 0]), xy[:, 1]])


def polygonal(g):
    """Только площадные части: make_valid и пересечения могут вернуть коллекцию с линиями и точками."""
    parts = [p for p in shapely.get_parts(g) if p.geom_type in ("Polygon", "MultiPolygon") and not p.is_empty]
    return unary_union(parts)


def clean(g, tol: float):
    g = polygonal(shapely.make_valid(g))
    g = polygonal(shapely.make_valid(g.simplify(tol, preserve_topology=True)))
    return polygonal(shapely.set_precision(g, 1e-5))


def label_point(g):
    """Точка подписи: полюс недоступности самой крупной части."""
    parts = list(g.geoms) if g.geom_type == "MultiPolygon" else [g]
    big = max(parts, key=lambda p: p.area)
    p = shapely.ops.polylabel(big, tolerance=max(big.length / 2000, 1e-4))
    return round(p.x, 5), round(p.y, 5)


def grow_regions(subjects: dict[int, object], seeds: dict[int, int]) -> dict[int, int]:
    """Субъект → регион продаж. Семена — субъекты с нашими городами; остальные присоединяются к соседу
    (касание с допуском 0,05°), при нескольких кандидатах — к региону с ближайшим семенем.
    Изолированные (Калининград) — к ближайшему семени."""
    ids = list(subjects)
    buf = {i: subjects[i].buffer(0.05) for i in ids}
    cen = {i: subjects[i].representative_point() for i in ids}
    tree = shapely.STRtree([buf[i] for i in ids])
    nbrs = {i: {ids[j] for j in tree.query(buf[i], predicate="intersects") if ids[j] != i} for i in ids}
    owner = dict(seeds)
    seed_pts = {r: [cen[s] for s, rr in seeds.items() if rr == r] for r in set(seeds.values())}

    def dist(i, r):
        return min(cen[i].distance(p) for p in seed_pts[r])

    while True:
        front = {i: {owner[n] for n in nbrs[i] if n in owner} for i in ids if i not in owner}
        front = {i: rs for i, rs in front.items() if rs}
        if not front:
            break
        for i, rs in front.items():
            owner[i] = min(rs, key=lambda r: dist(i, r))
    for i in ids:
        if i not in owner:
            owner[i] = min(seed_pts, key=lambda r: dist(i, r))
    return owner


def territory_cells(outlets, city_poly) -> dict[int, object]:
    """Ячейки Вороного точек, объединённые по территории и обрезанные границей города."""
    pts = MultiPoint(list(zip(outlets.longitude, outlets.latitude)))
    cells = voronoi_diagram(pts, envelope=city_poly.envelope.buffer(0.05))
    tree = shapely.STRtree(list(cells.geoms))
    terr = np.asarray(outlets.territory_id)
    xy = shapely.points(np.c_[outlets.longitude, outlets.latitude])
    cell_of = tree.query(xy, predicate="within")  # (индекс точки, индекс ячейки)
    by_terr: dict[int, list] = {}
    for pi, ci in zip(*cell_of):
        by_terr.setdefault(int(terr[pi]), []).append(cells.geoms[ci])
    out = {}
    for t, cs in by_terr.items():
        g = unary_union(cs).intersection(city_poly)
        out[t] = g.buffer(0.002).buffer(-0.002)  # сглаживаем «лесенку» ячеек
    return out


def build(cfg: dict, out_dir: Path, log=print):
    import pandas as pd

    cache = ROOT / cfg["osm"]["cache_dir"]
    mart = cfg["db"]["mart_schema"]
    conn = db.connect()
    q = lambda sql: pd.read_sql(sql, conn)  # noqa: E731
    nodes = q(f"SELECT * FROM {mart}.geo_node")
    outlets = q(f"SELECT outlet_id, city_id, territory_id, latitude::float, longitude::float FROM {mart}.dim_outlet")
    terr_region = q(f"SELECT node_id, parent_id FROM {mart}.geo_node WHERE view = 'cd'")

    idx = admin_index(cache)
    polys = admin_polygons(sorted(idx["subjects"]) + sorted(idx["districts"]), cache)
    subj = {i: unwrap_antimeridian(shapely.make_valid(shape(polys[i]))) for i in idx["subjects"]}
    dist = {idx["districts"][i]: unwrap_antimeridian(shapely.make_valid(shape(polys[i]))) for i in idx["districts"]}
    log(f"  OSM: субъектов {len(subj)}, федеральных округов {len(dist)}")

    city_poly = {}
    for c in cfg["cities"]:
        b = json.loads((cache / f"boundary_{c['city_id']:02d}.json").read_text())
        city_poly[c["city_id"]] = shapely.make_valid(shape(b["geojson"]))

    # субъект каждого нашего города — по попаданию точки внутри границы города
    tree = shapely.STRtree(list(subj.values()))
    sid = list(subj)
    city_subject = {}
    for cid, g in city_poly.items():
        hit = tree.query(g.representative_point(), predicate="within")
        if len(hit) != 1:
            raise RuntimeError(f"Город {cid}: найдено субъектов {len(hit)}")
        city_subject[cid] = sid[hit[0]]

    parent = dict(zip(terr_region.node_id, terr_region.parent_id))
    terr_city = nodes[(nodes["view"] == "cd") & nodes.is_leaf].set_index("node_id").city_id.astype(int)
    seeds = {}
    for t, cid in terr_city.items():
        seeds.setdefault(city_subject[cid], set()).add(parent[t])
    for s, rs in seeds.items():
        if len(rs) > 1:
            raise RuntimeError(f"Субъект {subj[s]}: города в разных регионах продаж {rs}")
    region_of = grow_regions(subj, {s: rs.pop() for s, rs in seeds.items()})

    geo: dict[str, object] = {}
    for r in set(region_of.values()):
        geo[r] = unary_union([subj[s] for s, rr in region_of.items() if rr == r])
    for z in nodes[(nodes["view"] == "cd") & (nodes.level == 2)].node_id:
        geo[z] = unary_union([g for r, g in list(geo.items()) if parent.get(r) == z])
    for cid, g in city_poly.items():
        o = outlets[outlets.city_id == cid]
        for t, cell in territory_cells(o, g).items():
            geo[f"cd:{t}"] = cell
    ce = nodes[nodes["view"] == "ce"].set_index("node_id")
    for nid, n in ce.iterrows():
        if n.level == 2:
            geo[nid] = dist[n.node_name.replace(" ФО", " федеральный округ")]
        elif n.level == 4:
            geo[nid] = city_poly[int(n.city_id)]
    for nid, n in ce[ce.level == 3].iterrows():
        kids = ce[(ce.parent_id == nid)]
        geo[nid] = subj[city_subject[int(kids.city_id.iloc[0])]]

    feats = []
    for _, n in nodes.iterrows():
        if n.node_id not in geo:
            continue
        tol = 0.0005 if n.level == 4 else 0.01
        g = clean(geo[n.node_id], tol)
        lx, ly = label_point(g)
        feats.append({"type": "Feature", "geometry": mapping(g),
                      "properties": {"node_id": n.node_id, "parent_id": n.parent_id, "view": n["view"],
                                     "level": int(n.level), "name": n.node_name, "lx": lx, "ly": ly}})
    bg = [{"type": "Feature", "geometry": mapping(clean(g, 0.02)), "properties": {"name": subj_name}}
          for (i, g), subj_name in zip(subj.items(), (idx["subjects"][i] for i in subj))]

    out_dir.mkdir(parents=True, exist_ok=True)
    for name, fs in (("nodes.geojson", feats), ("background.geojson", bg)):
        (out_dir / name).write_text(json.dumps({"type": "FeatureCollection", "features": fs},
                                               ensure_ascii=False, separators=(",", ":")))
        log(f"  {out_dir / name}: {len(fs)} объектов, {(out_dir / name).stat().st_size / 1e6:.1f} МБ")
    missing = sorted(set(nodes.node_id) - set(geo) - {"cd", "ce"})
    if missing:
        raise RuntimeError(f"Нет геометрии узлов: {missing}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="scenarios.aurevia.generator.geo_export", description="GeoJSON карты дашборда")
    ap.add_argument("--out", default=os.environ.get("NERAL_GEO_DIR", str(platform.REPO / "web" / "data" / "geo")))
    a = ap.parse_args(argv)
    build(platform.of_file(__file__).config(), Path(a.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
