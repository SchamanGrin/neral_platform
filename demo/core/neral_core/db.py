"""PostgreSQL: подключение из окружения, SQL-файлы с подстановкой схем, COPY, атомарная замена схемы."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pandas as pd
import psycopg

from .scenario import REPO


def load_env(path: Path = REPO / ".env"):
    """Подхватывает .env, не перетирая уже заданные переменные окружения."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def connect() -> psycopg.Connection:
    load_env()
    return psycopg.connect(host=os.environ["PGHOST"], port=os.environ.get("PGPORT", "5432"),
                           dbname=os.environ["PGDATABASE"], user=os.environ["PGUSER"],
                           password=os.environ.get("PGPASSWORD"), autocommit=True)


def run_sql(conn, path: Path, **subst: str):
    """Выполняет SQL-файл, подставляя {ключ} → значение (имена схем)."""
    sql = Path(path).read_text()
    for k, v in subst.items():
        sql = sql.replace("{" + k + "}", v)
    with conn.cursor() as cur:
        cur.execute(sql)


def copy_df(conn, schema: str, table: str, df: pd.DataFrame):
    buf = io.StringIO()
    df.to_csv(buf, index=False, header=False, na_rep="")
    cols = ", ".join(df.columns)
    with conn.cursor() as cur:
        with cur.copy(f"COPY {schema}.{table} ({cols}) FROM STDIN (FORMAT csv, NULL '')") as cp:
            cp.write(buf.getvalue())


def write_validation(conn, schema: str, checks: list[dict]):
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {schema}.validation_report")
        for c in checks:
            cur.execute(f"INSERT INTO {schema}.validation_report VALUES (%s,%s,%s,%s,%s,%s)",
                        (c["check_id"], c["check_name"], str(c["expected"]), str(c["actual"]), bool(c["passed"]),
                         c.get("details")))


def write_metadata(conn, schema: str, items: dict):
    with conn.cursor() as cur:
        for k, v in items.items():
            cur.execute(f"INSERT INTO {schema}.metadata VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        (k, json.dumps(v, ensure_ascii=False, default=str)))


def swap(conn, staging: str, target: str):
    """Атомарно: staging становится рабочей схемой, предыдущая версия удаляется."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {target} CASCADE")
            cur.execute(f"ALTER SCHEMA {staging} RENAME TO {target}")
