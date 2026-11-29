"""Источники данных инсталляции (R4): выбор источника пакета и проверка роли источника.

Роль проверяется при `sync` и в начале каждого прогона: не суперпользователь, без `BYPASSRLS`, не владелец объектов
схем источника, без прав записи на них. При `row_security: required` (по умолчанию) каждая таблица схем — под RLS,
представления — `security_invoker`, материализованные представления и функции `SECURITY DEFINER` роли недоступны.
"""

import os

import psycopg

CHECK_SQL = """
WITH ns AS (SELECT oid, nspname FROM pg_namespace WHERE nspname = ANY(%(schemas)s)),
rel AS (SELECT c.oid, c.relkind, c.relrowsecurity, c.relowner, c.reloptions,
               format('%%I.%%I', ns.nspname, c.relname) AS name
        FROM pg_class c JOIN ns ON ns.oid = c.relnamespace WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f'))
SELECT 'role' AS what, r.rolname AS name,
       (r.rolsuper OR r.rolbypassrls) AS bad, NULL::text AS detail
  FROM pg_roles r WHERE r.rolname = current_user
UNION ALL
SELECT 'owner', name, true, NULL FROM rel WHERE pg_has_role(current_user, relowner, 'USAGE')
UNION ALL
SELECT 'owner', nspname, true, NULL FROM ns
  WHERE pg_has_role(current_user, (SELECT nspowner FROM pg_namespace WHERE oid = ns.oid), 'USAGE')
UNION ALL
SELECT 'write', name, true, NULL FROM rel WHERE relkind IN ('r', 'p', 'f', 'v')
  AND (has_table_privilege(oid, 'INSERT') OR has_table_privilege(oid, 'UPDATE')
       OR has_table_privilege(oid, 'DELETE') OR has_table_privilege(oid, 'TRUNCATE'))
UNION ALL
SELECT 'no_rls', name, true, NULL FROM rel WHERE relkind IN ('r', 'p') AND NOT relrowsecurity
UNION ALL
SELECT 'view_definer', name, true, NULL FROM rel WHERE relkind = 'v' AND has_table_privilege(oid, 'SELECT')
  AND NOT coalesce('security_invoker=true' = ANY(reloptions) OR 'security_invoker=on' = ANY(reloptions), false)
UNION ALL
SELECT 'matview', name, true, NULL FROM rel WHERE relkind = 'm' AND has_table_privilege(oid, 'SELECT')
UNION ALL
SELECT 'definer_function', format('%%I.%%I', ns.nspname, p.proname), true, NULL
  FROM pg_proc p JOIN ns ON ns.oid = p.pronamespace
  WHERE p.prosecdef AND has_function_privilege(p.oid, 'EXECUTE')
"""

REASONS = {
    "role": "роль источника — суперпользователь или с BYPASSRLS",
    "owner": "роль источника владеет объектом схемы источника",
    "write": "у роли источника есть права записи",
    "no_rls": "таблица источника без RLS (row_security: required)",
    "view_definer": "представление без security_invoker обходит RLS",
    "matview": "материализованное представление доступно роли и обходит RLS",
    "definer_function": "функция SECURITY DEFINER доступна роли и обходит RLS",
}
RLS_ONLY = {"no_rls", "view_definer", "matview", "definer_function"}


class SourceUnsafe(Exception):
    code = "source_unsafe"


class SourceConfigError(Exception):
    code = "source_config"


def pick(inst, report: dict) -> tuple[str, dict]:
    """Источник пакета: `source.name` (1.1) или единственный источник инсталляции."""
    sources = inst.sources or {}
    name = (report.get("source") or {}).get("name")
    if name:
        if name not in sources:
            raise SourceConfigError(f"источника {name} нет в инсталляции {inst.id}")
        return name, sources[name]
    if len(sources) == 1:
        return next(iter(sources.items()))
    if not sources:
        raise SourceConfigError(f"у инсталляции {inst.id} нет источников данных")
    raise SourceConfigError(f"у инсталляции {inst.id} несколько источников ({', '.join(sorted(sources))}) — "
                            "пакет должен назвать свой в report.yaml → source.name (формат 1.1)")


def dsn_of(name: str, conf: dict) -> str:
    if conf.get("kind", "postgres") != "postgres":
        raise SourceConfigError(f"источник {name}: вид {conf.get('kind')} не поддерживается")
    dsn = os.environ.get(conf.get("dsn_env") or "")
    if not dsn:
        raise SourceConfigError(f"источник {name}: переменная {conf.get('dsn_env')} с DSN не задана")
    return dsn


def check_role(name: str, conf: dict) -> list[str]:
    """→ предупреждения; нарушение — `SourceUnsafe`; недоступный источник — `psycopg.Error`."""
    dsn = dsn_of(name, conf)
    rls = conf.get("row_security", "required")
    if rls not in ("required", "off"):
        raise SourceConfigError(f"источник {name}: row_security — required или off")
    with psycopg.connect(dsn, connect_timeout=10, autocommit=True) as c:
        rows = c.execute(CHECK_SQL, {"schemas": list(conf.get("schemas") or [])}).fetchall()
    bad = [(what, obj) for what, obj, flag, _ in rows if flag and (rls == "required" or what not in RLS_ONLY)]
    if bad:
        detail = "; ".join(f"{REASONS[w]}: {o}" for w, o in bad[:10])
        raise SourceUnsafe(f"источник {name} небезопасен: {detail}")
    if rls == "off":
        return [f"источник {name}: row_security: off — защита области только фильтрами запросов пакета"]
    return []


