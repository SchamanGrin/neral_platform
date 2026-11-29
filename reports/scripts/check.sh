#!/usr/bin/env bash
# Все проверки PR (make check; CI — stage-pr.yml). Инструменты — в контейнерах (scripts/images.sh); пакеты Python —
# из requirements.lock по хэшам, кэш pip — том neral-reports-pip. Первое скачивание образов — по команде владельца.
# CHECK_BASE — база сравнения миграций: в CI origin/stage, локально по умолчанию HEAD.
set -Eeuo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
# shellcheck source=scripts/lib.sh
. scripts/lib.sh
# shellcheck source=scripts/images.sh
. scripts/images.sh

fails=()
step() { # step <название> <команда…>: выполнить, запомнить провал, продолжить
  local name=$1
  shift
  info "== $name"
  if ! "$@"; then
    fails+=("$name")
    info "   провал: $name"
  fi
}
ro() { docker run --rm -v "$ROOT:/src:ro" -w /src "$@"; }
# py_in <сценарий sh> [аргументы docker run…]: Python образа с пакетами из requirements.lock
py_in() {
  local script=$1
  shift
  ro -v neral-reports-pip:/root/.cache/pip -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/src "$@" "$IMG_PY" sh -c "
    pip install --quiet --disable-pip-version-check --root-user-action=ignore --require-hashes --only-binary=:all: \
      -r requirements.lock && $script"
}

