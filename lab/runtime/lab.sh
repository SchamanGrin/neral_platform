#!/usr/bin/env bash
# Команды платформенного runtime ВМ задания BI Lab (B2, neral_platform#9).
#
#   lab.sh init                 создать state вне git: .env со случайными секретами (0600), page-password, датасет seed 42
#   lab.sh start                docker compose up -d (идемпотентно: повторный up сохраняет данные в томах)
#   lab.sh health               дождаться готовности ClickHouse/Postgres/Airflow(scheduler)/BI/Caddy; состояние без секретов
#   lab.sh reset-raw --yes      ЯВНО восстановить исходный raw: уничтожаются только raw-таблицы базы выбранного
#                               набора, рабочие таблицы/базы кандидата сохраняются; без --yes — предупреждение (код 2).
#                               --case larch_valley — raw demo-сценария Larch Valley (база larch_valley, набор
#                               state/dataset-larch-valley, lab/docs/larch-dataset.md); по умолчанию retail_small
#   lab.sh dbt -- <args>        запустить dbt в контейнере платформы (профиль /platform)
#   lab.sh sql "<SQL>"          выполнить SQL через HTTP ClickHouse от пользователя candidate (технический пример;
#                               одноразовый контейнер образа загрузчика, SQL по stdin, пароль только из env)
#   lab.sh bi-deploy <dir>       платформенный деплой решения BI из подготовленного каталога: api/ и frontend/src
#                               копируются по allowlist (без package.json/конфигов/symlink), frontend собирается
#                               OFFLINE в контейнере neral-lab/bi-builder (--network none, uid 10001, лимиты),
#                               успешный билд атомарно переключает API+frontend; ошибка — прежний результат работает
#   lab.sh render-page --task <файл> --gitea-state <state.json> --gitea-url <url> [--deploy-status <файл>]
#                               собрать статическую страницу задания (state/page/index.html): только реквизиты
#                               кандидата из allowlist; страницу отдаёт Caddy (:8080) под basic-auth
#   lab.sh status               состояние сервисов без секретов
#   lab.sh stop | restart       остановить / перезапустить стек (данные в томах сохраняются)
#   lab.sh destroy --yes        удалить контейнеры, тома и state — необратимо, только с --yes
#
# Локальный прогон (рецепт — local-run.md): LAB_STATE вне git, уникальный LAB_COMPOSE_PROJECT,
# свободные loopback-порты LAB_HTTP_PORT/LAB_AIRFLOW_RESERVE_PORT; AIRFLOW_BASE_URL должен указывать
# на тот же origin, с которого открывается страница (для браузера в сети compose — http://caddy:8080/airflow).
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

# project compose задаёт имена контейнеров/томов/сети; локальный прогон рядом с чужими стеками
# выбирает свой project (LAB_COMPOSE_PROJECT), чтобы down/up не задели чужие ресурсы. Default
# совпадает с top-level name в compose.yml.
PROJECT=${LAB_COMPOSE_PROJECT:-neral-lab}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
STATE=${LAB_STATE:-"$HERE/state"}
BASE_ENV=$STATE/base.env
SECRET_ENV=$STATE/secret.env
DATASET_DIR=$STATE/dataset
DATASET_DIR_LARCH=$STATE/dataset-larch-valley
# каталог статической страницы задания (FR-12): его создаёт init, заполняет render-page, compose
# монтирует read-only в Caddy как /srv/page. Экспорт, а не запись в base.env: путь зависит от LAB_STATE;
# compose default (./state/page) верен только для штатного state relative project directory.
export LAB_PAGE_DIR=${LAB_PAGE_DIR:-$STATE/page}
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

# 7 raw-таблиц контракта retail_small (единый источник — lab/gen/schema.py; здесь только для предупреждения)
RAW_TABLES="raw_customer raw_product raw_order raw_order_item raw_payment raw_refund raw_ad_spend"

