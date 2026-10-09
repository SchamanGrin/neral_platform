#!/usr/bin/env bash
# Выкатка сервиса отчётов на сервер (make deploy; в CI — по вливу в stage). Выполняется на раннере, сервер — по SSH.
# Схема — копия выкатки шлюза (reports-llm, infra-deploy R14–R19; спека reports-service R35).
#
#   recover → check-host → transfer → migrate → switch → up → smoke → confirm   (сбой после switch → rollback)
#
# Каждый этап по завершении печатает «deploy: phase=<этап>» (recover — только если восстановление было).
# Ключи и пароли не печатаются; .env собирается на раннере и на сервере лежит с правами 0600.
# Окружение — deploy/README.md.
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

phase() { echo "deploy: phase=$1"; }

: "${DEPLOY_HOST:?не задан DEPLOY_HOST}" "${REPORTS_TAG:?не задан REPORTS_TAG}" "${REPORTS_DOMAIN:?не задан REPORTS_DOMAIN}"
: "${PGPASSWORD:?не задан PGPASSWORD}" "${LLM_API_KEY:?не задан LLM_API_KEY}"
DEPLOY_PORT=${DEPLOY_PORT:-22}
DEPLOY_USER=${DEPLOY_USER:-deploy}
TLS_MODE=${TLS_MODE:-acme}
REPORTS_URL=${REPORTS_URL:-https://$REPORTS_DOMAIN}
SNAPSHOT_RETAIN=${SNAPSHOT_RETAIN:-10}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
umask 077

# ключ выкатки и ключ хоста: файлом (*_FILE) или содержимым (секреты CI)
key=${DEPLOY_SSH_KEY_FILE:-}
if [[ -z $key ]]; then
  : "${DEPLOY_SSH_KEY:?не задан DEPLOY_SSH_KEY_FILE или DEPLOY_SSH_KEY}"
  key=$work/id
  printf '%s\n' "$DEPLOY_SSH_KEY" >"$key"
fi
kh=${DEPLOY_KNOWN_HOSTS_FILE:-}
if [[ -z $kh ]]; then
  : "${DEPLOY_KNOWN_HOSTS:?не задан DEPLOY_KNOWN_HOSTS_FILE или DEPLOY_KNOWN_HOSTS}"
  kh=$work/known_hosts
  printf '%s\n' "$DEPLOY_KNOWN_HOSTS" >"$kh"
fi

rsh() {
  ssh -i "$key" -p "$DEPLOY_PORT" -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$kh" \
    -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$DEPLOY_USER@$DEPLOY_HOST" "$@"
}
# сценарий операций передаётся аргументом (stdin свободен для архива релиза); оболочка deploy — bash
REMOTE_SH=$(<"$ROOT/deploy/remote.sh")
remote() { rsh "bash -c $(printf '%q' "$REMOTE_SH") remote.sh $*"; }

# --- .env релиза: все ключи deploy/env.example, значения непустые, без пробелов и кавычек ---
case $TLS_MODE in
  acme) CADDY_TLS=${ACME_EMAIL:?TLS_MODE=acme: не задан ACME_EMAIL} ;;
  internal) CADDY_TLS=internal ;;
  *) die "TLS_MODE: acme или internal" ;;
