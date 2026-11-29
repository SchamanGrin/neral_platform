"""Postgres теста: контейнер из локального образа (по умолчанию `postgres:16`, уже скачан), SQL — через `docker exec psql`.

Драйвер Postgres тестам не нужен: данные и схемы создаёт тест, читает — `psql -At`. Каждому тесту — своя база.
"""

import os
import secrets
import subprocess
import time
import uuid

IMAGE = os.environ.get("E2E_PG_IMAGE", "postgres:16")


class PgServer:
    def __init__(self):
        self.name = f"e2e-reports-pg-{uuid.uuid4().hex[:8]}"
        self.password = secrets.token_hex(12)
        self.port: int | None = None

    def start(self) -> "PgServer":
        have = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
        if have.returncode != 0:
            raise RuntimeError(f"нет локального образа {IMAGE}: скачивание — только по команде владельца")
        subprocess.run(["docker", "run", "-d", "--rm", "--name", self.name, "-e", f"POSTGRES_PASSWORD={self.password}",
                        "-p", "127.0.0.1::5432", IMAGE], check=True, capture_output=True)
        out = subprocess.run(["docker", "port", self.name, "5432/tcp"], check=True, capture_output=True, text=True)
        self.port = int(out.stdout.strip().splitlines()[0].rsplit(":", 1)[1])
        for _ in range(120):
            r = subprocess.run(["docker", "exec", self.name, "pg_isready", "-U", "postgres", "-h", "127.0.0.1"],
                               capture_output=True)
            if r.returncode == 0:
                return self
            time.sleep(0.5)
        raise RuntimeError("Postgres теста не поднялся за 60 с")

    def stop(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    def psql(self, db: str, sql: str) -> str:
        r = subprocess.run(["docker", "exec", "-i", self.name, "psql", "-U", "postgres", "-d", db, "-v",
                            "ON_ERROR_STOP=1", "-At", "-q"], input=sql, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"psql: {r.stderr}")
        return r.stdout.strip()

    def create_db(self) -> "Database":
        name = "t_" + uuid.uuid4().hex[:10]
        self.psql("postgres", f"CREATE DATABASE {name}")
        return Database(self, name)


class Database:
    def __init__(self, server: PgServer, name: str):
        self.server = server
        self.name = name

    @property
    def dsn(self) -> str:
        return f"postgresql://postgres:{self.server.password}@127.0.0.1:{self.server.port}/{self.name}"

    def sql(self, sql: str) -> str:
        return self.server.psql(self.name, sql)
