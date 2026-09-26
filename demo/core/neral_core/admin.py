"""Администрирование платформы: роль web только на чтение, удаление сценария, новый сценарий из шаблона."""
from __future__ import annotations

import os
import shutil

from psycopg import sql

from . import db
from .scenario import ID_RE, RESERVED, SCENARIOS, Scenario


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


def drop(s: Scenario, geo_root, log=print) -> int:
    """Удаляет данные сценария: схемы raw, mart и их staging, файлы виджетов, запись реестра. Код не трогает."""
    conn = db.connect()
    with conn.transaction(), conn.cursor() as cur:
        for sch in s.schemas.values():
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(sch)))
        cur.execute("SELECT to_regclass('platform.scenario') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("DELETE FROM platform.scenario WHERE id = %s", (s.id,))
    for d in (geo_root / s.id, geo_root / f".{s.id}.staging", geo_root / f".{s.id}.old"):
        shutil.rmtree(d, ignore_errors=True)
    log(f"{s.id}: схемы {', '.join(s.schemas.values())}, файлы виджетов и запись реестра удалены; "
        f"каталог {s.dir} оставлен")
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
