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
