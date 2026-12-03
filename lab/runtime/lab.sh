#!/usr/bin/env bash
# Команды платформенного runtime ВМ задания BI Lab (B2, neral_platform#9).
#
#   lab.sh init                 создать state вне git: .env со случайными секретами (0600), page-password, датасет seed 42
#   lab.sh start                docker compose up -d (идемпотентно: повторный up сохраняет данные в томах)
#   lab.sh health               дождаться готовности ClickHouse/Postgres/Airflow; состояние без секретов
#   lab.sh reset-raw --yes      ЯВНО восстановить исходный raw: уничтожаются только 7 raw-таблиц базы retail,
#                               рабочие таблицы/базы кандидата сохраняются; без --yes — только предупреждение (код 2)
#   lab.sh dbt -- <args>        запустить dbt в контейнере платформы (профиль /platform)
#   lab.sh sql "<SQL>"          выполнить SQL через HTTP ClickHouse от пользователя candidate (технический пример)
#   lab.sh status               состояние сервисов без секретов
#   lab.sh stop | restart       остановить / перезапустить стек (данные в томах сохраняются)
#   lab.sh destroy --yes        удалить контейнеры, тома и state — необратимо, только с --yes
#
# Правила: секреты не печатаются и не попадают в argv процессов хоста (только --env-file и env
# контейнеров; внутри контейнеров пароли раскрываются из env, а не передаются аргументами).
# При отсутствии state (init не выполнен) — отказ с инструкцией; ошибка загрузки — явный ненулевой код.
# Скрипт работает от непривилегированного пользователя в группе docker; sudo не требуется.
# LAB_STATE (по умолчанию <runtime>/state) — каталог вне git; добавлен в .gitignore.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
STATE=${LAB_STATE:-"$HERE/state"}
BASE_ENV=$STATE/base.env
SECRET_ENV=$STATE/secret.env
DATASET_DIR=$STATE/dataset
LOG=$STATE/lab.log
GEN=$HERE/../gen

# umask 077 — до создания любых файлов state (секреты, лог, выгрузки загрузчика)
umask 077

# образ загрузчика — тот же тег, что в .env.example (оттуда его читает рецепт стенда на шаге build);
# LAB_LOADER_IMAGE позволяет переопределить без правки файлов
LOADER_IMAGE=${LAB_LOADER_IMAGE:-$(sed -n 's/^LOADER_IMAGE=//p' "$HERE/.env.example")}

# 7 raw-таблиц контракта (единый источник — lab/gen/schema.py; здесь только для предупреждения)
RAW_TABLES="raw_customer raw_product raw_order raw_order_item raw_payment raw_refund raw_ad_spend"

