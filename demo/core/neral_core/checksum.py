"""Контрольные суммы данных сценария: число строк и сумма хэшей строк по каждой таблице слоёв raw и mart.

Сумма хэшей не зависит от порядка строк и имени схемы, поэтому сравнима между сборками и после переименования.
Таблицы с временем прогона (metadata) исключены: они различаются при любом запуске.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import db
from .scenario import Scenario

SKIP = {"raw.metadata"}


def compute(s: Scenario) -> dict[str, str]:
    layers = {s.schemas["schema"]: "raw", s.schemas["mart_schema"]: "mart"}
    out = {}
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relkind = 'r' AND n.nspname = ANY(%s) ORDER BY 1, 2", (list(layers),))
        for schema, table in cur.fetchall():
            key = f"{layers[schema]}.{table}"
            if key in SKIP:
                continue
            cur.execute(f'SELECT count(*), coalesce(sum(hashtextextended(t::text, 0)), 0) FROM "{schema}"."{table}" t')
            n, h = cur.fetchone()
            out[key] = f"{n}:{h}"
    return out


def compare(actual: dict[str, str], baseline_path: Path) -> list[str]:
    """Расхождения с эталоном; пустой список — данные совпадают."""
    base = json.loads(Path(baseline_path).read_text())
    diffs = [f"{k}: эталон {base.get(k)}, сейчас {actual.get(k)}"
             for k in sorted(set(base) | set(actual)) if base.get(k) != actual.get(k)]
    return diffs
