#!/usr/bin/env bash
# Публикация пакетов (R5, make publish): POST /v1/admin/packages:sync ключом инсталляции — сервис читает каталог
# пакетов, проверяет каждый (validate, роль источника) и сохраняет версии; пакет с ошибками не публикуется.
#   REPORTS_URL — адрес сервиса (по умолчанию локальный стенд), REPORTS_KEY — серверный ключ инсталляции
#   (по умолчанию ключ стенда «ci» из .env.stand), REPORTS_CA — корень CA (локально — из Caddy стенда).
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
umask 077
url=${REPORTS_URL:-}
key=${REPORTS_KEY:-}
ca=()
if [[ -z $url ]]; then # локальный стенд
  url=https://localhost:${REPORTS_HTTPS_PORT:-8444}
  if [[ -z $key && -f $ROOT/.env.stand ]]; then
    key=$(sed -n 's/^REPORTS_KEY_CI=//p' "$ROOT/.env.stand")
  fi
  docker compose -f "$ROOT/compose.yaml" -f "$ROOT/compose.local.yaml" exec -T caddy \
    cat /data/caddy/pki/authorities/local/root.crt >"$work/ca.crt"
  ca=(--cacert "$work/ca.crt")
fi
[[ -n ${REPORTS_CA:-} ]] && ca=(--cacert "$REPORTS_CA")
[[ -n $key ]] || die "не задан REPORTS_KEY — серверный ключ инсталляции"
printf 'Authorization: Bearer %s\n' "$key" >"$work/auth"

code=$(curl -sS -m 150 -o "$work/out" -w '%{http_code}' "${ca[@]}" -H "@$work/auth" -X POST "$url/v1/admin/packages:sync")
if [[ $code == 202 ]]; then # сервис не дождался конца проверки — ждём итог задачи sync
  id=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["sync_id"])' "$work/out")
  for _ in $(seq 120); do
    sleep 5
    code=$(curl -sS -m 30 -o "$work/out" -w '%{http_code}' "${ca[@]}" -H "@$work/auth" "$url/v1/admin/syncs/$id")
    grep -qE '"status": *"(queued|running)"' "$work/out" || break
  done
fi
cat "$work/out"
echo
[[ $code == 200 ]] || die "публикация: HTTP $code"
