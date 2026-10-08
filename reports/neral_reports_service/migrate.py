"""Мигратор схемы `reports` (R14, по правилам шлюза `infra-deploy` R20–R25).

Только вперёд; одна миграция — одна транзакция вместе с записью версии в `schema_migrations`; advisory lock от
параллельного запуска; `lock_timeout` с повторами; изменённый файл уже применённой миграции — ошибка;
нетранзакционные операции не поддерживаются. Эталон итоговой схемы — `migrations/schema.sql`.
"""

import hashlib
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg

LOCK_KEY = 7402514
LOCK_TIMEOUT = "3s"
STATEMENT_TIMEOUT = "5min"
LOCK_RETRIES = 5
RETRY_PAUSE = 2.0

FILE_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
NON_TX_RE = re.compile(r"\b(CONCURRENTLY|VACUUM|ALTER\s+SYSTEM|CREATE\s+DATABASE|DROP\s+DATABASE|REINDEX\s+DATABASE|"
                       r"REINDEX\s+SYSTEM)\b", re.I)
COMMENT_RE = re.compile(r"--.*$", re.M)


class MigrateError(Exception):
    pass


@dataclass
class Migration:
    version: str
    name: str
    file: str
    sql: str
    sha256: str


def migrations_dir() -> Path:
    """Каталог миграций: рядом с пакетом в рабочем дереве (`migrations/`) или установленный в образ."""
    here = Path(__file__).resolve().parent
    for d in (here.parent / "migrations", here / "migrations"):
        if d.is_dir():
            return d
    raise MigrateError("каталог migrations не найден")


def load(d: Path | None = None) -> list[Migration]:
    d = d or migrations_dir()
    out, seen = [], {}
    for p in sorted(d.iterdir()):
        m = FILE_RE.match(p.name)
        if not m or not p.is_file():
            continue
        if m.group(1) in seen:
            raise MigrateError(f"два файла миграции с номером {m.group(1)}: {seen[m.group(1)]} и {p.name}")
        seen[m.group(1)] = p.name
        body = p.read_bytes()
        sql = body.decode("utf-8")
        w = NON_TX_RE.search(COMMENT_RE.sub("", sql))
        if w:
            raise MigrateError(f"нетранзакционная миграция: {p.name} ({w.group(0).upper()}) — не поддерживается")
        out.append(Migration(m.group(1), m.group(2), p.name, sql, hashlib.sha256(body).hexdigest()))
    return out


def _applied(cur) -> dict:
    cur.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL")
    if not cur.fetchone()[0]:
        return {}
    cur.execute("SELECT version, sha256 FROM public.schema_migrations")
    return dict(cur.fetchall())


def apply(log=print) -> int:
    """Применить недостающие миграции; → число применённых."""
    ms = load()
    try:
        conn = psycopg.connect("", connect_timeout=10, autocommit=True)
    except psycopg.Error as e:
        raise MigrateError(f"база сервиса недоступна: {type(e).__name__}") from None
    with conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
        try:
            cur.execute("CREATE TABLE IF NOT EXISTS public.schema_migrations (version text PRIMARY KEY, "
                        "name text NOT NULL, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
            done = _applied(cur)
            known = {m.version for m in ms}
            for v in done:
                if v not in known:
                    log(f"предупреждение: в базе миграция {v}, которой нет в этой версии (схема новее образа)")
            n = 0
            for m in ms:
                if m.version in done:
                    if done[m.version] != m.sha256:
                        raise MigrateError(f"файл применённой миграции {m.file} изменён (sha256 расходится)")
                    continue
                _apply_one(conn, m)
                log(f"применена миграция {m.file}")
                n += 1
            if n == 0:
                log("схема актуальна, миграций нет")
            return n
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))


def _apply_one(conn, m: Migration) -> None:
    for attempt in range(1, LOCK_RETRIES + 1):
        try:
            with conn.transaction():
                cur = conn.cursor()
                cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                cur.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
                cur.execute(m.sql)
                cur.execute("INSERT INTO public.schema_migrations (version, name, sha256) VALUES (%s, %s, %s)",
                            (m.version, m.name, m.sha256))
            return
        except psycopg.errors.LockNotAvailable:
            if attempt == LOCK_RETRIES:
                raise MigrateError(f"{m.file}: lock_timeout {LOCK_RETRIES} раз подряд") from None
            time.sleep(RETRY_PAUSE)
        except psycopg.Error as e:
            raise MigrateError(f"{m.file}: {type(e).__name__}: {str(e).strip().splitlines()[0]}") from None


def pending() -> int:
    """Число неприменённых миграций (без изменений в базе) — для снимка перед выкаткой (`scripts/migrate.sh`)."""
    ms = load()
    try:
        conn = psycopg.connect("", connect_timeout=10, autocommit=True)
    except psycopg.Error as e:
        raise MigrateError(f"база сервиса недоступна: {type(e).__name__}") from None
    with conn:
        done = _applied(conn.cursor())
    return sum(1 for m in ms if m.version not in done)


def main(only_pending: bool = False) -> int:
    try:
        if only_pending:
            print(pending())
            return 0
        apply()
    except MigrateError as e:
        print(f"migrate: {e}", file=sys.stderr)
        return 1
    return 0