# --- описание источника для автора (author-workspace R3, R29) ---------------------------------------------------
#
# Строк данных автор не получает: таблицы и столбцы — из каталога Postgres; сводка — агрегаты под ролью источника и
# областью ключа автора (`reports.scope` в политике RLS, как у переходника механизма), с `statement_timeout`.

TABLES_SQL = """
SELECT n.nspname AS schema, c.relname AS name,
       CASE WHEN c.relkind IN ('v', 'm') THEN 'view' ELSE 'table' END AS kind
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%(schemas)s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND has_table_privilege(c.oid, 'SELECT')
ORDER BY 1, 2
"""

COLUMNS_SQL = """
SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type, NOT a.attnotnull AS nullable,
       t.typcategory AS cat
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
JOIN pg_type t ON t.oid = a.atttypid
WHERE n.nspname = %(schema)s AND c.relname = %(table)s AND n.nspname = ANY(%(schemas)s)
  AND has_table_privilege(c.oid, 'SELECT')
ORDER BY a.attnum
"""


class NotFound(Exception):
    code = "not_found"


def _kind(cat: str) -> str:
    return {"N": "number", "D": "date"}.get(cat, "text")


def _num(v):
    import datetime as dt
    from decimal import Decimal
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    return v


def describe(name: str, conf: dict, kind: str, args: dict, scope: dict) -> dict:
    """Задача `source_query`: `tables` | `columns` | `profile` → результат для автора (без значений строк)."""
    import json

    from psycopg import sql
    dsn = dsn_of(name, conf)
    schemas = list(conf.get("schemas") or [])
    timeout = int(conf.get("statement_timeout_ms") or 60000)
    with psycopg.connect(dsn, connect_timeout=10) as c:
        c.read_only = True
        with c.cursor() as cur:
            cur.execute(f"SET LOCAL statement_timeout = {timeout}")
            cur.execute("SET LOCAL lock_timeout = '2s'")
            if kind == "tables":
                cur.execute(TABLES_SQL, {"schemas": schemas})
                return {"source": name, "tables": [{"schema": s, "name": t, "kind": k} for s, t, k in cur.fetchall()]}
            cur.execute(COLUMNS_SQL, {"schema": args["schema"], "table": args["table"], "schemas": schemas})
            cols = [{"name": n, "type": t, "nullable": nl, "kind": _kind(cat)} for n, t, nl, cat in cur.fetchall()]
            if not cols:
                raise NotFound(f"таблицы {args['schema']}.{args['table']} нет в схемах источника {name}")
            if kind == "columns":
                return {"source": name, "schema": args["schema"], "name": args["table"],
                        "columns": [{k: c_[k] for k in ("name", "type", "nullable")} for c_ in cols]}
            if args.get("column") is not None:
                cols = [c_ for c_ in cols if c_["name"] == args["column"]]
                if not cols:
                    raise NotFound(f"столбца {args['column']} нет в {args['schema']}.{args['table']}")
            cur.execute("SELECT set_config('reports.scope', %s, true)", (json.dumps(scope or {}, sort_keys=True,
                                                                                      separators=(",", ":")),))
            parts = [sql.SQL("count(*)")]
            for c_ in cols:
                col = sql.Identifier(c_["name"])
                parts += [sql.SQL("count({})").format(col), sql.SQL("count(DISTINCT {})").format(col)]
                if c_["kind"] in ("number", "date"):
                    parts += [sql.SQL("min({})").format(col), sql.SQL("max({})").format(col)]
            q = sql.SQL("SELECT {} FROM {}.{}").format(sql.SQL(", ").join(parts), sql.Identifier(args["schema"]),
                                                       sql.Identifier(args["table"]))
            cur.execute(q)
            row = list(cur.fetchone())
    rows = row.pop(0)
    small = rows < int(args.get("min_rows") or 5)
    out_cols = []
    for c_ in cols:
        nn, distinct = row.pop(0), row.pop(0)
        mn = mx = None
        if c_["kind"] in ("number", "date"):
            mn, mx = row.pop(0), row.pop(0)
        item = {"name": c_["name"], "type": c_["type"], "kind": c_["kind"],
                "null_share": round(1 - nn / rows, 4) if rows else None}
        if not small:
            item["distinct"] = distinct
            if c_["kind"] == "number":
                item.update(min=_num(mn), max=_num(mx))
            elif c_["kind"] == "date":
                item.update(first=_num(mn), last=_num(mx))
                if mn is not None and mx is not None and not hasattr(mn, "hour") and c_["type"] == "date":
                    item["gaps_days"] = (mx - mn).days + 1 - distinct
        out_cols.append(item)
    return {"source": name, "table": f"{args['schema']}.{args['table']}", "rows": rows,
            "suppressed": "too_few_rows" if small else None, "min_rows": int(args.get("min_rows") or 5),
            "columns": out_cols}