say() { printf '%s\n' "$*"; }
log() { [[ -d $STATE ]] && printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG"; }
die() { printf 'ОШИБКА: %s\n' "$*" >&2; log "error: $*"; exit 1; }

compose() {
  docker compose --project-directory "$HERE" --env-file "$BASE_ENV" --env-file "$SECRET_ENV" -f "$HERE/compose.yml" "$@"
}
need_state() {
  [[ -f $BASE_ENV && -f $SECRET_ENV ]] \
    || die "нет state ($STATE: нужны base.env и secret.env): выполните 'lab.sh init' — секреты генерируются в state вне git"
}
# вывод docker/загрузчика без секретов: каждое ЗНАЧЕНИЕ секретной переменной из secret.env заменяется
# на *** (по фактическому значению, не по имени). Не секреты (имена пользователей, роль) пропускаются —
# иначе маскировались бы обычные слова. Значения экранируются посимвольно и уходят sed'у скриптом через
# process substitution — в argv процессов хоста значений нет.
mask() {
  if [[ ! -f $SECRET_ENV ]]; then cat; return; fi
  sed -E -f <(awk '
    /^[A-Z_]+=.+$/ {
      k = substr($0, 1, index($0, "=") - 1)
      if (k ~ /(_USERNAME|_USER|_ROLE)$/ || k ~ /_IMAGE$/) next
      v = substr($0, index($0, "=") + 1); esc = ""
      for (i = 1; i <= length(v); i++) { c = substr(v, i, 1)
        if (c ~ /[][(){}.^$*+?|\\\/&]/) esc = esc "\\"
        esc = esc c }
      printf "%ss|%s|***|%s", (seen++ ? ";" : ""), esc, ""
    } END { print "" }' "$SECRET_ENV")
}

# --- init ---
# атомарная запись: временный файл в том же каталоге (0600 по umask), затем rename
write_atomic() { local f=$1; cat >"$f.tmp" && mv -f "$f.tmp" "$f"; }

cmd_init() {
  [[ -d $GEN ]] || die "нет lab/gen рядом с runtime ($GEN)"
  local caddy_image
  caddy_image=$(sed -n 's/^CADDY_IMAGE=//p' "$HERE/.env.example")
  if [[ -f $BASE_ENV && -f $SECRET_ENV ]]; then
    say "state уже есть: $STATE — секреты не перегенерируются (иначе сервисы потеряют данные в томах)"
  else
    # частичный сбой прошлого init (остался один файл/каталог) — не рабочее состояние: пересоздаём оба файла
    mkdir -p "$STATE" && chmod 700 "$STATE"
    say "генерация секретов и bcrypt-хеша (одноразовый контейнер Caddy, без сети)…"
    local basic_hash
    # пароль страницы задания — файл 0600; caddy hash-password без --plaintext читает его из stdin
    # (пароля нет в argv). stdin — из файла, не из конвейера: caddy читает одну строку и закрывает stdin,
    # писатель конвейера получил бы SIGPIPE, и pipefail уронил бы init при полученном хеше.
    python3 -c 'import secrets;print(secrets.token_urlsafe(18))' >"$STATE/page-password.tmp" \
      && mv -f "$STATE/page-password.tmp" "$STATE/page-password"
    chmod 600 "$STATE/page-password"
    basic_hash=$(docker run --rm -i --network none --entrypoint caddy "$caddy_image" hash-password \
      <"$STATE/page-password" 2>/dev/null) \
      || die "не удалось получить bcrypt-хеш через docker run caddy (нужен Docker и образ $caddy_image)"
    [[ -n $basic_hash ]] || die "caddy hash-password вернул пустой хеш"
    {
      printf '# Образы платформенного runtime. Сгенерировано lab.sh init; вне git.\n'
      sed -n '/^# --- образы/,/^CADDY_IMAGE=/p' "$HERE/.env.example" | sed '/^#/d'
    } | write_atomic "$BASE_ENV"
    {
      printf '# Секреты платформенного runtime. Сгенерировано lab.sh init; вне git; не печатать.\n'
      printf '# Значения literal: compose --env-file не интерполирует $ в bcrypt-хеше.\n'
      printf 'POSTGRES_PASSWORD=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
      printf 'AIRFLOW_FERNET_KEY=%s\n' "$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
      printf 'AIRFLOW_WEBSERVER_SECRET_KEY=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')"
      printf 'AIRFLOW_USERNAME=candidate\n'
      printf 'AIRFLOW_PASSWORD=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
      printf 'AIRFLOW_ROLE=%s\n' "${AIRFLOW_ROLE:-User}"
      printf 'CLICKHOUSE_CANDIDATE_PASSWORD=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
      printf 'CLICKHOUSE_LOADER_PASSWORD=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
      printf 'LAB_BASIC_AUTH_USER=candidate\n'
      # bcrypt-хеш содержит '$' — compose не интерполирует значения из --env-file, хеш хранится literal
      printf 'LAB_BASIC_AUTH_HASH=%s\n' "$basic_hash"
    } | write_atomic "$SECRET_ENV"
    say "state создан: $STATE; пароль страницы задания — $STATE/page-password (передаёт кандидату владелец, ADR-029)"
  fi
  # фиксированный исходный набор (seed 42) — детерминированно, в state, вне git
  if [[ ! -f $DATASET_DIR/manifest.json ]]; then
    mkdir -p "$DATASET_DIR"
    (cd "$GEN" && python3 generator.py --seed 42 --out "$DATASET_DIR") | sed 's/^/  /'
    say "датасет seed 42 сгенерирован в $DATASET_DIR"
  else
    say "датасет уже есть: $DATASET_DIR (seed 42)"
  fi
  log "init: ok"
}

# --- start / stop / restart / status ---
cmd_start() {
  need_state
  compose up -d --remove-orphans 2>&1 | mask | tee -a "$LOG"
  log "start: ok"
}
cmd_stop() { need_state; compose stop 2>&1 | mask | tee -a "$LOG"; log "stop: ok"; }
cmd_restart() { cmd_stop; cmd_start; }
cmd_status() { need_state; compose ps --format 'table {{.Service}}\t{{.State}}\t{{.Health}}'; }

# --- health ---
health_of() { compose ps --format '{{.Health}}' "$1" 2>/dev/null || true; }
cmd_health() {
  need_state
  local i svc
  for i in $(seq 1 60); do
    local ok=1
    for svc in clickhouse postgres airflow-webserver; do
      [[ $(health_of "$svc") == healthy ]] || { ok=0; break; }
    done
    if ((ok)); then say "healthy: clickhouse, postgres, airflow-webserver"; log "health: ok"; return 0; fi
    sleep 5
  done
  say "не готово за 5 мин; состояние сервисов:"
  cmd_status
  log "health: timeout"
  return 1
}

# --- reset-raw (и начальная загрузка) ---
cmd_reset_raw() {
  need_state
  local arg=${1:-}
  if [[ $arg != --yes ]]; then
    say "ВНИМАНИЕ: восстановление исходного набора ПОЛНОСТЬЮ ЗАМЕНЯЕТ raw-таблицы базы retail:"
    say "  $RAW_TABLES"
    say "Рабочие таблицы и базы кандидата не затрагиваются. Подтверждение: lab.sh reset-raw --yes"
    log "reset-raw: предупреждение показано, загрузка не запущена"
    return 2
  fi
  [[ -f $DATASET_DIR/manifest.json ]] || die "нет датасета в $DATASET_DIR — выполните lab.sh init"
  [[ $(health_of clickhouse) == healthy ]] || die "ClickHouse не healthy — выполните lab.sh start && lab.sh health"
  # Контейнеру загрузчика — ТОЛЬКО пароль lab_loader (однострочный файл на лету из secret.env; в argv
  # хоста его нет). DSN загрузчик собирает сам внутри контейнера из env; при отказе traceback не
  # печатается (в нём может быть DSN) — только последние строки вывода через mask.
  local rc=0
  docker run --rm -i --network "neral-lab_default" \
    --env-file <(grep '^CLICKHOUSE_LOADER_PASSWORD=' "$SECRET_ENV") \
    -e CLICKHOUSE_HOST=clickhouse -e CLICKHOUSE_DB=retail -e CLICKHOUSE_USER=lab_loader \
    -v "$DATASET_DIR:/dataset:ro" "$LOADER_IMAGE" \
    >"$STATE/reset-raw.out" 2>&1 || rc=$?
  mask <"$STATE/reset-raw.out" | tail -n 40 | tee -a "$LOG"
  ((rc == 0)) && log "reset-raw: ok" || { log "reset-raw: failed rc=$rc"; die "загрузка raw не удалась (код $rc), вывод выше"; }
}

# --- dbt / sql: технические примеры, не решение кейса ---
cmd_dbt() {
  need_state
  [[ $# -gt 0 ]] || die "укажите аргументы dbt, например: lab.sh dbt -- debug"
  [[ $1 == -- ]] && shift
  compose run --rm dbt dbt "$@" 2>&1 | mask | tee -a "$LOG"
}
cmd_sql() {
  need_state
  [[ $# -gt 0 ]] || die "укажите SQL аргументом, например: lab.sh sql 'SELECT 1'"
  # SQL — по pipe (stdin) внутрь контейнера ClickHouse, wget --post-file /dev/stdin; пароль — из env
  # контейнера (header). В argv хоста и контейнера нет ни пароля, ни SQL (SQL может содержать literal)
  printf '%s' "$1" | compose exec -T clickhouse sh -c \
    'exec wget -qO- --header "X-ClickHouse-User: candidate" --header "X-ClickHouse-Key: $CLICKHOUSE_CANDIDATE_PASSWORD" --post-file /dev/stdin http://127.0.0.1:8123/' \
    | mask | tee -a "$LOG"
}

# --- destroy ---
cmd_destroy() {
  need_state
  [[ ${1:-} == --yes ]] || { say "destroy удалит контейнеры, тома (все данные) и state. Подтверждение: lab.sh destroy --yes"; return 2; }
  compose down --volumes --remove-orphans 2>&1 | mask | tee -a "$LOG"
  rm -rf "$STATE"
  say "стек и state удалены"
}

case "${1:-}" in
  init) cmd_init ;;
  start) cmd_start ;;
  health) cmd_health ;;
  status) cmd_status ;;
  reset-raw) cmd_reset_raw "${2:-}" ;;
  dbt) shift; cmd_dbt "$@" ;;
  sql) shift; cmd_sql "$@" ;;
  stop) cmd_stop ;;
  restart) cmd_restart ;;
  destroy) cmd_destroy "${2:-}" ;;
  -h|--help) sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
  "") die "не задана команда; справка: lab.sh --help" ;;
  *) die "неизвестная команда: $1; справка: lab.sh --help" ;;
esac