# --- выбор набора raw: retail_small (по умолчанию) или larch_valley (#37) ---
# Набор выбирается явно при reset-raw; загрузчик один и тот же (lab/gen/loader.py), контракт
# raw (таблицы, типы, DDL) берётся из manifest набора: lab/gen/schema.py или lab/gen/larch_valley.py.
# База и каталог подготовленного набора у наборов разные, чтобы raw одного не затирал другой.
RAW_CASE_DEFAULT=retail_small
raw_case_dataset() {
  case $1 in
    retail_small) printf '%s' "$DATASET_DIR" ;;
    larch_valley) printf '%s' "$DATASET_DIR_LARCH" ;;
    *) die "неизвестный набор: $1 (ожидается retail_small или larch_valley)" ;;
  esac
}
raw_case_db() {
  case $1 in
    retail_small) printf '%s' retail ;;
    larch_valley) printf '%s' larch_valley ;;
    *) die "неизвестный набор: $1 (ожидается retail_small или larch_valley)" ;;
  esac
}
# имена таблиц набора для предупреждения: retail — константа выше; larch_valley — из manifest
# набора (единственный источник имён — lab/gen/larch_valley.py). Нет manifest — подсказка.
raw_case_tables() {
  if [[ $1 == retail_small ]]; then printf '%s' "$RAW_TABLES"; return 0; fi
  local names
  names=$(python3 -c 'import json, sys
print(" ".join(json.load(open(sys.argv[1], encoding="utf-8")).get("tables", {})))' \
    "$(raw_case_dataset "$1")/manifest.json" 2>/dev/null) || names=''
  printf '%s' "${names:-имена таблиц — в manifest.json набора}"
}

say() { printf '%s\n' "$*"; }
log() { [[ -d $STATE ]] && printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >>"$LOG"; }
die() { printf 'ОШИБКА: %s\n' "$*" >&2; log "error: $*"; exit 1; }
# имя project задаёт и имя сети (${PROJECT}_default) для одноразовых контейнеров загрузчика/sql;
# compose нормализует project name — требуем уже нормализованную форму, чтобы сеть не разошлась.
[[ $PROJECT =~ ^[a-z0-9][a-z0-9_-]*$ ]] \
  || die "LAB_COMPOSE_PROJECT должен начинаться с буквы/цифры и содержать только a-z, 0-9, - и _: $PROJECT"

compose() {
  docker compose -p "$PROJECT" --project-directory "$HERE" --env-file "$BASE_ENV" --env-file "$SECRET_ENV" -f "$HERE/compose.yml" "$@"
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

# --- dataset: права чтения для непривилегированного загрузчика ---
# Синтетический набор создаётся под umask 077 (каталог 0700, файлы 0600), а читает его загрузчик в
# контейнере от ДРУГОГО непривилегированного uid (Dockerfile.loader: `USER loader`). Живой прогон run5
# падал именно на этом: `PermissionError: /dataset/manifest.json`. Набор — платформенный (генератор seed
# 42), секретов в нём нет, поэтому каталоги набора делаются 0755, файлы 0644. Родитель state остаётся
# 0700: секреты не публикуются, bind монтирует только $DATASET_DIR как /dataset (родителя загрузчик не
# видит). chmod -R по state не делается — права меняются только внутри набора. find вызывается без -L:
# симлинки не разворачиваются, цель ссылки прав не получает и за пределы набора нормализация не выходит.
normalize_dataset_modes() {  # $1 — каталог набора (по умолчанию state/dataset)
  local dir="$DATASET_DIR"
  [[ $# -eq 0 ]] || dir=$1
  [[ -d $dir ]] || return 0
  find "$dir" -type d -exec chmod 755 {} + \
    && find "$dir" -type f -exec chmod 644 {} + \
    || die "не удалось выставить права чтения набора $dir (нужен владелец state)"
}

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
  # каталог страницы задания (содержимое пишет render-page после создания задания в Gitea); 0700 —
  # в контейнер Caddy он уходит bind'ом read-only, а Caddy в образе работает от root и читает каталог
  mkdir -p "$LAB_PAGE_DIR" && chmod 700 "$LAB_PAGE_DIR"
  # фиксированный исходный набор (seed 42) — детерминированно, в state, вне git
  if [[ ! -f $DATASET_DIR/manifest.json ]]; then
    mkdir -p "$DATASET_DIR"
    (cd "$GEN" && python3 generator.py --seed 42 --out "$DATASET_DIR") | sed 's/^/  /'
    say "датасет seed 42 сгенерирован в $DATASET_DIR"
  else
    say "датасет уже есть: $DATASET_DIR (seed 42)"
  fi
  normalize_dataset_modes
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
  local case_name=$RAW_CASE_DEFAULT confirmed=0 arg dataset db hint
  while [[ $# -gt 0 ]]; do
    arg=$1
    case $arg in
      --yes) confirmed=1 ;;
      --case) shift; case_name=${1:-} ;;
      --case=*) case_name=${arg#--case=} ;;
      *) die "reset-raw: неизвестный аргумент $arg (ожидается --yes и/или --case <набор>)" ;;
    esac
    shift
  done
  dataset=$(raw_case_dataset "$case_name") || exit 1
  db=$(raw_case_db "$case_name")
  if ((!confirmed)); then
    say "ВНИМАНИЕ: восстановление исходного набора ПОЛНОСТЬЮ ЗАМЕНЯЕТ raw-таблицы базы $db (набор $case_name):"
    say "  $(raw_case_tables "$case_name")"
    say "Рабочие таблицы и базы кандидата не затрагиваются. Подтверждение: lab.sh reset-raw --yes --case $case_name"
    log "reset-raw: предупреждение показано, загрузка не запущена"
    return 2
  fi
  hint="lab.sh init"
  [[ $case_name == retail_small ]] || hint="подготовьте набор командой из lab/docs/larch-dataset.md"
  [[ -f $dataset/manifest.json ]] || die "нет датасета в $dataset — $hint"
  # state, созданный до исправления (или копией), уже содержит набор 0700/0600 — права чинятся здесь,
  # перед загрузкой; набор при этом не перегенерируется
  normalize_dataset_modes "$dataset"
  [[ $(health_of clickhouse) == healthy ]] || die "ClickHouse не healthy — выполните lab.sh start && lab.sh health"
  # Контейнеру загрузчика — ТОЛЬКО пароль lab_loader (однострочный файл на лету из secret.env; в argv
  # хоста его нет). `docker run --env-file` не понимает кавычек — значение берётся без quotes (dotenv_value).
  # DSN загрузчик собирает сам внутри контейнера из env; при отказе traceback не печатается (в нём может
  # быть DSN) — только последние строки вывода через mask.
  local rc=0
  docker run --rm -i --network "${PROJECT}_default" \
    --env-file <(loader_env_value CLICKHOUSE_LOADER_PASSWORD) \
    -e CLICKHOUSE_HOST=clickhouse -e CLICKHOUSE_DB="$db" -e CLICKHOUSE_USER=lab_loader \
    -v "$dataset:/dataset:ro" "$LOADER_IMAGE" \
    >"$STATE/reset-raw.out" 2>&1 || rc=$?
  mask <"$STATE/reset-raw.out" | tail -n 40 | tee -a "$LOG"
  if ((rc == 0)); then
    log "reset-raw: ok (набор $case_name)"
  else
    log "reset-raw: failed rc=$rc (набор $case_name)"
    die "загрузка raw не удалась (код $rc), вывод выше"
  fi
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
  printf '%s' "$1" | docker run --rm -i --network "${PROJECT}_default" \
    --env-file <(loader_env_value CLICKHOUSE_CANDIDATE_PASSWORD) \
    -e CLICKHOUSE_HOST=clickhouse "$LOADER_IMAGE" sql \
    2>&1 | mask | tee -a "$LOG"
}

# --- bi-deploy: платформенный деплой решения BI (offline builder, allowlist) ---
# Подготовленный каталог решения (вне git, его собирает lab-ctl из репозитория задания — C1/C3, здесь только путь).
# Из него в state/bi/releases/<ts> копируются ТОЛЬКО разрешённые обычные файлы:
#   api/main.py, api/**/*.py (не считая __pycache__), frontend/src/**, frontend/index.html, frontend/public/**
# Всё остальное (package.json, vite/tsconfig, Dockerfile, tests, .env, symlink (в т.ч. на каталог и в корне),
# fifo/socket, dirs like node_modules) — отказ ДО docker: деплой не начинается, прежний результат не тронут.
# Хост ничего из решения не исполняет. Права (согласованы с uid 10001 = bi в образах):
#   state/ и state/bi/ — 0700 владельца хоста: в контейнеры исходники попадают НЕ bind'ом из state (хост-путь
#   0700 для uid 10001 непроходим), а tar-потоком через stdin одноразового контейнера (хост читает свою копию,
#   контейнер-uid 10001 распаковывает в свой рабочий каталог). Том bi-solution runtime читает :ro;
#   bi-outputs — staging builder'а. Свежие именованные тома принадлежат root:root, поэтому перед первым
#   использованием одноразовый КОНТРОЛИРУЕМЫЙ платформенный контейнер (--user 0, ТОЛЬКО sh mkdir/chmod/chown,
#   без монтирования решения и без запуска кода) отдаёт корни томов uid 10001. Это узкая доверенная операция
#   подготовки storage, единственное место деплоя с root в контейнере. Единственная добавленная capability —
#   CAP_CHOWN (--cap-drop ALL --cap-add CHOWN): uid 0 без caps не может chown. Права корня (755) выставляются
#   ДО chown и только пока корень принадлежит root: после chown uid 0 не владелец, и chmod потребовал бы
#   CAP_FOWNER (в т.ч. на каждом повторном деплое, когда том уже uid 10001). Идемпотентно.
# Layout тома bi-solution (согласован с compose: BI_SOLUTION_DIR=/solution/current, BI_STATIC_DIR=.../static):
#   current/{api,static} — работающий снимок; previous/ — прошлый (для отката); failed/ — неудачный (диагностика).
#   current нет → runtime отвечает нейтральным примером платформы (легитимный fallback до первого деплоя и
#   после отказа первого деплоя).
# Одновременные деплои исключены flock'ом на state/bi/.lock (второй ждёт или отказывает, не смешиваясь).
# Источник тома bi для `docker run -v` — ровно то, что смонтирует compose к bi (схема `compose config --format
# json`): named volume → services.bi.volumes[].type=volume, source=логическое имя (bi-solution), а фактическое
# имя (<project>_<name>) — в top-level volumes["bi-solution"].name; bind (LAB_BI_* в base.env) → type=bind,
# source=путь хоста. Монтировать логическое имя значило бы создать ДРУГОЙ том (bi-solution без neral-lab_),
# а runtime видел бы пустоту. Не определено — код 1, deploys отказывает, не хардкод.
bi_vol() {  # $1 — точка монтирования в контейнере bi (/solution, /outputs); stdout — источник; код 1 — не определён
  docker compose -p "$PROJECT" --project-directory "$HERE" --env-file "$BASE_ENV" --env-file "$SECRET_ENV" -f "$HERE/compose.yml" \
    config --format json 2>/dev/null | python3 -c 'import json, sys
c = json.load(sys.stdin)
t = sys.argv[1]
for v in c["services"]["bi"]["volumes"]:
    if v.get("target") != t:
        continue
    kind = v.get("type")
    src = v.get("source")
    if kind == "volume":
        name = c.get("volumes", {}).get(src, {}).get("name")
        if not name:
            sys.exit("compose: у named volume %r нет фактического имени (volumes.<source>.name)" % (src,))
        print(name)
    elif kind == "bind":
        print(src)
    else:
        sys.exit("compose: неизвестный тип монтирования bi %s: %r" % (t, kind))
    break
else:
    sys.exit("compose: у bi нет монтирования %s" % t)' "$1"
}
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
    frontend/public/* | frontend/public/*/* | frontend/public/*/*/* | frontend/public/*/*/*/* | frontend/public/*/*/*/*/*)
      case $rel in
        *.ico | *.svg | *.png | *.jpg | *.webp | *.woff | *.woff2 | *.txt | *.html | *.webmanifest | *.json) ;;
        *) printf "не allowlist-расширение: %s\n" "$rel"; return 1 ;;
      esac ;;
    *) printf "не в allowlist: %s\n" "$rel"; return 1 ;;
  esac
  case $rel in *node_modules* | *__pycache__* | */.env | */.env.* | */.git/* | */package.json | */Dockerfile* \
    | */vite.config.* | */tsconfig* | */.npmrc | */.gitignore)
    printf "запрещённый путь: %s\n" "$rel"; return 1 ;;
  esac
  return 0
}
# копирование ОДНОГО обычного файла в release с проверкой до и после: источник — regular file, не symlink
# (find -P не следует symlink, но файл могли подменить между обходом и копированием); копия — regular file.
bi_copy_file() {  # $1 — корень решения, $2 — rel, $3 — release; код 1 — отказ (причина в stdout)
  local src_f=$1/$2 dst=$3/$2
  if [[ -L $src_f || ! -f $src_f ]]; then printf "отказ: не обычный файл (изменён во время деплоя): %s\n" "$2"; return 1; fi
  mkdir -p "${dst%/*}" && cp -- "$src_f" "$dst" || { printf "отказ: не скопировать: %s\n" "$2"; return 1; }
  if [[ -L $dst || ! -f $dst ]]; then printf "отказ: копия не обычный файл: %s\n" "$2"; return 1; fi
  chmod 644 "$dst"
}
cmd_bi_deploy() {
  need_state
  local src=${1:-}
  [[ -n $src ]] || die "укажите каталог решения, например: lab.sh bi-deploy /srv/task/solution-bi"
  [[ -d $src && ! -L $src ]] || die "нет каталога решения (или это symlink): $src"
  src=$(cd "$src" && pwd -P)
  [[ -f $src/api/main.py && ! -L $src/api/main.py ]] || die "в решении нет api/main.py (обычного файла) — деплой не начинается"
  mkdir -p "$STATE/bi" && chmod 700 "$STATE" "$STATE/bi"
  # источники томов из compose (те же, что увидит runtime); пустой ответ — отказ, не хардкод
  local vol_solution vol_outputs
  vol_solution=$(bi_vol /solution) || vol_solution=
  vol_outputs=$(bi_vol /outputs) || vol_outputs=
  [[ -n $vol_solution && -n $vol_outputs && $vol_solution != "$vol_outputs" ]] \
    || die "не удалось определить тома bi в compose (bi-solution/bi-outputs): docker compose config"
  # 0. lock: одновременные деплои не смешиваются (flock ждёт; lock-файл пустой, вне git)
  exec 9<>"$STATE/bi/.lock"
  flock -w 60 9 || die "другой bi-deploy выполняется (lock занят более 60 с)"
  # 1. проверка allowlist по ВСЕМУ дереву (find -P: symlink не разрешается): любой посторонний файл/ссылка —
  #    отказ ДО копирования (ничего не трогаем). Symlink отклоняется ДО ветки каталогов — symlink на каталог
  #    не является каталогом дерева.
  local rel files=() bad=0
  while IFS= read -r -d '' f; do
    rel=${f#"$src"/}
    if [[ -L $f ]]; then say "отказ: symlink не разрешён: $rel"; bad=1; continue; fi
    if [[ -d $f ]]; then continue; fi
    if [[ ! -f $f ]]; then say "отказ: не обычный файл: $rel"; bad=1; continue; fi
    if ! bi_allowed_rel "$rel" >/dev/null; then
      if [[ $rel == api/* || $rel == frontend/* ]]; then say "отказ: $rel — вне allowlist"; bad=1
      else say "отказ: лишний файл вне api/ и frontend/: $rel"; bad=1; fi
    fi
  done < <(find "$src" -mindepth 1 -print0)
  ((bad == 0)) || die "решение не прошло allowlist — прежний результат не тронут"
  files=(api/main.py)
  while IFS= read -r -d '' f; do files+=("${f#"$src"/}"); done < <(find "$src/api" "$src/frontend" -type f -print0 | sort -z)
  # 2. копирование по allowlist в новый release: ОДНА процедура с повторной проверкой каждого файла; release
  #    остаётся в state (0700/0644 внутри — для контейнеров он уходит tar'ом через stdin, см. выше)
  local ts release
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  release=$STATE/bi/releases/$ts.$$
  mkdir -p "$release" && chmod 700 "$STATE/bi" "$STATE/bi/releases" "$release"
  for rel in "${files[@]}"; do
    bi_copy_file "$src" "$rel" "$release" || bad=1
  done
  if ((bad)); then rm -rf "$release"; die "решение изменилось во время копирования — release удалён, прежний результат не тронут"; fi
  log "bi-deploy: allowlist ok, release $ts (${#files[@]} файлов)"
  # 3. подготовка storage: корни томов bi-outputs/bi-solution → uid 10001 (свежие тома root:root; именованные
  #    и bind LAB_BI_*). Доверенный контейнер платформенного образа, --user 0, ТОЛЬКО sh с mkdir/chmod/chown,
  #    решение не смонтировано, код не исполняется. Единственная capability preparer'а — CHOWN (uid 0 без caps
  #    не может chown); chmod 755 — ДО chown и только для root-владельца (после chown нужен был бы CAP_FOWNER).
  #    Идемпотентно: на повторном деплое том уже uid 10001 — только chown.
  local rc=0
  docker run --rm -i --network none --user 0:0 --cap-drop ALL --cap-add CHOWN --security-opt no-new-privileges \
    --memory 128m --pids-limit 16 --entrypoint sh \
    -v "$vol_outputs:/outputs" -v "$vol_solution:/solution" "$BI_BUILDER_IMAGE" -c \
    'set -eu; for d in /outputs /solution; do mkdir -p "$d"; if [ "$(stat -c %u "$d")" = 0 ]; then chmod 755 "$d"; fi; chown 10001:10001 "$d"; done' \
    2>&1 | mask | tee -a "$LOG" || rc=${PIPESTATUS[0]}
  ((rc == 0)) || { log "bi-deploy: storage prepare failed rc=$rc ($ts)"; die "подготовка томов BI не удалась (код $rc) — прежний результат продолжает работать"; }
  # 4. offline-сборка frontend: одноразовый контейнер builder'а, БЕЗ сети, uid 10001, лимиты. Исходники —
  #    tar-потоком через stdin (хост читает свою копию 0700; контейнер распаковывает в /work/src-ro — рабочий
  #    каталог bi в образе, не tmpfs решения) и уходят в build.sh образа: cp в /work + symlink node_modules,
  #    tsc + vite прямыми путями. Результат — staging-каталог тома bi-outputs (writable uid 10001).
  #    Хост не исполняет ничего из решения; npm не запускается.
  local stage="deploy-$ts.$$"
  tar -C "$release/frontend" -cf - . | docker run --rm -i --network none --user "$BI_UID:$BI_UID" --cap-drop ALL \
    --security-opt no-new-privileges --memory 1g --memory-swap 1g --pids-limit 128 --cpus 1 --entrypoint sh \
    -v "$vol_outputs:/outputs" "$BI_BUILDER_IMAGE" -c \
    "set -eu; mkdir -p /work/src-ro; tar -xf - -C /work/src-ro; exec /platform/build.sh /work/src-ro /outputs/$stage/static" \
    2>&1 | mask | tee -a "$LOG" || rc=${PIPESTATUS[1]}
  ((rc == 0)) || { log "bi-deploy: builder failed rc=$rc ($ts)"; die "сборка frontend не удалась (код $rc) — прежний результат продолжает работать; вывод выше"; }
  # 5. сборка снимка решения: api/ (tar через stdin из release) + static/ (из staging) → next/ в томе bi-solution.
  #    Копирует одноразовый контейнер образа builder'а (uid 10001, sh + tar + cp + test): результат builder'а
  #    проверяется здесь же: нет index.html или assets/*.js (пустой/сломанный билд) — отказ, прежний результат
  #    продолжает работать. Файлы a+rX: runtime (тот же uid) читает :ro.
  tar -C "$release/api" -cf - . | docker run --rm -i --network none --user "$BI_UID:$BI_UID" --cap-drop ALL \
    --security-opt no-new-privileges --memory 256m --pids-limit 32 --entrypoint sh \
    -v "$vol_outputs:/outputs:ro" -v "$vol_solution:/solution" "$BI_BUILDER_IMAGE" -c \
    "set -eu; test -s /outputs/$stage/static/index.html; ls /outputs/$stage/static/assets/*.js >/dev/null; \
      rm -rf /solution/next; mkdir -p /solution/next/api; tar -xf - -C /solution/next/api; \
      cp -R /outputs/$stage/static /solution/next/static; chmod -R u=rwX,go=rX /solution/next" \
    2>&1 | mask | tee -a "$LOG" || rc=${PIPESTATUS[1]}
  ((rc == 0)) || { log "bi-deploy: snapshot failed rc=$rc ($ts)"; die "не удалось собрать снимок решения (код $rc) — прежний результат продолжает работать"; }
  # 6. переключение: previous ← current (если был), current ← next. Rename внутри одного тома атомарен;
  #    если current нет (первый деплой) — просто переименовываем next.
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 128m --pids-limit 16 --entrypoint sh \
    -v "$vol_solution:/solution" "$BI_BUILDER_IMAGE" -c "set -eu; cd /solution; \
      if [ -d current ]; then rm -rf previous; mv current previous; fi; rm -rf failed; mv next current; ls current" \
    2>&1 | mask | tee -a "$LOG" || rc=${PIPESTATUS[0]}
  ((rc == 0)) || { log "bi-deploy: switch failed rc=$rc ($ts)"; die "переключение не удалось (код $rc) — прежний результат продолжает работать"; }
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 128m --pids-limit 16 --entrypoint sh -v "$vol_outputs:/outputs" "$BI_BUILDER_IMAGE" \
    -c "rm -rf /outputs/$stage" >/dev/null 2>&1 || true
  # 7. рестарт только bi и ожидание готовности; неготовность → откат (previous → current, иначе — снятие failed
  #    current, чтобы включился нейтральный пример) и повторный рестарт с точным результатом
  compose up -d --no-deps --force-recreate bi 2>&1 | mask | tee -a "$LOG" || rc=$?
  if ((rc != 0)); then
    bi_rollback "$ts" && rr=0 || rr=$?
    die "bi не перезапущен (код $rc); откат: $(bi_rollback_status "$rr")"
  fi
  if ! bi_wait_healthy; then
    bi_rollback "$ts" && rr=0 || rr=$?  # rc отката не должен глушить диагностическое сообщение ниже (set -e)
    die "новая версия BI не стала healthy за отведённое время; откат: $(bi_rollback_status "$rr")"
  fi
  log "bi-deploy: ok $ts"
  say "BI: решение задеплоено ($ts): api + frontend переключены, сервис healthy"
}
bi_rollback_status() {  # $1 — код bi_rollback: текст для пользователя (без обещания «восстановлен»)
  case $1 in
    0) printf "выполнен, прежний результат healthy" ;;
    2) printf "НЕ выполнен: после отката BI не healthy — проверьте 'lab.sh status'" ;;
    *) printf "НЕ выполнен (код %s): проверьте 'lab.sh status' и журнал" "$1" ;;
  esac
}
bi_wait_healthy() {
  local i
  for i in $(seq 1 24); do
    [[ $(health_of bi) == healthy ]] && return 0
    sleep 5
  done
  return 1
}
# откат: $1 — метка неудачного release. previous есть → previous→current (неудачный → failed, для диагностики);
# previous нет (первый деплой) → неудачный current → failed, tom без current → runtime отвечает нейтральным
# примером платформы. Затем bi перезапускается и ждётся healthy. Коды: 0 — откат и healthy; 1 — операция
# в томе не выполнена; 2 — откат выполнен, но BI не healthy. Ошибки не подавляются.
bi_rollback() {
  local rc=0
  docker run --rm --network none --user "$BI_UID:$BI_UID" --cap-drop ALL --security-opt no-new-privileges \
    --memory 128m --pids-limit 16 --entrypoint sh \
    -v "$vol_solution:/solution" "$BI_BUILDER_IMAGE" -c "set -eu; cd /solution; \
      rm -rf failed; if [ -d previous ]; then mv current failed; mv previous current; else mv current failed; fi; ls" \
    2>&1 | mask | tee -a "$LOG" || rc=$?
  ((rc == 0)) || { log "bi-deploy: ROLLBACK FAILED rc=$rc ($1)"; say "ОШИБКА: откат не выполнен (код $rc) — проверьте состояние bi"; return 1; }
  compose up -d --no-deps --force-recreate bi 2>&1 | mask | tee -a "$LOG" || rc=$?
  ((rc == 0)) || { log "bi-deploy: rollback restart failed rc=$rc ($1)"; say "ОШИБКА: bi не перезапущен после отката (код $rc)"; return 1; }
  bi_wait_healthy || { log "bi-deploy: rollback bi unhealthy ($1)"; say "ВНИМАНИЕ: BI после отката не healthy"; return 2; }
  log "bi-deploy: rollback ok ($1)"
  return 0
}

# --- render-page: статическая страница задания (FR-12, ADR-029) ---
# Сборку делает доверенный рендерер lab/scripts/render_page.py; здесь только пути state и явные
# аргументы. Рендерер читает из state/secret.env ТОЛЬКО allowlist кандидатских полей (пароль ClickHouse
# candidate, логин/пароль Airflow) и state задания Gitea (создаёт gitea_api create-assignment) —
# admin/cloud/loader-пароли и bcrypt-хеш страницы на страницу не попадают. stdout — путь и статус без
# значений секретов; сам файл — state/page/index.html, 0600 (Caddy читает его от root в контейнере).
cmd_render_page() {
  need_state
  local task='' gitea_state='' gitea_url='' deploy=''
  while [[ $# -gt 0 ]]; do
    case $1 in
      --task) shift; task=${1:-} ;;
      --task=*) task=${1#--task=} ;;
      --gitea-state) shift; gitea_state=${1:-} ;;
      --gitea-state=*) gitea_state=${1#--gitea-state=} ;;
      --gitea-url) shift; gitea_url=${1:-} ;;
      --gitea-url=*) gitea_url=${1#--gitea-url=} ;;
      --deploy-status) shift; deploy=${1:-} ;;
      --deploy-status=*) deploy=${1#--deploy-status=} ;;
      *) die "render-page: неизвестный аргумент $1 (ожидается --task, --gitea-state, --gitea-url, --deploy-status)" ;;
    esac
    shift
  done
  [[ -n $task && -n $gitea_state && -n $gitea_url ]] \
    || die "render-page: нужны --task <файл текста задания>, --gitea-state <state.json задания>, --gitea-url <адрес Gitea>"
  [[ -d $LAB_PAGE_DIR ]] || die "нет каталога страницы $LAB_PAGE_DIR — выполните 'lab.sh init'"
  local args=(--state "$STATE" --out "$LAB_PAGE_DIR" --task "$task" --gitea-state "$gitea_state"
              --gitea-url "$gitea_url")
  [[ -z $deploy ]] || args+=(--deploy-status "$deploy")
  local rc=0
  python3 "$HERE/../scripts/render_page.py" "${args[@]}" || rc=$?
  ((rc == 0)) || die "страница не собрана (код $rc); значения секретов не печатаются"
  log "render-page: ok"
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
  reset-raw) shift; cmd_reset_raw "$@" ;;
  dbt) shift; cmd_dbt "$@" ;;
  sql) shift; cmd_sql "$@" ;;
  bi-deploy) cmd_bi_deploy "${2:-}" ;;
  render-page) shift; cmd_render_page "$@" ;;
  stop) cmd_stop ;;
  restart) cmd_restart ;;
  destroy) cmd_destroy "${2:-}" ;;
  -h|--help) sed -n '2,27p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' ;;
  "") die "не задана команда; справка: lab.sh --help" ;;
  *) die "неизвестная команда: $1; справка: lab.sh --help" ;;
esac
