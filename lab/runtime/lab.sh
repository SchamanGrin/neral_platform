#!/usr/bin/env bash
# Команды платформенного runtime ВМ задания BI Lab (B2, neral_platform#9).
#
#   lab.sh init                 создать state вне git: .env со случайными секретами (0600), page-password, датасет seed 42
#   lab.sh start                docker compose up -d (идемпотентно: повторный up сохраняет данные в томах)
#   lab.sh health               дождаться готовности ClickHouse/Postgres/Airflow(scheduler)/BI/Caddy; состояние без секретов
#   lab.sh reset-raw --yes      ЯВНО восстановить исходный raw: уничтожаются только 7 raw-таблиц базы retail,
#                               рабочие таблицы/базы кандидата сохраняются; без --yes — только предупреждение (код 2)
#   lab.sh dbt -- <args>        запустить dbt в контейнере платформы (профиль /platform)
#   lab.sh sql "<SQL>"          выполнить SQL через HTTP ClickHouse от пользователя candidate (технический пример;
#                               одноразовый контейнер образа загрузчика, SQL по stdin, пароль только из env)
#   lab.sh bi-deploy <dir>       платформенный деплой решения BI из подготовленного каталога: api/ и frontend/src
#                               копируются по allowlist (без package.json/конфигов/symlink), frontend собирается
#                               OFFLINE в контейнере neral-lab/bi-builder (--network none, uid 10001, лимиты),
#                               успешный билд атомарно переключает API+frontend; ошибка — прежний результат работает
#   lab.sh status               состояние сервисов без секретов
#   lab.sh stop | restart       остановить / перезапустить стек (данные в томах сохраняются)
#   lab.sh destroy --yes        удалить контейнеры, тома и state — необратимо, только с --yes
#
# Правила: секреты не печатаются и не попадают в argv процессов ХОСТА (только --env-file и env
# контейнеров; внутри контейнеров пароли раскрываются из env, а не передаются аргументами).
# Точная граница внутри контейнеров: одноразовый платформенный airflow-init — `airflow users create -p`
# раскрывает пароль ui-пользователя в argv этого контейнера (CLI Airflow не принимает пароль иначе; init не
# исполняет кандидатский код). Пример sql исполняется в отдельном контейнере образа загрузчика (stdlib
# urllib): SQL — по stdin, пароль candidate — только из env, файлов в контейнерах не остаётся.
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
# образ offline-builder'а frontend BI — тот же тег, что BI_IMAGE в .env.example (рецепт build собирает --target builder)
BI_BUILDER_IMAGE=${LAB_BI_BUILDER_IMAGE:-$(sed -n 's/^BI_BUILDER_IMAGE=//p' "$HERE/.env.example")}
BI_UID=10001  # фиксированный uid пользователя bi в образах bi/bi-builder (Dockerfile); с ним согласованы права томов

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
# на *** (по фактическому значению, не по имени; значение — внутри single quotes). Не секреты (имена
# пользователей, роль) пропускаются — иначе маскировались бы обычные слова. Значения экранируются
# посимвольно и уходят sed'у скриптом через process substitution — в argv процессов хоста значений нет.
mask() {
  if [[ ! -f $SECRET_ENV ]]; then cat; return; fi
  sed -E -f <(awk '
    /^[A-Z_]+=\x27.+\x27$/ {
      k = substr($0, 1, index($0, "=") - 1)
      if (k ~ /(_USERNAME|_USER|_ROLE)$/ || k ~ /_IMAGE$/) next
      v = substr($0, index($0, "=") + 2, length($0) - index($0, "=") - 2); esc = ""
      for (i = 1; i <= length(v); i++) { c = substr(v, i, 1)
        if (c ~ /[][(){}.^$*+?|\\\/&]/) esc = esc "\\"
        esc = esc c }
      printf "%ss|%s|***|%s", (seen++ ? ";" : ""), esc, ""
    } END { print "" }' "$SECRET_ENV")
}

# Значения dotenv (compose --env-file) ИНТЕРПОЛИРУЮТСЯ: unquoted и double-quoted раскрывают $VAR и \${VAR};
# single-quoted — literal. secret.env хранит ВСЕ значения в single quotes (dotenv_q); поэтому bcrypt-хеш с
# '$' и случайные значения (в них может встретиться '$') доходят до compose без искажений. Читатели файла
# (compose, mask, grep пароля загрузчика для --env-file контейнера) учитывают кавычки:
#   - `docker run --env-file` (НЕ compose) не понимает кавычек — ему пароль передаётся из dotenv_value,
#     без кавычек, через process substitution (значения в argv хоста нет);
#   - mask() берёт значение внутри кавычек.
gen_secret() { python3 -c 'import secrets;print(secrets.token_urlsafe(24))'; }
# emit KEY <значение> — добавляет в $secrets строку `KEY='<значение>'` (printf -v без $(): переносы сохраняются).
# Апостроф в single-quoted значении dotenv не экранируется — отказ init (код 1), не случайная замена:
# значение bcrypt вернуло caddy, заменить его — неверный хеш. Генерируемые token_urlsafe и bcrypt-хеш
# апострофа не содержат. Отказ — ДО записи secret.env (строки собираются в переменную).
emit() {
  [[ $2 != *"'"* ]] || { printf 'ОШИБКА: значение содержит апостроф — не записывается в secret.env (ключ значения не печатается)\n' >&2; exit 1; }
  local v
  printf -v v "'%s'" "$2"
  secrets+="$1=$v"$'\n'
}
# значение dotenv-строки KEY='v' без кавычек (для читателей, которым нужен raw)
dotenv_value() { local l=$1; l=${l#*=}; l=${l#\'}; printf '%s' "${l%\'}"; }
# строка `KEY=<значение без кавычек>` для `docker run --env-file` (он кавычек не понимает); вызывается
# внутри process substitution — значение в argv процессов хоста не попадает
loader_env_value() { grep "^$1=" "$SECRET_ENV" | while IFS= read -r l; do printf '%s=%s\n' "$1" "$(dotenv_value "$l")"; done; }
write_atomic() { local f=$1; cat >"$f.tmp" && mv -f "$f.tmp" "$f"; }

# --- init ---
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
    local secrets=''
    emit POSTGRES_PASSWORD "$(gen_secret)"
    emit AIRFLOW_FERNET_KEY "$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
    emit AIRFLOW_WEBSERVER_SECRET_KEY "$(gen_secret)"
    secrets+="AIRFLOW_USERNAME=candidate"$'\n'
    emit AIRFLOW_PASSWORD "$(gen_secret)"
    secrets+="AIRFLOW_ROLE=${AIRFLOW_ROLE:-User}"$'\n'
    emit CLICKHOUSE_CANDIDATE_PASSWORD "$(gen_secret)"
    emit CLICKHOUSE_LOADER_PASSWORD "$(gen_secret)"
    secrets+="LAB_BASIC_AUTH_USER=candidate"$'\n'
    # bcrypt-хеш содержит '$' — в single quotes compose хранит его literal
    emit LAB_BASIC_AUTH_HASH "$basic_hash"
    {
      printf '# Секреты платформенного runtime. Сгенерировано lab.sh init; вне git; не печатать.\n'
      printf '# Значения в single quotes — literal: compose --env-file интерполирует $VAR только в unquoted/double-quoted.\n'
      printf '%s' "$secrets"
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
# сервисы с healthcheck, готовность которых ждёт lab.sh health (без них runtime частично сломан)
HEALTH_SERVICES=(clickhouse postgres airflow-webserver airflow-scheduler bi caddy)
cmd_health() {
  need_state
  local i svc
  for i in $(seq 1 60); do
    local ok=1
    for svc in "${HEALTH_SERVICES[@]}"; do
      [[ $(health_of "$svc") == healthy ]] || { ok=0; break; }
    done
    if ((ok)); then say "healthy: ${HEALTH_SERVICES[*]}"; log "health: ok"; return 0; fi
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
  # хоста его нет). `docker run --env-file` не понимает кавычек — значение берётся без quotes (dotenv_value).
  # DSN загрузчик собирает сам внутри контейнера из env; при отказе traceback не печатается (в нём может
  # быть DSN) — только последние строки вывода через mask.
  local rc=0
  docker run --rm -i --network "neral-lab_default" \
    --env-file <(loader_env_value CLICKHOUSE_LOADER_PASSWORD) \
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
  # SQL — по stdin в одноразовый контейнер образа загрузчика; там images/loader_entry.py (режим sql, stdlib
  # urllib) шлёт один POST к HTTP-интерфейсу ClickHouse от candidate: пароль — только из env контейнера,
  # в header'ах запроса, не в URL и не в argv. Контейнер ничего не пишет на диск и удаляется (--rm),
  # в контейнере ClickHouse файлов не остаётся; параллельные вызовы не смешиваются (у каждого свой stdin).
  # Контейнеру — только пароль candidate, не lab_loader; на хосте ни SQL, ни пароля в argv нет.
  printf '%s' "$1" | docker run --rm -i --network "neral-lab_default" \
    --env-file <(loader_env_value CLICKHOUSE_CANDIDATE_PASSWORD) \
    -e CLICKHOUSE_HOST=clickhouse "$LOADER_IMAGE" sql \
    2>&1 | mask | tee -a "$LOG"
}

# --- bi-deploy: платформенный деплой решения BI (offline builder, allowlist) ---
# Подготовленный каталог решения (вне git, его собирает lab-ctl из репозитория задания — C1/C3, здесь только путь).
# Из него в state/bi/releases/<ts> копируются ТОЛЬКО разрешённые обычные файлы:
#   api/main.py, api/**/*.py (не считая __pycache__), frontend/src/**, frontend/index.html, frontend/public/**
# Всё остальное (package.json, vite/tsconfig, Dockerfile, tests, .env, symlink, fifo/socket, dirs like node_modules)
# — отказ: деплой не начинается, прежний результат не тронут. Хост ничего из решения не исполняет.
BI_API_FILES=(main.py)
bi_allowed_rel() {  # $1 — путь относительно корня решения (без ./); stdout — причина отказа, код 1 — отказ
  local rel=$1
  case $rel in
    api/*.py | frontend/index.html) ;;
    frontend/src/* | frontend/src/*/* | frontend/src/*/*/* | frontend/src/*/*/*/* | frontend/src/*/*/*/*/*)
      # в src — только исходники и ассеты, которые понимают tsc/vite; никаких package.json/конфигов/скриптов
      case $rel in
        *.ts | *.tsx | *.css | *.json | *.svg | *.png | *.jpg | *.webp | *.woff | *.woff2 | *.txt | *.md) ;;
        *) printf "не allowlist-расширение: %s\n" "$rel"; return 1 ;;
      esac ;;
    frontend/public/* | frontend/public/*/* | frontend/public/*/*/* | frontend/public/*/*/*/* | frontend/public/*/*/*/*/*) ;;
    *) printf "не в allowlist: %s\n" "$rel"; return 1 ;;
  esac
  case $rel in *node_modules* | *__pycache__* | */.env | */.env.* | */.git/* | */package.json | */Dockerfile* \
    | */vite.config.* | */tsconfig* | */.npmrc | */.gitignore)
    printf "запрещённый путь: %s\n" "$rel"; return 1 ;;
  esac
  return 0
}
cmd_bi_deploy() {
  need_state
  local src=${1:-}
  [[ -n $src ]] || die "укажите каталог решения, например: lab.sh bi-deploy /srv/task/solution-bi"
  [[ -d $src ]] || die "нет каталога решения: $src"
  src=$(cd "$src" && pwd -P)
  [[ -f $src/api/main.py ]] || die "в решении нет api/main.py — деплой не начинается"
  # 1. проверка allowlist по ВСЕМУ дереву: любой посторонний файл — отказ ДО копирования (ничего не трогаем)
  local rel files=() bad=0
  while IFS= read -r -d '' f; do
    rel=${f#"$src"/}
    if [[ -L $f || ! -f $f ]]; then
      if [[ -d $f ]]; then continue; fi
      say "отказ: не обычный файл: $rel"; bad=1; continue
    fi
    if ! bi_allowed_rel "$rel" >/dev/null; then
      if [[ $rel == api/* || $rel == frontend/* ]]; then say "отказ: $rel — вне allowlist"; bad=1
      else say "отказ: лишний файл вне api/ и frontend/: $rel"; bad=1; fi
    fi
  done < <(find "$src" -mindepth 1 -print0)
  ((bad == 0)) || die "решение не прошло allowlist — прежний результат не тронут"
  files=(api/main.py)
  while IFS= read -r -d '' f; do files+=("${f#"$src"/}"); done < <(find "$src/api" "$src/frontend" -type f -print0 | sort -z)
  # 2. копирование по allowlist в новый release (0600/0700 — чтение только владельцем state)
  local ts release
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  release=$STATE/bi/releases/$ts
  mkdir -p "$release" "$STATE/bi/keep" && chmod 700 "$STATE/bi" "$STATE/bi/releases" "$release"
  for rel in "${files[@]}"; do
    mkdir -p "$release/$(dirname "$rel")" && cp -- "$src/$rel" "$release/$rel" && chmod 600 "$release/$rel"
  done
  log "bi-deploy: allowlist ok, release $ts (${#files[@]} файлов)"
  # 3. offline-сборка frontend: одноразовый контейнер builder'а, БЕЗ сети, от фиксированного uid, с лимитами;
  #    исходники — read-only, результат — в staging-каталог тома bi-outputs (writable builder'у). Хост не исполняет
  #    ничего из решения. Прямые платформенные команды (tsc, vite build) — внутри build.sh образа; npm не запускается.
  local stage="deploy-$ts" rc=0
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 1g --memory-swap 1g --pids-limit 128 --cpus 1 \
    -v "$release/frontend:/work:ro" -v "neral-lab_bi-outputs:/outputs" \
    -e OUT_DIR="/outputs/$stage/static" "$BI_BUILDER_IMAGE" 2>&1 | mask | tee -a "$LOG" || rc=${PIPESTATUS[0]}
  ((rc == 0)) || { log "bi-deploy: builder failed rc=$rc ($ts)"; die "сборка frontend не удалась (код $rc) — прежний результат продолжает работать; вывод выше"; }
  # 4. сборка снимка решения: api/ (read-only копия с хоста) + static/ (из staging) → next/ в томе bi-solution.
  #    Копирует одноразовый контейнер образа builder'а (sh + cp + test, uid 10001): docker cp в именованный том
  #    не умеет, хост в том не пишет и ничего из решения не исполняет. Результат builder'а проверяется здесь же:
  #    нет index.html или assets/*.js (пустой/сломанный билд) — отказ, прежний результат продолжает работать.
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 256m --pids-limit 32 --entrypoint sh \
    -v "$release/api:/src-api:ro" -v "neral-lab_bi-outputs:/outputs:ro" -v "neral-lab_bi-solution:/solution" \
    "$BI_BUILDER_IMAGE" -c "set -eu; test -s /outputs/$stage/static/index.html; ls /outputs/$stage/static/assets/*.js >/dev/null; \
      rm -rf /solution/next; mkdir -p /solution/next; cp -R /src-api /solution/next/api; \
      cp -R /outputs/$stage/static /solution/next/static; chmod -R u=rwX,go=rX /solution/next" \
    2>&1 | mask | tee -a "$LOG" || rc=${PIPESTATUS[0]}
  ((rc == 0)) || { log "bi-deploy: snapshot failed rc=$rc ($ts)"; die "не удалось собрать снимок решения (код $rc) — прежний результат продолжает работать"; }
  # 5. переключение: previous ← current (если был), current ← next. Rename внутри одного тома атомарен;
  #    если current нет (первый деплой) — просто переименовываем next.
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 128m --pids-limit 16 --entrypoint sh \
    -v "neral-lab_bi-solution:/solution" "$BI_BUILDER_IMAGE" -c "set -eu; cd /solution; \
      if [ -d current ]; then rm -rf previous; mv current previous; fi; mv next current; ls current" \
    2>&1 | mask | tee -a "$LOG" || rc=${PIPESTATUS[0]}
  ((rc == 0)) || { log "bi-deploy: switch failed rc=$rc ($ts)"; die "переключение не удалось (код $rc) — прежний результат продолжает работать"; }
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 128m --pids-limit 16 --entrypoint sh -v "neral-lab_bi-outputs:/outputs" "$BI_BUILDER_IMAGE" \
    -c "rm -rf /outputs/$stage" >/dev/null 2>&1 || true
  # 6. рестарт только bi и ожидание готовности; неготовность → откат на previous и повторный рестарт
  compose up -d --no-deps --force-recreate bi 2>&1 | mask | tee -a "$LOG" || rc=$?
  ((rc == 0)) || { bi_rollback "$ts" || true; die "bi не перезапущен (код $rc) — прежний результат восстановлен"; }
  if ! bi_wait_healthy; then
    bi_rollback "$ts" || true  # rc отката не должен глушить диагностическое сообщение ниже (set -e)
    die "новая версия BI не стала healthy за отведённое время — прежний результат восстановлен (см. выше, healthy после отката может не успеть)"
  fi
  log "bi-deploy: ok $ts"
  say "BI: решение задеплоено ($ts): api + frontend переключены, сервис healthy"
}
bi_wait_healthy() {
  local i
  for i in $(seq 1 24); do
    [[ $(health_of bi) == healthy ]] && return 0
    sleep 5
  done
  return 1
}
bi_rollback() {  # $1 — метка неудачного release: previous → current, bi перезапускается, результат ждём
  local rc=0
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 128m --pids-limit 16 --entrypoint sh \
    -v "neral-lab_bi-solution:/solution" "$BI_BUILDER_IMAGE" -c "set -eu; cd /solution; \
      if [ -d previous ]; then rm -rf failed; mv current failed; mv previous current; fi; ls" \
    2>&1 | mask | tee -a "$LOG" || rc=$?
  ((rc == 0)) || { log "bi-deploy: ROLLBACK FAILED rc=$rc ($1)"; say "ОШИБКА: откат не выполнен (код $rc) — проверьте состояние bi"; return 1; }
  compose up -d --no-deps --force-recreate bi >/dev/null 2>&1 || true
  bi_wait_healthy || { log "bi-deploy: rollback bi unhealthy ($1)"; say "ВНИМАНИЕ: BI после отката не healthy"; return 1; }
  log "bi-deploy: rollback ok ($1)"
  say "BI: откат на прежний результат выполнен, сервис healthy"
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
  bi-deploy) cmd_bi_deploy "${2:-}" ;;
  stop) cmd_stop ;;
  restart) cmd_restart ;;
  destroy) cmd_destroy "${2:-}" ;;
  -h|--help) sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
  "") die "не задана команда; справка: lab.sh --help" ;;
  *) die "неизвестная команда: $1; справка: lab.sh --help" ;;
esac
