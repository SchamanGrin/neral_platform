"""Построенные запросы (R43): показатель × разрезы × фильтры × область → детерминированный SQL.

Имена полей и показателей — только из описания данных; значения — только параметрами. Модель SQL не пишет и не
выбирает: запрос строит код из аргументов тула, заданных пакетом.
"""

import hashlib
import json
import re

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class BuildError(Exception):
    pass


def _dataset_for(dataset: dict, metric: str) -> tuple[dict, dict]:
    metrics = {m["name"]: m for m in dataset.get("metrics", [])}
    if metric not in metrics:
        raise BuildError(f"показатель {metric} не описан в dataset.yaml → metrics")
    m = metrics[metric]
    sets = dataset.get("datasets", [])
    if m.get("dataset"):
        sets = [d for d in sets if d.get("name") == m["dataset"]]
    if len(sets) != 1:
        raise BuildError(f"показатель {metric}: укажите набор данных (`dataset`) — наборов {len(sets)}")
    return sets[0], m


def build(dataset: dict, metric: str, by=(), filters=None, period: str | None = None,
          periods: bool = True, scope_params=()) -> dict:
    """→ {name, text, params}; `params` — имена серверных параметров в порядке появления."""
    ds, m = _dataset_for(dataset, metric)
    fields = {f["name"]: f for f in ds.get("fields", [])}
    by = [by] if isinstance(by, str) else list(by or [])
    filters = dict(filters or {})
    period = period or dataset.get("period")
    for f in by + list(filters) + ([period] if period else []):
        if f not in fields:
            raise BuildError(f"поле {f} не описано в dataset.yaml (набор {ds.get('name')})")
        if not _IDENT.match(f):
            raise BuildError(f"имя поля {f} — только латиница, цифры и _")
    scope_map = dataset.get("scope", {})
    missing = [s for s in scope_params if s not in scope_map]
    if missing:
        raise BuildError(f"область {', '.join(missing)} не сопоставлена полю в dataset.yaml → scope")
    cols = ([period] if period else []) + [f for f in by if f != period]
    select = [f'{fields[c].get("expression", c)} AS "{c}"' for c in cols]
    select.append(f'{m["expression"]} AS "{metric}"')
    where, params = [], []
    for s in scope_params:
        target = scope_map[s]
        expr = fields[target].get("expression", target) if target in fields else target
        if not _IDENT.match(str(target)):
            raise BuildError(f"поле области {target} — только латиница, цифры и _")
        where.append(f"{expr} = :{s}")
        params.append(s)
    for f in filters:
        where.append(f'{fields[f].get("expression", f)} = :f_{f}')
        params.append(f"f_{f}")
    if period and periods:
        where.append(f'{fields[period].get("expression", period)} IN (:p_current, :p_previous)')
        params += ["p_current", "p_previous"]
    text = f"SELECT {', '.join(select)}\nFROM {ds['source']}"
    if where:
        text += "\nWHERE " + "\n  AND ".join(where)
    if cols:
        text += "\nGROUP BY " + ", ".join(fields[c].get("expression", c) for c in cols)
        text += "\nORDER BY " + ", ".join(fields[c].get("expression", c) for c in cols)
    key = json.dumps({"metric": metric, "by": by, "filters": sorted(filters), "period": period, "periods": periods,
                      "scope": list(scope_params)}, sort_keys=True)
    return {"name": "auto:" + hashlib.sha256(key.encode()).hexdigest()[:12], "text": text, "params": params}
