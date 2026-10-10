#!/usr/bin/env bash
# Выкатка сервиса отчётов на сервер (make deploy; в CI — по вливу в stage). Выполняется на раннере, сервер — по SSH.
# Схема — копия выкатки шлюза (reports-llm, infra-deploy R14–R19; спека reports-service R35).
#
#   check-host → recover → transfer → migrate → switch → up → smoke → confirm → edge
#   (сбой после switch до confirm → rollback; сбой edge — ошибка без отката: сервис исправен, неисправен вход)
#
# Значения площадки — только из полей контракта neral-devops (contract.md) в отображении workflow: REPORTS_URL,
# REPORTS_PORT, DATA_DIR, COMPOSE_PROJECT; значений по умолчанию у них нет. Каждый этап по завершении печатает
# «deploy: phase=<этап>» (recover — только если восстановление было). Ключи и пароли не печатаются; .env собирается
# на раннере и на сервере лежит с правами 0600. Окружение — deploy/README.md.
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

phase() { echo "deploy: phase=$1"; }

# обязательные входы — до любого обращения к машине; в сообщении — имя входа
for k in REPORTS_URL REPORTS_PORT DATA_DIR COMPOSE_PROJECT DEPLOY_HOST REPORTS_TAG PGPASSWORD LLM_API_KEY; do
  [[ -n ${!k:-} ]] || die "не задан $k (входы выкатки — deploy/README.md; поля площадки — neral-devops contract.md)"
done
[[ $REPORTS_URL =~ ^https?://[^/[:space:]]+$ ]] || die "REPORTS_URL: ожидался адрес вида https://<домен> без пути"
if [[ ! $REPORTS_PORT =~ ^[0-9]+$ ]] || ((REPORTS_PORT < 1 || REPORTS_PORT > 65535)); then
  die "REPORTS_PORT: ожидался номер порта"
fi
[[ $DATA_DIR =~ ^/[A-Za-z0-9._/-]+$ ]] || die "DATA_DIR: ожидался абсолютный путь без пробелов"
[[ $COMPOSE_PROJECT =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "COMPOSE_PROJECT: ожидалось имя проекта compose ([a-z0-9_-])"
DEPLOY_PORT=${DEPLOY_PORT:-22}
DEPLOY_USER=${DEPLOY_USER:-deploy}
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

# shellcheck disable=SC2153 # DEPLOY_HOST проверен среди обязательных входов
rsh() {
  ssh -i "$key" -p "$DEPLOY_PORT" -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$kh" \
    -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 "$DEPLOY_USER@$DEPLOY_HOST" "$@"
}
# сценарий операций передаётся аргументом (stdin свободен для архива релиза); оболочка deploy — bash
REMOTE_SH=$(<"$ROOT/deploy/remote.sh")
remote() { rsh "DATA_DIR=$(printf '%q' "$DATA_DIR") bash -c $(printf '%q' "$REMOTE_SH") remote.sh $*"; }

# --- .env релиза: все ключи deploy/env.example, значения непустые, без пробелов и кавычек ---
REPORTS_SOURCES_ENV=$DATA_DIR/config/sources.env
REPORTS_KEYS_ENV=$DATA_DIR/config/keys.env
LLM_BASE_URL=${LLM_BASE_URL:-https://openrouter.ai/api/v1}
LLM_TIMEOUT_S=${LLM_TIMEOUT_S:-120}
S3_REGION=${S3_REGION:-us-east-1}
export REPORTS_SOURCES_ENV REPORTS_KEYS_ENV LLM_BASE_URL LLM_TIMEOUT_S S3_REGION SNAPSHOT_RETAIN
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

# --- check-host: Docker, compose, DATA_DIR на запись и место; машина не тронута ---
rsh "DATA_DIR=$(printf '%q' "$DATA_DIR") MIN_FREE_MB=$(printf '%q' "${MIN_FREE_MB:-1024}") bash -s" \
  <"$ROOT/deploy/check-host.sh" >&2 || die "машина не готова (DATA_DIR=$DATA_DIR) — выкатка остановлена"
phase check-host

# --- recover: прерванная прежде выкатка (current ≠ confirmed) ---
rec=$(remote recover) || die "восстановление прерванной выкатки не удалось"
if grep -q '^RECOVERED' <<<"$rec"; then phase recover; fi

# --- transfer: релиз в отдельный каталог, образ — без реестра; рабочая версия не тронута ---
tar -czf - -C "$ROOT" compose.yaml compose.prod.yaml deploy/monitoring scripts/lib.sh scripts/migrate.sh \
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

remote smoke "$REPORTS_TAG" >&2 || rollback "дымовая проверка на хосте не прошла"
phase smoke

remote confirm "$REPORTS_TAG"
phase confirm

# --- edge (R10 б): сервис через вход площадки, REPORTS_URL; сбой — ошибка без отката (релиз подтверждён) ---
edge() {
  local code i
  for ((i = 0; i < 10; i++)); do
    curl -fsS -m 10 "$REPORTS_URL/health" 2>/dev/null | grep -q "\"version\": *\"$REPORTS_TAG\"" && break
    sleep 3
  done
  ((i < 10)) || {
    info "через вход $REPORTS_URL/health не отдаёт версию $REPORTS_TAG"
    return 1
  }
  code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$REPORTS_URL/metrics")
  [[ $code == 404 ]] || {
    info "через вход /metrics: $code, ожидался 404"
    return 1
  }
}
edge || die "сервис исправен ($REPORTS_TAG подтверждён на 127.0.0.1:$REPORTS_PORT), вход площадки его не пропускает — \
нужна правка входа (neral-devops), отката нет"
phase edge
info "выкачен $REPORTS_TAG: $REPORTS_URL"
