"""Дымовая проверка развёрнутого сценария через работающий web: мета, фильтры, экран корня каждого view и
одного уровня ниже — ответ 200 в бюджет времени (проект, раздел 7: «страница дашборда отвечает без ошибок»).

Запускается после развёртывания (deploy.sh) или вручную: neral smoke <id>|--all [--base http://web:8080].
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from .checks import CheckResult
from .scenario import Scenario

BASE = os.environ.get("NERAL_WEB_URL", "http://web:8080")
BUDGET_S = float(os.environ.get("NERAL_SCREEN_BUDGET_S", "1.5"))


def _get(url: str) -> tuple[int, float, object]:
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            body = json.loads(r.read())
            return r.status, time.monotonic() - t0, body
    except urllib.error.HTTPError as e:
        return e.code, time.monotonic() - t0, None
    except (urllib.error.URLError, TimeoutError) as e:
        return 0, time.monotonic() - t0, str(e)


def run(s: Scenario, base: str = BASE) -> list[CheckResult]:
    api = f"{base}/api/{s.slug}"
    out = []

    def check(cid, name, url, budget=BUDGET_S):
        code, dt, body = _get(url)
        ok = code == 200 and dt <= budget
        out.append(CheckResult(cid, name, "platform", ok, f"200 за ≤ {budget} с", f"{code} за {dt:.2f} с"))
        return body if code == 200 else None

    meta = check("SMOKE_meta", f"/{s.slug}/: мета сценария", f"{api}/meta")
    check("SMOKE_filters", f"/{s.slug}/: варианты фильтров", f"{api}/filters")
    if not meta:
        return out
    month = meta["period"]["max_month"]
    for v, view in meta["views"].items():
        q = urllib.parse.urlencode({"view": v, "node": view["root"], "period": meta["periods"][0], "month": month})
        # первый запрос экрана холодный (кэш web пуст) — бюджет на него вдвое больше
        screen = check(f"SMOKE_{v}_root", f"/{s.slug}/ {view['label']}: экран корня", f"{api}/screen?{q}", BUDGET_S * 2)
        kid = next((c for c in (screen or {}).get("children", []) if c.get("has_children")), None)
        if kid:
            q = urllib.parse.urlencode({"view": v, "node": kid["id"], "period": meta["periods"][0], "month": month})
            check(f"SMOKE_{v}_drill", f"/{s.slug}/ {view['label']}: экран «{kid['name']}»", f"{api}/screen?{q}")
    return out
