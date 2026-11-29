"""Геометрия: полигоны городов, попадание точек, проекция, проверка непрерывности иерархии."""
from __future__ import annotations

import math

import numpy as np
from scipy.spatial import Delaunay

try:
    import shapely
    from shapely.geometry import shape
except ImportError:  # shapely недоступен — проверяем через matplotlib.path
    shapely = None
    from matplotlib.path import Path

LAT0 = 55.0


def project(lon, lat):
    """Равнопромежуточная проекция в км (достаточно для k-means и Делоне по городам)."""
    lon, lat = np.asarray(lon, float), np.asarray(lat, float)
    return lon * 111.32 * math.cos(math.radians(LAT0)), lat * 110.57


def geojson_rings(gj: dict):
    """Сохраняем GeoJSON как есть: список полигонов [outer, *holes]."""
    return gj


def _polygons(gj):
    return [gj["coordinates"]] if gj["type"] == "Polygon" else gj["coordinates"]


def points_in_rings(lon, lat, gj) -> np.ndarray:
    lon, lat = np.asarray(lon, float), np.asarray(lat, float)
    if shapely is not None:
        return shapely.contains_xy(shape(gj), lon, lat)
    pts = np.c_[lon, lat]
    inside = np.zeros(len(pts), bool)
    for poly in _polygons(gj):
        m = Path(np.asarray(poly[0])).contains_points(pts)
        for hole in poly[1:]:
            m &= ~Path(np.asarray(hole)).contains_points(pts)
        inside |= m
    return inside


def rings_centroid(gj):
    """Центроид внешних колец (взвешенный по площади), lon/lat."""
    sx = sy = sa = 0.0
    for poly in _polygons(gj):
        r = np.asarray(poly[0])
        x, y = r[:, 0], r[:, 1]
        cross = x[:-1] * y[1:] - x[1:] * y[:-1]
        a = cross.sum() / 2
        if a == 0:
            continue
        sx += ((x[:-1] + x[1:]) * cross).sum() / 6
        sy += ((y[:-1] + y[1:]) * cross).sum() / 6
        sa += a
    return sx / sa, sy / sa


# ---------------------------------------------------------------- непрерывность (раздел 8)

def delaunay_edges(xy: np.ndarray) -> set[tuple[int, int]]:
    tri = Delaunay(xy)
    e = set()
    for s in tri.simplices:
        for i in range(3):
            a, b = sorted((int(s[i]), int(s[(i + 1) % 3])))
            e.add((a, b))
    return e


def connected(nodes: list[int], edges: set) -> bool:
    nodes = set(nodes)
    if len(nodes) <= 1:
        return True
    start = next(iter(nodes))
    seen, stack = {start}, [start]
    while stack:
        v = stack.pop()
        for a, b in edges:
            for u, w in ((a, b), (b, a)):
                if u == v and w in nodes and w not in seen:
                    seen.add(w)
                    stack.append(w)
    return seen == nodes


def hull_contains(hull_pts: np.ndarray, p: np.ndarray, tol_km: float = 1.0) -> bool:
    """Лежит ли точка p в выпуклой оболочке набора точек (1, 2 или ≥3 точки)."""
    n = len(hull_pts)
    if n == 1:
        return bool(np.hypot(*(hull_pts[0] - p)) < tol_km)
    if n == 2:
        a, b = hull_pts
        ab = b - a
        t = np.clip(np.dot(p - a, ab) / np.dot(ab, ab), 0, 1)
        return bool(np.hypot(*(a + t * ab - p)) < tol_km)
    try:
        return bool(Delaunay(hull_pts).find_simplex(p) >= 0)
    except Exception:  # вырожденная (коллинеарная) оболочка
        return any(hull_contains(hull_pts[[i, j]], p, tol_km) for i in range(n) for j in range(i + 1, n))


def continuity_report(xy: np.ndarray, groups: dict[str, list[int]]) -> list[dict]:
    """Для каждой единицы: связность на графе Делоне и отсутствие чужих городов в выпуклой оболочке."""
    edges = delaunay_edges(xy)
    owner = {i: g for g, idx in groups.items() for i in idx}
    res = []
    for g, idx in groups.items():
        conn = connected(idx, edges)
        intruders = [i for i in range(len(xy)) if owner.get(i) != g and hull_contains(xy[idx], xy[i])]
        res.append({"unit": g, "cities": idx, "connected": conn, "intruders": intruders})
    return res
