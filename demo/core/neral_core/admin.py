"""Администрирование платформы: роль web только на чтение, удаление сценария, новый сценарий из шаблона."""
from __future__ import annotations

import os
import shutil

from psycopg import sql

from . import db
from .scenario import ID_RE, RESERVED, SCENARIOS, Scenario


PLATFORM_DDL = """
CREATE SCHEMA IF NOT EXISTS platform;
CREATE TABLE IF NOT EXISTS platform.scenario (
    id              text PRIMARY KEY,
    slug            text NOT NULL UNIQUE,
    title           text NOT NULL,
    version         text NOT NULL,
    status          text NOT NULL CHECK (status IN ('building', 'ready', 'failed')),
    built_at        timestamptz,          -- последняя успешная подмена: эту версию видят зрители
    attempt_at      timestamptz NOT NULL, -- последняя попытка сборки
    seed            integer,
    checks_total    integer,
    checks_failed   integer,
    failed          jsonb,
    raw_bytes       bigint,
    mart_bytes      bigint
);

-- Удаление развёрнутого сценария: схемы raw, mart и их staging, запись реестра. Одна точка для neral drop и
-- для ручки API DELETE /api/admin/scenarios/<id>: SECURITY DEFINER — роль web вызывает только её, прав на DROP у неё нет.
CREATE OR REPLACE FUNCTION platform.drop_scenario(p_id text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
    s text;
BEGIN
    IF p_id !~ '^[a-z][a-z0-9_]{1,30}$' THEN
        RAISE EXCEPTION 'drop_scenario: недопустимый id %', p_id USING ERRCODE = 'invalid_parameter_value';
    END IF;
    FOREACH s IN ARRAY ARRAY['_raw', '_raw_staging', '_mart', '_mart_staging'] LOOP
        EXECUTE format('DROP SCHEMA IF EXISTS %I CASCADE', p_id || s);
    END LOOP;
    DELETE FROM platform.scenario WHERE id = p_id;
END
$fn$;
REVOKE ALL ON FUNCTION platform.drop_scenario(text) FROM PUBLIC;
"""


def ensure_platform(conn):
    """Схема platform: реестр сценариев и функция удаления (идемпотентно)."""
    with conn.cursor() as cur:
        cur.execute(PLATFORM_DDL)


def give_to_owner(path):
    """В контейнере gen процесс работает от root: созданное в scenarios/ отдаётся владельцу scenarios/,
    чтобы его правили с хоста."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    st = SCENARIOS.stat()
    for f in [path, *(path.rglob("*") if path.is_dir() else [])]:
        os.chown(f, st.st_uid, st.st_gid)


def web_role() -> tuple[str, str | None]:
    return os.environ.get("WEB_PGUSER", "neral_web"), os.environ.get("WEB_PGPASSWORD")


def grant(conn, s: Scenario, log=print):
    """Роль web: чтение реестра и витрин сценария; raw — только если сценарий объявил web_reads_raw (долг).
    Вызывается после каждой подмены: схемы пересоздаются, права на них — тоже."""
    role, password = web_role()
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
        exists = cur.fetchone() is not None
        if not exists and not password:
            log(f"  роль {role} не создана: нет WEB_PGPASSWORD в окружении")
            return
        if not exists:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
        elif password:
            cur.execute(sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
        cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(os.environ["PGDATABASE"]), sql.Identifier(role)))
        ensure_platform(conn)
        cur.execute(sql.SQL("GRANT EXECUTE ON FUNCTION platform.drop_scenario(text) TO {}").format(sql.Identifier(role)))
        schemas = ["platform", s.schemas["mart_schema"]]
        if s.manifest.get("web_reads_raw"):
            schemas.append(s.schemas["schema"])
        for sch in schemas:
            cur.execute("SELECT to_regnamespace(%s) IS NOT NULL", (sch,))
            if not cur.fetchone()[0]:
                continue
            ident = sql.Identifier(sch)
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(ident, sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(ident, sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA {} TO {}").format(ident, sql.Identifier(role)))
    log(f"  права {role}: {', '.join(schemas)}")


def drop(scenario_id: str, geo_root, log=print) -> int:
    """Снимает сценарий с платформы: схемы raw, mart и их staging, запись реестра (platform.drop_scenario),
    файлы виджетов. Код в scenarios/<id>/ не трогает — сценарий можно собрать снова."""
    conn = db.connect()
    ensure_platform(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT platform.drop_scenario(%s)", (scenario_id,))
    for d in (geo_root / scenario_id, geo_root / f".{scenario_id}.staging", geo_root / f".{scenario_id}.old"):
        shutil.rmtree(d, ignore_errors=True)
    log(f"{scenario_id}: данные, файлы виджетов и запись реестра удалены")
    return 0


def remove(scenario_id: str, geo_root, yes: bool = False, log=print) -> int:
    """Полное удаление сценария: drop + каталог scenarios/<id>/ с кодом. Без --yes только показывает, что удалит."""
    d = SCENARIOS / scenario_id
    if scenario_id.startswith("_") or not ID_RE.match(scenario_id):
        log(f"{scenario_id!r} — не сценарий (шаблон и служебные каталоги не удаляются)")
        return 2
    files = sorted(p.relative_to(SCENARIOS.parent) for p in d.rglob("*") if p.is_file()) if d.exists() else []
    if not yes:
        log(f"Будет удалено: данные сценария {scenario_id} в базе и файлы виджетов; каталог {d} ({len(files)} файлов).")
        log(f"Подтвердите: neral remove {scenario_id} --yes. Только снять с показа, сохранив код: neral drop {scenario_id}")
        return 1
    drop(scenario_id, geo_root, log)
    if d.exists():
        shutil.rmtree(d)
        log(f"{scenario_id}: каталог {d} удалён ({len(files)} файлов). Если он был в git — закоммитьте удаление")
    return 0


def new(scenario_id: str, title: str | None = None, log=print) -> int:
    """scenarios/<id>/ из scenarios/_template: подставляет id, адрес и название."""
    if not ID_RE.match(scenario_id) or scenario_id in RESERVED:
        log(f"Недопустимый id {scenario_id!r}: a-z, 0-9, _, с буквы; не из {sorted(RESERVED)}")
        return 2
    dst, src = SCENARIOS / scenario_id, SCENARIOS / "_template"
    if dst.exists():
        log(f"Уже есть {dst}")
        return 1
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    slug = scenario_id.replace("_", "-")
    for f in dst.rglob("*"):
        if f.is_file() and f.suffix in {".yaml", ".py", ".sql", ".md", ".json", ".css", ".tsx", ".ts"}:
            text = f.read_text()
            text = text.replace("__ID__", scenario_id).replace("__SLUG__", slug)
            text = text.replace("__TITLE__", title or scenario_id)
            f.write_text(text)
    give_to_owner(dst)
    log(f"Создан {dst} (id {scenario_id}, адрес /{slug}/). Дальше: заполнить BRIEF.md, dashboard.yaml, генератор; "
        f"neral build {scenario_id}")
    return 0
