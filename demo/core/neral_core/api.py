"""API сценария: функции витрины, открытые фронтенду (scenario.yaml → api).

Объявление — имя функции, её параметры и кэш:
    api:
      screen:
        params: {view: {type: string, required: true}, filters: {type: object}}
        cache: true                       # по умолчанию true: ответ кэшируется до пересборки сценария
Функция в витрине — ровно одна <mart>.<имя>(p jsonb) RETURNS jsonb или json (json быстрее собирается для
больших ответов). Ядро проверяет объявление до генерации,
сигнатуры функций — на staging, и кладёт объявление в cfg_dashboard (ключ api) той же подменой, что и данные;
web вызывает функцию ручкой /api/<slug>/fn/<имя>, проверив параметры по объявлению. Вложенные object/array
проверяет сама функция (неверный параметр — RAISE ... USING ERRCODE = 'invalid_parameter_value' → 422).
"""
from __future__ import annotations

import json
import re

from .checks import CheckResult

NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
TYPES = {"string", "integer", "number", "boolean", "object", "array"}
PARAM_KEYS = {"type", "required", "enum"}


def spec(manifest: dict) -> tuple[dict, list[str]]:
    """Объявление api из манифеста, приведённое к полному виду, и ошибки в нём."""
    raw = manifest.get("api") or {}
    if not isinstance(raw, dict):
        return {}, ["api — словарь «имя функции → объявление»"]
    out, errs = {}, []
    for name, d in raw.items():
        d = d or {}
        where = f"api.{name}"
        if not NAME_RE.match(str(name)):
            errs.append(f"{where}: имя функции — a-z, 0-9, _")
            continue
        if not isinstance(d, dict) or set(d) - {"params", "cache"}:
            errs.append(f"{where}: допустимы только params и cache")
            continue
        params = d.get("params") or {}
        if not isinstance(params, dict):
            errs.append(f"{where}.params — словарь «параметр → {{type, required, enum}}»")
            continue
        for p, pd in params.items():
            if not NAME_RE.match(str(p)) or not isinstance(pd, dict):
                errs.append(f"{where}.params.{p}: имя — a-z, 0-9, _; значение — {{type, required, enum}}")
            elif set(pd) - PARAM_KEYS or pd.get("type") not in TYPES:
                errs.append(f"{where}.params.{p}: type — одно из {sorted(TYPES)}; допустимы {sorted(PARAM_KEYS)}")
            elif "enum" in pd and not isinstance(pd["enum"], list):
                errs.append(f"{where}.params.{p}.enum — список значений")
        out[name] = {"params": params, "cache": bool(d.get("cache", True))}
    return out, errs


def check_functions(conn, mart: str, api: dict) -> list[CheckResult]:
    """Каждая объявленная функция есть в витрине, одна и с сигнатурой (jsonb) → jsonb | json."""
    out = []
    for name in api:
        with conn.cursor() as cur:
            cur.execute("SELECT p.proargtypes::regtype[]::text[], p.prorettype::regtype::text, p.proretset "
                        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                        "WHERE n.nspname = %s AND p.proname = %s", (mart, name))
            rows = cur.fetchall()
        got = [{"args": a, "returns": ("setof " if s else "") + r} for a, r, s in rows]
        ok = len(got) == 1 and got[0]["args"] == ["jsonb"] and got[0]["returns"] in ("jsonb", "json")
        out.append(CheckResult(f"API_{name}", f"API: функция {name}(p jsonb) RETURNS jsonb | json", "platform", ok,
                               {"args": ["jsonb"], "returns": "jsonb | json"}, got or "нет функции"))
    return out


def write(conn, mart: str, api: dict):
    """Объявление — в cfg_dashboard рядом с конфигом дашборда (таблицу создаёт dashboard.write)."""
    with conn.cursor() as cur:
        cur.execute(f"INSERT INTO {mart}.cfg_dashboard VALUES ('api', %s::json)", (json.dumps(api, ensure_ascii=False),))


def smoke_samples(manifest: dict) -> tuple[list[dict], list[str]]:
    """Образцы вызовов для neral smoke (scenario.yaml → smoke): [{fn, params, name?}] по объявленным функциям."""
    raw, declared = manifest.get("smoke") or [], spec(manifest)[0]
    if not isinstance(raw, list):
        return [], ["smoke — список образцов {fn, params, name}"]
    errs = []
    for i, x in enumerate(raw):
        if not isinstance(x, dict) or set(x) - {"fn", "params", "name"} or x.get("fn") not in declared:
            errs.append(f"smoke[{i}]: {{fn — функция из api, params, name}}")
        elif not isinstance(x.get("params") or {}, dict):
            errs.append(f"smoke[{i}].params — объект параметров")
    return (raw if not errs else []), errs

