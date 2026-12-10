#!/usr/bin/env bash
# Восстановление Gitea из архива backup.sh — ТОЛЬКО на пустую машину/пустой $GITEA_HOME (neral_platform#12 блок 3).
# Явный операторский запуск: restore.sh <архив.tar.gz> [--yes]. Никакого auto deploy.
# Отказ (код 1, до изменений в $GITEA_HOME), если:
#   - нет --yes; архив отсутствует, не regular file, symlink в его пути, не наш архив (нет data/, config/app.ini,
#     certs/gitea.crt, certs/gitea.key, SQLite по пути из app.ini+compose);
#   - tar не смог перечислить архив, в нём что-либо кроме regular files и directories (symlink, hardlink, char/block/fifo)
#     или путь с `..`/absolute;
#   - $GITEA_HOME или его путь — symlink; в $GITEA_HOME уже есть data/config/certs/caddy;
#   - docker недоступен/ошибка `docker ps` (fail-closed: нельзя доказать, что контейнеры не запущены) или контейнеры
#     gitea/gitea-caddy запущены; SQLite quick_check не ok.
# Порядок: preflight -> распаковка во временный каталог -> сверка -> перенос в $GITEA_HOME -> compose up -> healthz.
# Архив не удаляется. Содержимое не печатается.
# Что восстанавливается: БД (в т.ч. hashes паролей, PAT), repositories, сессии, app.ini (ключи шифрования), сертификат.
# Что НЕ восстанавливается: plaintext admin-пароль — его нет ни в архиве, ни в app.ini; он хранится только на lab-ctl
# (вне git) и переносится оттуда. Восстановленный PAT lab-ctl продолжает действовать (он в БД).
# После restore на ВМ с другим адресом — rehost.sh <новый host> --yes (DOMAIN/ROOT_URL/сертификат).
set -euo pipefail
exec </dev/null
umask 077
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
source "$HERE/lib.sh" || { echo "нет lib.sh рядом с restore.sh" >&2; exit 1; }

GITEA_HOME=${GITEA_HOME:-/opt/gitea}
GITEA_UID=1000
archive=${1:-}
confirm=${2:-}

usage() { echo "restore.sh <архив.tar.gz> --yes   (только на пустой $GITEA_HOME; архив не удаляется)" >&2; exit 1; }
[[ -n $archive && -f $archive && ! -L $archive ]] || { echo "архив не задан или не существует (regular file, без symlink): $archive" >&2; usage; }
[[ $confirm == --yes ]] || { echo "нужно явное подтверждение: --yes" >&2; usage; }

# --- только пустой каталог: ничего чужого и непустого не трогаем; symlink в пути домашнего каталога — отказ
[[ ! -L $GITEA_HOME ]] || { echo "отказ: $GITEA_HOME — symlink" >&2; exit 1; }
if [[ -e $GITEA_HOME ]]; then
  [[ -d $GITEA_HOME ]] || { echo "отказ: $GITEA_HOME не каталог" >&2; exit 1; }
  parent=$(cd "$GITEA_HOME" && pwd -P)
  [[ $parent == "$GITEA_HOME" ]] || { echo "отказ: в пути $GITEA_HOME есть symlink" >&2; exit 1; }
fi
for d in data config certs caddy; do
  if [[ -e $GITEA_HOME/$d || -L $GITEA_HOME/$d ]]; then
    echo "отказ: $GITEA_HOME/$d уже существует — restore только на пустой $GITEA_HOME (не перезаписываю чужое)" >&2; exit 1
  fi
done
for f in compose.yaml Caddyfile; do
  [[ -s $GITEA_HOME/$f && ! -L $GITEA_HOME/$f ]] || { echo "нет $GITEA_HOME/$f — сначала скопируйте compose.yaml, Caddyfile, lib.sh из lab/gitea (README)" >&2; exit 1; }
done
# --- docker: ошибка = fail-closed (нельзя доказать отсутствие запущенных контейнеров), а не «пусто»
if ! names=$(docker ps --format '{{.Names}}' 2>/dev/null); then
  echo "отказ: docker ps недоступен/ошибся — cannot prove containers are stopped" >&2; exit 1
fi
if grep -qx -e gitea -e gitea-caddy <<<"$names"; then
  echo "отказ: контейнеры gitea/gitea-caddy запущены — restore только на пустой машине" >&2; exit 1
fi