# pg_up <имя>: чистый Postgres 16 в своей сети <имя> (контейнер — то же имя); ждать готовности
pg_up() {
  local i
  docker network create "$1" >/dev/null
  docker run -d --rm --name "$1" --network "$1" -e POSTGRES_PASSWORD=schema "$IMG_PG16" >/dev/null
  for ((i = 0; i < 60; i++)); do
    docker exec "$1" pg_isready -U postgres -h 127.0.0.1 >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
pg_down() {
  docker rm -f "$1" >/dev/null 2>&1 || true
  docker network rm "$1" >/dev/null 2>&1 || true
}
pg_env() { echo --network "$1" -e PGHOST="$1" -e PGUSER=postgres -e PGPASSWORD=schema -e PGDATABASE=postgres; }

# модульные тесты; тесты с базой сервиса (REPORTS_TEST_DB=1, author-workspace W16) — на чистом Postgres
python_checks() {
  local name="reports-unit-$$"
  # shellcheck disable=SC2064 # имя фиксируется сейчас
  trap "pg_down $name" RETURN
  pg_up "$name" || return 1
  # shellcheck disable=SC2046 # аргументы docker run — словами
  py_in 'python -m unittest discover -s tests -t . -q' -e REPORTS_TEST_DB=1 $(pg_env "$name")
}

openapi_check() { # контракт сервиса — валидный OpenAPI 3.2 (схема OAS 3.2 от 2025-09-17, service/oas-3.2.schema.json)
  py_in 'python - <<"PY"
import json, sys, yaml, jsonschema
schema = json.load(open("service/oas-3.2.schema.json"))
doc = yaml.safe_load(open("service/openapi.yaml"))
errs = sorted(jsonschema.Draft202012Validator(schema).iter_errors(doc), key=lambda e: list(e.path))
for e in errs[:20]:
    print("openapi.yaml:", "/".join(map(str, e.path)) or "<корень>", "—", e.message[:300])
sys.exit(1 if errs else 0)
PY'
}

shell_checks() {
  ro "$IMG_SHELLCHECK" -x scripts/*.sh deploy/*.sh && ro "$IMG_SHFMT" -d -i 2 -ci scripts deploy
}

dockerfile_check() { docker run --rm -i "$IMG_HADOLINT" hadolint - <Dockerfile; }

compose_checks() {
  local env=(REPORTS_TAG=check PGPASSWORD=x LLM_API_KEY=x S3_ENDPOINT=http://s3 S3_ACCESS_KEY=x S3_SECRET_KEY=x
    REPORTS_PORT=8090 DATA_DIR=/srv/data-check)
  env "${env[@]}" docker compose -f compose.yaml -f compose.local.yaml config -q &&
    env "${env[@]}" docker compose -f compose.yaml -f compose.prod.yaml config -q
}

monitoring_checks() {
  local m=(-v "$ROOT/deploy/monitoring:/etc/prometheus/cfg:ro" --entrypoint promtool "$IMG_PROM")
  docker run --rm "${m[@]}" check config /etc/prometheus/cfg/prometheus.yml &&
    docker run --rm "${m[@]}" test rules /etc/prometheus/cfg/tests/rules_test.yml
}

workflow_checks() {
  local ok=0 f line path
  for f in .github/workflows/*.yml; do
    while IFS= read -r line; do
      info "$f: action не закреплён по SHA: $line"
      ok=1
    done < <(grep -E '^\s*-?\s*uses:' "$f" | grep -vE 'uses:\s*\./|@[0-9a-f]{40}(\s|$)')
    grep -q 'pull_request_target' "$f" && {
      info "$f: pull_request_target запрещён"
      ok=1
    }
    while IFS= read -r line; do
      info "$f: секрет вне блока env: $line"
      ok=1
    done < <(grep -n 'secrets\.' "$f" | grep -vE '^[0-9]+:\s+[A-Z][A-Z0-9_]*:\s*\$\{\{\s*secrets\.[A-Z0-9_]+\s*\}\}\s*$')
    while IFS= read -r line; do
      info "$f: команда не через make: $line"
      ok=1
    done < <(grep -E '^\s*-?\s*run:' "$f" | grep -vE 'run:\s*make ')
  done
  # пути, на которые ссылаются выкатка и CI, существуют
  while IFS= read -r path; do
    [[ -e $path ]] || {
      info "нет файла, на который есть ссылка: $path"
      ok=1
    }
  done < <(grep -ohE '(scripts|deploy)/[A-Za-z0-9_./-]+\.(sh|yml|yaml|tmpl|example)|deploy/caddy|deploy/monitoring' \
    .github/workflows/*.yml deploy/*.sh scripts/*.sh Makefile | sort -u)
  return $ok
}

# Схема после всех миграций на чистом Postgres (reports-service migrate) — как scripts/schema-dump.sh
render_schema() {
  local name="reports-schema-$$"
  # shellcheck disable=SC2064 # имя фиксируется сейчас
  trap "pg_down $name" RETURN
  pg_up "$name" || return 1
  # shellcheck disable=SC2046 # аргументы docker run — словами
  py_in 'python -m neral_reports_service.cli migrate >/dev/null' $(pg_env "$name") || return 1
  echo "-- Эталон схемы reports после всех миграций (scripts/schema-dump.sh). Не править руками."
  docker exec "$name" pg_dump -U postgres -d postgres --schema-only --no-owner --no-privileges -n reports |
    grep -v '^-- Dumped \|^SET \|^SELECT pg_catalog.set_config\|^\\restrict\|^\\unrestrict' | cat -s
}

migration_checks() {
  local ok=0 f base=${CHECK_BASE:-HEAD} changed
  for f in migrations/*.sql; do
    [[ $(basename "$f") == schema.sql ]] && continue
    [[ $(basename "$f") =~ ^[0-9]{4}_[a-z0-9_]+\.sql$ ]] || {
      info "имя миграции не NNNN_<имя>.sql: $f"
      ok=1
    }
  done
  if git rev-parse -q --verify "$base^{commit}" >/dev/null; then
    changed=$(git diff --name-only --diff-filter=MDR "$base" -- 'migrations/[0-9]*.sql')
    [[ -z $changed ]] || {
      info "изменены уже существующие в $base миграции (только вперёд — нужна новая): $changed"
      ok=1
    }
  else
    info "база $base не найдена — сравнение миграций пропущено"
  fi
  if ! diff -u migrations/schema.sql <(render_schema) >&2; then
    info "схема после миграций расходится с migrations/schema.sql (scripts/schema-dump.sh, если изменение намеренное)"
    ok=1
  fi
  return $ok
}

step "Python: модульные тесты" python_checks
step "OpenAPI 3.2: схема контракта" openapi_check
step "shell: shellcheck, shfmt" shell_checks
step "Dockerfile: hadolint" dockerfile_check
step "compose: локальный и боевой" compose_checks
step "мониторинг: конфиг и тесты правил" monitoring_checks
step "workflow и ссылки на файлы" workflow_checks
step "миграции: имена, только вперёд, эталон схемы" migration_checks

if ((${#fails[@]})); then
  info "make check: провалено ${#fails[@]}: ${fails[*]}"
  exit 1
fi
info "make check: всё зелёное"
