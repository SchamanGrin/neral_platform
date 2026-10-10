#!/usr/bin/env bash
# Миграции схемы с защитным снимком: local (корень репозитория, make migrate) | server (каталог релиза на сервере,
# вызывает deploy/remote.sh). Порядок — как у шлюза (infra-deploy R21, R24):
#   1. Postgres — до healthy без пересоздания работающего (up --no-recreate);
#   2. есть неприменённые миграции → снимок pg_dump → S3 (метаданные sha256) → сверка хеша скачанного → ротация;
#   3. reports-service migrate (транзакция на миграцию, advisory lock, lock_timeout с повторами).
# Сбой снимка или S3 — миграции не выполняются.
set -Eeuo pipefail
DIR=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=scripts/lib.sh
. "$DIR/lib.sh"

case ${1:-} in
  local)
    ROOT=$(cd "$DIR/.." && pwd)
    dc() { docker compose -f "$ROOT/compose.yaml" -f "$ROOT/compose.local.yaml" "$@"; }
    ;;
  server)
    dc() { docker compose -p "$COMPOSE_PROJECT" -f compose.yaml -f compose.prod.yaml --env-file .env "$@"; }
    set -a
    # shellcheck source=/dev/null
    . ./.env
    set +a
    : "${COMPOSE_PROJECT:?нет COMPOSE_PROJECT в .env релиза}"
    ;;
  *) die "использование: $0 local|server" ;;
esac

: "${S3_BUCKET_SNAPSHOT:?не задан S3_BUCKET_SNAPSHOT}" "${REPORTS_TAG:?не задан REPORTS_TAG}"
retain=${SNAPSHOT_RETAIN:-10}

dc up -d --no-recreate --wait postgres

pending=$(dc run --rm --no-deps -T migrate migrate --pending | tail -n1)
[[ $pending =~ ^[0-9]+$ ]] || die "не удалось узнать число неприменённых миграций: $pending"

if ((pending > 0)); then
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
  key="snapshots/$(date -u +%Y%m%dT%H%M%SZ)-$REPORTS_TAG.dump"
  # документы, версии и слепки бессрочны (R19) — снимок целиком
  dc exec -T postgres pg_dump -U reports -d reports -Fc >"$work/snapshot.dump"
  sum=$(sha256sum "$work/snapshot.dump" | cut -d' ' -f1)
  dc run --rm --no-deps -T -v "$work:/work:ro" rclone \
    copyto /work/snapshot.dump "s3:$S3_BUCKET_SNAPSHOT/$key" --metadata --metadata-set "sha256=$sum"
  remote=$(dc run --rm --no-deps -T rclone hashsum sha256 --download "s3:$S3_BUCKET_SNAPSHOT/$key" | awk '{print $1}')
  [[ $remote == "$sum" ]] || die "снимок в S3 не совпал с исходным (sha256) — миграции не выполнены"
  info "снимок перед миграцией: $key ($pending новых миграций)"
  # ротация: оставить последние $retain (имена начинаются с времени UTC — порядок по имени)
  mapfile -t old < <(dc run --rm --no-deps -T rclone lsf --files-only "s3:$S3_BUCKET_SNAPSHOT/snapshots/" |
    sort | head -n "-$retain")
  for f in "${old[@]}"; do
    [[ -n $f ]] && dc run --rm --no-deps -T rclone deletefile "s3:$S3_BUCKET_SNAPSHOT/snapshots/$f"
  done
fi

dc run --rm --no-deps -T migrate