# --- состав и типы архива — до распаковки в целевой каталог
tmp=$(mktemp -d /tmp/gitea-restore.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
# Перечисление — в файлы, проверки — по файлам без `… | grep -q` под pipefail: при многих запрещённых/посторонних записях
# ранний выход grep закрывает pipe, upstream (awk/sort) получает SIGPIPE (141), `if` ложно — запрет молча пропускался (блок 10).
# list — только пути (tar tzf); vlist — тип каждой записи (первое поле tar tzvf). Ошибка tar — отказ, не «находок нет».
if ! tar tzf "$archive" >"$tmp/list" 2>"$tmp/tar.err"; then
  echo "отказ: архив не читается (tar tzf)" >&2; exit 1
fi
if ! tar tzvf "$archive" >"$tmp/vlist" 2>>"$tmp/tar.err"; then
  echo "отказ: архив не читается (tar tzvf)" >&2; exit 1
fi
if grep -Eq '(^/|(^|/)\.\.(/|$))' "$tmp/list"; then
  echo 'отказ: в архиве путь с .. или absolute' >&2; exit 1
fi
if awk '$1 !~ /^[-d]/ { bad = 1 } END { exit !bad }' "$tmp/vlist"; then
  echo "отказ: в архиве есть не regular file/каталог (symlink, hardlink, спецфайл)" >&2; exit 1
fi
# верхнеуровневые записи — ровно наши три каталога, ничего чужого
if awk -F/ '{ if ($1 != "data" && $1 != "config" && $1 != "certs") bad = 1 } END { exit !bad }' "$tmp/list"; then
  echo "отказ: в архиве посторонние записи верхнего уровня" >&2; exit 1
fi
for must in config/app.ini certs/gitea.crt certs/gitea.key; do
  grep -qxF "$must" "$tmp/list" || { echo "отказ: в архиве нет $must — это не архив backup.sh" >&2; exit 1; }
done
tar xzf "$archive" -C "$tmp" --no-same-owner || { echo "отказ: распаковка не удалась" >&2; exit 1; }
[[ -s $tmp/config/app.ini ]] || { echo "отказ: config/app.ini пуст" >&2; exit 1; }
# путь SQLite: [database] PATH из app.ini АРХИВА + mount compose.yaml ЦЕЛЕВОГО каталога (данные будут смонтированы там)
cpath=$(gitea_ini_key "$tmp/config/app.ini" database PATH) || cpath=""
[[ -n $cpath ]] || { echo "отказ: в app.ini архива нет [database] PATH" >&2; exit 1; }
db=$(gitea_host_path "$GITEA_HOME/compose.yaml" "$cpath") || { echo "отказ: путь SQLite $cpath из app.ini не покрыт mount целевого compose.yaml" >&2; exit 1; }
[[ -s $tmp/$db ]] || { echo "отказ: в архиве нет SQLite $db (путь из app.ini [database] PATH)" >&2; exit 1; }
sqlite3 "file:$tmp/$db?mode=ro" 'PRAGMA quick_check;' | grep -qx ok || { echo "отказ: SQLite quick_check не ok" >&2; exit 1; }
chmod 600 "$tmp/certs/gitea.key"

# --- перенос (rename в пределах одной ФС; иначе копирование с сохранением прав)
install -d -m 755 "$GITEA_HOME"
for d in data config certs; do
  mv "$tmp/$d" "$GITEA_HOME/$d"
done
if [[ $(id -u) == 0 ]]; then chown -R "$GITEA_UID:$GITEA_UID" "$GITEA_HOME/data" "$GITEA_HOME/config"; fi
chmod 700 "$GITEA_HOME/data" "$GITEA_HOME/config"; chmod 755 "$GITEA_HOME/certs"

cd "$GITEA_HOME"
docker compose up -d >/dev/null || { echo "restore: compose up не удался — данные на месте, проверьте docker" >&2; exit 1; }
for i in $(seq 1 60); do
  curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz 2>/dev/null && break
  sleep 2
done
curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz || { echo "Gitea не поднялась после restore за 120 с" >&2; exit 1; }
echo "восстановлено из $archive (архив сохранён). Plaintext admin-пароля в архиве нет — он на lab-ctl; PAT lab-ctl восстановлен с БД."
echo "Если адрес ВМ изменился: rehost.sh <новый host> --yes (DOMAIN/ROOT_URL/сертификат)."
