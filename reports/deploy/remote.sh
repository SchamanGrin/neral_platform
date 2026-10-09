#!/usr/bin/env bash
# Операции выкатки на сервере (ssh … DATA_DIR=… bash -c <сценарий> remote.sh <команда> [тег]). Каталог —
# ${DATA_DIR}/deploy (DATA_DIR — поле контракта площадки):
#   releases/<тег>/  compose-файлы, конфиги, .env (0600) — после записи не меняются
#   current          ссылка на работающий релиз (переключается атомарно)
#   confirmed        тег последнего релиза, прошедшего дымовую проверку
# Проект compose — COMPOSE_PROJECT из .env релиза; команды выполняются из current (или из каталога релиза для миграций).
set -Eeuo pipefail
DATA=${DATA_DIR:?не задан DATA_DIR}
D=$DATA/deploy
cmd=${1:?команда}
tag=${2:-}

dc() {
  local project
  project=$(sed -n 's/^COMPOSE_PROJECT=//p' .env)
  docker compose -p "${project:?нет COMPOSE_PROJECT в .env релиза}" -f compose.yaml -f compose.prod.yaml --env-file .env "$@"
}

switch_to() { # атомарная замена ссылки current
  ln -sfn "releases/$1" "$D/current.tmp"
  mv -T "$D/current.tmp" "$D/current"
}

up_current() {
  cd "$D/current"
  # shellcheck source=/dev/null
  . scripts/lib.sh
  dc up -d --remove-orphans
  compose_wait dc
}

case $cmd in
  recover) # current ≠ confirmed (прерванная выкатка) → вернуть подтверждённый релиз
    [[ -L $D/current && -f $D/confirmed ]] || exit 0
    cur=$(basename "$(readlink "$D/current")")
    conf=$(cat "$D/confirmed")
    [[ $cur == "$conf" ]] && exit 0
    switch_to "$conf"
    up_current
    echo "RECOVERED $cur -> $conf"
    ;;
  prepare) # распаковать релиз из stdin (tar.gz) во временный каталог; тот же тег с тем же содержимым — оставить
    mkdir -p "$D/releases" "$DATA"/{postgres,prometheus,alertmanager} "$DATA"/config/{installations,packages}
    # секреты источников и SHA-256 серверных ключей инсталляций — заполняет владелец (deploy/README.md)
    for f in sources.env keys.env; do
      [[ -f $DATA/config/$f ]] || install -m 600 /dev/null "$DATA/config/$f"
    done
    # процессы мониторинга работают как nobody; после первого запуска Docker передаёт каталог тома владельцу из
    # образа (nobody) — права меняем, только пока каталог наш, иначе повторная выкатка падает на chmod
    for d in "$DATA/prometheus" "$DATA/alertmanager"; do
      if [[ -O $d ]]; then chmod 0777 "$d"; fi
    done
    tmp="$D/releases/.incoming-$tag"
    rm -rf "$tmp"
    mkdir -p "$tmp"
    tar -xzf - -C "$tmp"
    chmod 600 "$tmp/.env"
    if [[ -d $D/releases/$tag ]] && diff -rq "$tmp" "$D/releases/$tag" >/dev/null; then
      rm -rf "$tmp"
    else
      rm -rf "$D/releases/$tag.old"
      [[ -d $D/releases/$tag ]] && mv "$D/releases/$tag" "$D/releases/$tag.old"
      mv "$tmp" "$D/releases/$tag"
      rm -rf "$D/releases/$tag.old"
    fi
    ;;
  has-image)
    docker image inspect "neral-reports/service:$tag" >/dev/null 2>&1
    ;;
  migrate)
    cd "$D/releases/$tag"
    bash scripts/migrate.sh server
    ;;
  switch)
    switch_to "$tag"
    ;;
  up)
    up_current
    ;;
  smoke) # R10 (а): сервис на хосте, мимо входа — /health с версией тега, POST /v1/runs без ключа — 401, виджет — 200
    port=$(sed -n 's/^REPORTS_PORT=//p' "$D/current/.env")
    url=http://127.0.0.1:$port
    for ((i = 0; i < 20; i++)); do
      curl -fsS -m 10 "$url/health" 2>/dev/null | grep -q "\"version\": *\"$tag\"" && break
      sleep 3
    done
    ((i < 20)) || {
      echo "$url/health не отдаёт версию $tag" >&2
      exit 1
    }
    code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' -X POST "$url/v1/runs")
    [[ $code == 401 ]] || {
      echo "POST $url/v1/runs без ключа: $code, ожидался 401" >&2
      exit 1
    }
    code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$url/widget/neral-report.js")
    [[ $code == 200 ]] || {
      echo "$url/widget/neral-report.js: $code, ожидался 200" >&2
      exit 1
    }
    ;;
  confirm) # атомарная запись подтверждённого релиза; уборка старых релизов и образов (последние 3)
    printf '%s\n' "$tag" >"$D/confirmed.tmp"
    mv -T "$D/confirmed.tmp" "$D/confirmed"
    keep=$(
      cd "$D/releases"
      # shellcheck disable=SC2012 # имена релизов — теги (git SHA), ls без -a скрывает .incoming-*
      ls -1t | head -n 3
      echo "$tag"
      basename "$(readlink "$D/current")"
    )
    for r in "$D"/releases/*; do
      n=$(basename "$r")
      grep -qx "$n" <<<"$keep" || rm -rf "$r"
    done
    docker images --format '{{.Tag}}' neral-reports/service | while read -r t; do
      grep -qx "$t" <<<"$keep" || docker rmi "neral-reports/service:$t" >/dev/null 2>&1 || true
    done
    ;;
  rollback) # вернуть подтверждённый релиз; его нет (первая выкатка) — остановить незавершённый
    if [[ -f $D/confirmed ]]; then
      switch_to "$(cat "$D/confirmed")"
      up_current
    elif [[ -L $D/current ]]; then
      cd "$D/current" && dc down
    fi
    ;;
  *)
    echo "неизвестная команда: $cmd" >&2
    exit 2
    ;;
esac
