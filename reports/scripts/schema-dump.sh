#!/usr/bin/env bash
# Эталон схемы migrations/schema.sql (R14): миграции на чистой базе во временном Postgres → pg_dump схемы reports.
# Нужен локальный образ postgres (по умолчанию postgres:16, скачивание — только по команде владельца).
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE="${PG_IMAGE:-postgres:16}"
NAME="reports-schema-$$"
PW="$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
docker image inspect "$IMAGE" >/dev/null
docker run -d --rm --name "$NAME" -e POSTGRES_PASSWORD="$PW" -p 127.0.0.1::5432 "$IMAGE" >/dev/null
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
for _ in $(seq 120); do docker exec "$NAME" pg_isready -U postgres -h 127.0.0.1 >/dev/null 2>&1 && break; sleep 0.5; done
PORT="$(docker port "$NAME" 5432/tcp | head -1 | sed 's/.*://')"
PGHOST=127.0.0.1 PGPORT="$PORT" PGUSER=postgres PGPASSWORD="$PW" PGDATABASE=postgres .venv/bin/reports-service migrate
{
  echo "-- Эталон схемы reports после всех миграций (scripts/schema-dump.sh). Не править руками."
  docker exec "$NAME" pg_dump -U postgres -d postgres --schema-only --no-owner --no-privileges -n reports \
    | grep -v '^-- Dumped \|^SET \|^SELECT pg_catalog.set_config\|^\\restrict\|^\\unrestrict' | cat -s
} > migrations/schema.sql
echo "готово: migrations/schema.sql"