esac
DATA_DIR=/srv/reports
REPORTS_SOURCES_ENV=$DATA_DIR/config/sources.env
REPORTS_KEYS_ENV=$DATA_DIR/config/keys.env
LLM_BASE_URL=${LLM_BASE_URL:-https://openrouter.ai/api/v1}
LLM_TIMEOUT_S=${LLM_TIMEOUT_S:-120}
ACME_EMAIL=${ACME_EMAIL:-none@localhost}
S3_REGION=${S3_REGION:-us-east-1}
export CADDY_TLS DATA_DIR REPORTS_SOURCES_ENV REPORTS_KEYS_ENV LLM_BASE_URL LLM_TIMEOUT_S ACME_EMAIL S3_REGION SNAPSHOT_RETAIN
mkdir -p "$work/release"
while IFS='=' read -r k _; do
  [[ $k =~ ^[A-Z][A-Z0-9_]*$ ]] || continue
  v=${!k:-}
  [[ -n $v ]] || die "для .env сервера не задано $k"
  case $v in *[[:space:]\"\'\$\`]*) die "значение $k содержит пробел, кавычку, \$ или \`" ;; esac
  printf '%s=%s\n' "$k" "$v"
done <"$ROOT/deploy/env.example" >"$work/release/.env"

docker image inspect "neral-reports/service:$REPORTS_TAG" >/dev/null 2>&1 ||
  die "нет образа neral-reports/service:$REPORTS_TAG — сначала make build"

# --- recover: прерванная прежде выкатка (current ≠ confirmed) ---
rec=$(remote recover) || die "восстановление прерванной выкатки не удалось"
if grep -q '^RECOVERED' <<<"$rec"; then phase recover; fi

# --- check-host ---
rsh "bash -s" <"$ROOT/deploy/check-host.sh" >&2
phase check-host

# --- transfer: релиз в отдельный каталог, образ — без реестра; рабочая версия не тронута ---
tar -czf - -C "$ROOT" compose.yaml compose.prod.yaml deploy/caddy deploy/monitoring scripts/lib.sh scripts/migrate.sh \
  -C "$work/release" .env | remote prepare "$REPORTS_TAG"
if ! remote has-image "$REPORTS_TAG"; then
  docker save "neral-reports/service:$REPORTS_TAG" | gzip -1 | rsh "gunzip | docker load -q" >&2
fi
phase transfer

# --- migrate: снимок (если есть новые миграции) и миграции из каталога релиза; до переключения ---
remote migrate "$REPORTS_TAG" >&2 || die "миграции не прошли — рабочая версия не тронута"
phase migrate

# --- switch / up / smoke: любой сбой — откат на подтверждённый релиз ---
rollback() {
  info "сбой после переключения: $1 — откат на подтверждённый релиз"
  remote rollback >&2 || info "откат не удался — нужна ручная проверка сервера (deploy/README.md)"
  phase rollback
  exit 1
}

remote switch "$REPORTS_TAG"
phase switch

remote up >&2 || rollback "контейнеры не стали здоровыми"
phase up

smoke() {
  local curl_ca=() code i
  if [[ $TLS_MODE == internal ]]; then
    remote ca >"$work/ca.crt" || return 1
    curl_ca=(--cacert "$work/ca.crt")
  fi
  for ((i = 0; i < 30; i++)); do # сертификат Let's Encrypt может выпускаться до минуты
    curl -fsS -m 10 "${curl_ca[@]}" "$REPORTS_URL/health" 2>/dev/null | grep -q "\"version\": *\"$REPORTS_TAG\"" && break
    sleep 3
  done
  ((i < 30)) || {
    info "/health не отдаёт версию $REPORTS_TAG"
    return 1
  }
  code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "${curl_ca[@]}" -X POST "$REPORTS_URL/v1/runs")
  [[ $code == 401 ]] || {
    info "POST /v1/runs без ключа: $code, ожидался 401"
    return 1
  }
  code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "${curl_ca[@]}" "$REPORTS_URL/widget/neral-report.js")
  [[ $code == 200 ]] || {
    info "/widget/neral-report.js: $code, ожидался 200"
    return 1
  }
  code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "${curl_ca[@]}" "$REPORTS_URL/metrics")
  [[ $code == 404 ]] || {
    info "/metrics снаружи: $code, ожидался 404"
    return 1
  }
}
smoke || rollback "дымовая проверка не прошла"
phase smoke

remote confirm "$REPORTS_TAG"
phase confirm
info "выкачен $REPORTS_TAG: $REPORTS_URL"
