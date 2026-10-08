#!/usr/bin/env bash
# Операции выкатки на сервере (ssh … bash -s -- <команда> [тег] < deploy/remote.sh). Каталог — /srv/reports/deploy:
#   releases/<тег>/  compose-файлы, конфиги, .env (0600) — после записи не меняются
#   current          ссылка на работающий релиз (переключается атомарно)
#   confirmed        тег последнего релиза, прошедшего дымовую проверку
# Проект compose — всегда neral-reports; команды выполняются из current (или из каталога релиза для миграций).
set -Eeuo pipefail
D=/srv/reports/deploy
DATA=/srv/reports
cmd=${1:?команда}
tag=${2:-}

dc() { docker compose -p neral-reports -f compose.yaml -f compose.prod.yaml --env-file .env "$@"; }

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
    mkdir -p "$D/releases" "$DATA"/{postgres,caddy,caddy-config,prometheus,alertmanager} "$DATA"/config/{installations,packages}
    # секреты источников и SHA-256 серверных ключей инсталляций — заполняет владелец (deploy/README.md)
    for f in sources.env keys.env; do
      [[ -f $DATA/config/$f ]] || install -m 600 /dev/null "$DATA/config/$f"
    done
    chmod 0777 "$DATA/prometheus" "$DATA/alertmanager" # процессы мониторинга работают как nobody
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
  ca) # корень внутреннего CA Caddy (TLS_MODE=internal)
    cd "$D/current"
    dc exec -T caddy cat /data/caddy/pki/authorities/local/root.crt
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
