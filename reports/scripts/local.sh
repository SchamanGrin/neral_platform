#!/usr/bin/env bash
# Локальный стенд сервиса: up | down | clean | logs | test | migrate | restore <ключ>.
# Переменные окружения перекрывают .env.stand; .env.stand создаётся при первом запуске (пароль базы и серверный
# ключ стенда «ci» — случайные). .env репозитория — окружение CLI механизма, стенд его не пишет.
# Образ собирает make build — по команде владельца; здесь сборки и скачивания образов нет.
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

dc() { docker compose -f "$ROOT/compose.yaml" -f "$ROOT/compose.local.yaml" "$@"; }

rand() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1" || true; }

ensure_env() {
  local f=$ROOT/.env.stand
  if [[ ! -f $f ]]; then
    (
      umask 077
      printf '# Локальный стенд (scripts/local.sh): не коммитится\nPGPASSWORD=%s\nS3_BUCKET_SNAPSHOT=reports-snapshots\n' \
        "$(rand 24)" >"$f"
      printf '# Серверный ключ стенда «ci» (на сервисе — только его SHA-256)\nREPORTS_KEY_CI=%s\n' "rk-$(rand 32)" >>"$f"
    )
    info "создан .env.stand (пароль базы и ключ стенда сгенерированы)"
  fi
  # .env.stand — только для незаданных переменных: окружение важнее
  local k v
  while IFS='=' read -r k v; do
    [[ $k =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
    [[ -n ${!k+x} ]] || export "$k=$v"
  done <"$f"
  if [[ -z ${REPORTS_KEY_CI_SHA256:-} && -n ${REPORTS_KEY_CI:-} ]]; then
    REPORTS_KEY_CI_SHA256=$(printf '%s' "$REPORTS_KEY_CI" | sha256sum | cut -d' ' -f1)
    export REPORTS_KEY_CI_SHA256
  fi
  export REPORTS_TAG=${REPORTS_TAG:-$("$ROOT/scripts/tag.sh")}
}

require_image() {
  docker image inspect "neral-reports/service:$REPORTS_TAG" >/dev/null 2>&1 ||
    die "нет образа neral-reports/service:$REPORTS_TAG — соберите: make build (сборка — по команде владельца)"
}

up() {
  require_image
  dc up -d --no-recreate --wait postgres versity
  dc run --rm --no-deps -T rclone mkdir "s3:$S3_BUCKET_SNAPSHOT" >/dev/null
  "$ROOT/scripts/migrate.sh" local
  dc up -d
  compose_wait dc
  info "стенд: https://localhost:${REPORTS_HTTPS_PORT:-8444}/health (проект ${COMPOSE_PROJECT_NAME:-neral-reports})"
}

smoke() {
  local ca url=https://localhost:${REPORTS_HTTPS_PORT:-8444} code
  ca=$(mktemp)
  trap 'rm -f "$ca"' RETURN
  dc exec -T caddy cat /data/caddy/pki/authorities/local/root.crt >"$ca"
  curl -fsS --cacert "$ca" "$url/health" | grep -q "\"version\": *\"$REPORTS_TAG\"" || die "/health: не та версия"
  code=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$ca" -X POST "$url/v1/runs")
  [[ $code == 401 ]] || die "POST /v1/runs без ключа: $code, ожидался 401"
  if [[ -n ${REPORTS_KEY_CI:-} ]]; then
    code=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$ca" -H @- "$url/v1/runs/00000000-0000-0000-0000-000000000000" \
      <<<"Authorization: Bearer $REPORTS_KEY_CI")
    [[ $code == 404 ]] || die "GET /v1/runs/<нет такого> с ключом стенда: $code, ожидался 404"
  fi
  code=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$ca" "$url/widget/neral-report.js")
  [[ $code == 200 ]] || die "/widget/neral-report.js: $code, ожидался 200"
  code=$(curl -s -o /dev/null -w '%{http_code}' --cacert "$ca" "$url/metrics")
  [[ $code == 404 ]] || die "/metrics снаружи: $code, ожидался 404"
  info "дымовые проверки пройдены: $url"
}

restore() {
  local key=${1:?укажите SNAPSHOT=snapshots/<ключ>} work
  work=$(mktemp -d)
  trap 'rm -rf "$work"' RETURN
  dc run --rm --no-deps -T --user "$(id -u):$(id -g)" -v "$work:/work" rclone \
    copyto "s3:$S3_BUCKET_SNAPSHOT/$key" /work/snapshot.dump
  dc exec -T postgres pg_restore -U reports -d reports --clean --if-exists --no-owner <"$work/snapshot.dump"
  info "снимок $key восстановлен в базу стенда"
}

ensure_env
case ${1:-} in
  up) up ;;
  down) dc down ;;
  clean) dc down -v --remove-orphans ;;
  logs) dc logs -f --tail=200 ;;
  test) smoke ;;
  migrate) "$ROOT/scripts/migrate.sh" local ;;
  restore) restore "${2:-${SNAPSHOT:-}}" ;;
  *) die "использование: $0 up|down|clean|logs|test|migrate|restore <ключ>" ;;
esac
