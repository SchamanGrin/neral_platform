#!/usr/bin/env bash
# Развёртывание Neral demo с нуля: .env (пароль генерируется) → сборка образов → Postgres и web →
# данные, витрины, сверка и геометрия карты (если их ещё нет). Повторный запуск безопасен: .env и готовые
# данные не трогаются. ./deploy.sh --regen — принудительная перегенерация датасета (~8 мин).
# До шага 3 миграции платформы разворачивается один сценарий — aurevia.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  pw=$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true)
  sed "s/^PGPASSWORD=.*/PGPASSWORD=$pw/" .env.example > .env
  chmod 600 .env
  echo "Создан .env, пароль базы сгенерирован"
fi

dc() { docker compose --profile tools "$@"; }

dc build
dc up -d --wait postgres web

has_data() {
  dc exec -T postgres sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT to_regclass('"'"'aurevia_mart.geo_node'"'"') IS NOT NULL"' | grep -q t &&
  dc run --rm --no-deps gen test -s web/data/geo/aurevia/nodes.geojson
}

if [ "${1:-}" = "--regen" ] || ! has_data; then
  echo "Генерация данных, витрин и карты (~8 мин)"
  dc run --rm gen neral build aurevia
  dc restart web
fi
echo "Готово: http://localhost:${WEB_PORT:-$(grep -oP '^WEB_PORT=\K.*' .env || echo 8080)}"
