"""Дымовая проверка развёрнутого сценария через работающий web: страница фронтенда, файлы темы, конфиг страницы
и образцы вызовов функций из scenario.yaml → smoke — ответ 200 (проект, разделы 1 и 7).

Лимиты: тайм-аут функции и предохранитель размера держит web (504 и 500 — провал). Время ответа и размер пока
только замеряются и пишутся в отчёт: пороги для пользователя подбираются по замерам (проект, раздел 9, шаг 5).
Ошибки исполнения JavaScript в браузере не ловит — для этого e2e сценария.

Запускается после развёртывания (deploy.sh) или вручную: neral smoke <id>|--all [--base http://web:8080].
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

from . import api
from .checks import CheckResult
from .scenario import Scenario

BASE = os.environ.get("NERAL_WEB_URL", "http://web:8080")
BUDGET_S = float(os.environ.get("NERAL_SCREEN_BUDGET_S", "1.5"))  # ориентир для отчёта, не порог


def _request(url: str, body: dict | None = None) -> tuple[int, float, bytes | str]:
    t0 = time.monotonic()
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, time.monotonic() - t0, r.read()
    except urllib.error.HTTPError as e:
        return e.code, time.monotonic() - t0, e.read().decode("utf-8", "replace")[:200]
    except (urllib.error.URLError, TimeoutError) as e:
        return 0, time.monotonic() - t0, str(e)


def run(s: Scenario, base: str = BASE) -> list[CheckResult]:
    root = f"{base}/api/{s.slug}"
    out = []

    code, dt, html = _request(f"{base}/{s.slug}/")
    ok = code == 200 and b'<div id="root">' in html and b"/assets/" in html
    out.append(CheckResult("SMOKE_page", f"/{s.slug}/: страница фронтенда", "platform", ok, "200, index.html с бандлом",
                           f"{code} за {dt:.2f} с"))
    # кастомизация без пересборки: файлы сценария отдаются, theme.json — валидный JSON
    for name in ("theme.json", "overrides.css"):
        if (s.dir / "web" / name).exists():  # файла нет — web отдаёт пустой, проверять нечего
            code, _, body = _request(f"{root}/web/{name}")
            if code == 200 and name.endswith(".json"):
                try:
                    json.loads(body)
                except ValueError:
                    code = -1
            out.append(CheckResult(f"SMOKE_{name}", f"/{s.slug}/: web/{name} отдаётся", "platform", code == 200, 200, code))
    code, dt, body = _request(f"{root}/config")
    ok = code == 200 and "title" in json.loads(body)
    out.append(CheckResult("SMOKE_config", f"/{s.slug}/: конфиг страницы", "platform", ok, 200, f"{code} за {dt:.2f} с"))

    # образцы вызовов функций — первый вызов холодный (кэш web пуст после сборки)
    for i, sample in enumerate(api.smoke_samples(s.manifest)[0]):
        name = sample.get("name") or f"{sample['fn']} {json.dumps(sample.get('params') or {}, ensure_ascii=False)}"
        code, dt, body = _request(f"{root}/fn/{sample['fn']}", sample.get("params") or {})
        size = len(body) if code == 200 else 0
        slow = dt > BUDGET_S * 2
        out.append(CheckResult(f"SMOKE_fn_{i + 1}", f"/{s.slug}/: {name}", "platform", code == 200,
                               f"200 (ориентир ≤ {BUDGET_S * 2:.1f} с без кэша)",
                               f"{code} за {dt:.2f} с, {size / 1024:.0f} КБ" + (" — дольше ориентира" if slow else ""),
                               None if code == 200 else str(body)))
    return out
