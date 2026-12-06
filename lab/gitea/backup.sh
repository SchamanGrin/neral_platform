#!/usr/bin/env bash
# Согласованный backup Gitea (neral_platform#12 блок 3): весь /opt/gitea/{data,config,certs} — SQLite (путь берётся из
# реального app.ini + mount compose, lib.sh), repositories, сессии, app.ini (ключи шифрования), сертификат.
# Порядок: stop (gitea, caddy) -> quick_check SQLite -> архив -> start. Trap: при ошибке после stop контейнеры
# поднимаются обратно; если restart не удался — rc ненулевой и отчёт, успех не публикуется. Неполный tmp-архив
# (только известный $tmp) удаляется. Готовый архив 600, каталог 700, содержимое не логируется; существующие архивы
# не перезаписываются и не удаляются.
#
# Запуск на ВМ `gitea` (root или sudo): backup.sh [имя-архива без пути и расширения, по умолчанию gitea-<UTC>]
# Выход: путь к архиву в stdout только после подтверждённого restart. Restore — restore.sh того же каталога.
# Что НЕ входит: admin-пароль/PAT (они не в app.ini; hashes — в БД, plaintext — только на lab-ctl, хранится отдельно).
set -euo pipefail
exec </dev/null
umask 077
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
source "$HERE/lib.sh" || { echo "нет lib.sh рядом с backup.sh" >&2; exit 1; }

GITEA_HOME=${GITEA_HOME:-/opt/gitea}
BACKUP_DIR=${GITEA_BACKUP_DIR:-/srv/gitea-backup}

[[ -d $GITEA_HOME && ! -L $GITEA_HOME ]] || { echo "нет $GITEA_HOME (или это symlink)" >&2; exit 1; }
for f in compose.yaml config/app.ini certs/gitea.key certs/gitea.crt; do
  [[ -s $GITEA_HOME/$f && ! -L $GITEA_HOME/$f ]] || { echo "нет $GITEA_HOME/$f (установите setup.sh)" >&2; exit 1; }
done
for d in data config certs; do
  [[ -d $GITEA_HOME/$d && ! -L $GITEA_HOME/$d ]] || { echo "$GITEA_HOME/$d — не каталог или symlink" >&2; exit 1; }
done
db=$(gitea_db_host_path "$GITEA_HOME") || { echo "не удалось вывести путь SQLite из app.ini + compose.yaml" >&2; exit 1; }
[[ -f $GITEA_HOME/$db ]] || { echo "нет $GITEA_HOME/$db (путь из app.ini [database] PATH)" >&2; exit 1; }
name=${1:-gitea-$(date -u +%Y%m%dT%H%M%SZ)}
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,100}$ && $name != *..* ]] || { echo "имя архива: [A-Za-z0-9._-], до 101 символа, без пути" >&2; exit 1; }
[[ -d $BACKUP_DIR && ! -L $BACKUP_DIR ]] || install -d -m 700 "$BACKUP_DIR"
archive="$BACKUP_DIR/$name.tar.gz"
[[ ! -e $archive ]] || { echo "архив $archive уже есть — не перезаписываю" >&2; exit 1; }

cd "$GITEA_HOME"
# docker ps: ошибка = fail-closed до stop/архива (иначе tar делался бы «будто сервис остановлен» без доказательства)
if ! running=$(docker compose ps --status running --services 2>/dev/null); then
  echo "docker compose ps не удался — состояние контейнеров неизвестно, backup прерван ДО остановки" >&2; exit 1
fi
if grep -qx gitea <<<"$running"; then need_restore=1; else need_restore=0; fi   # решаем ДО stop: после частичного stop сервис надо поднять
stopped=0
tmp=""
finish() {
  local rc=$1
  if [[ -n $tmp && -e $tmp ]]; then rm -f -- "$tmp"; fi
  if [[ $need_restore == 1 ]]; then
    if ! docker compose up -d >/dev/null 2>&1; then
      echo "ОШИБКА: контейнеры не поднялись после backup — Gitea остановлена, требуется вмешательство (docker compose up -d в $GITEA_HOME); архив $archive создан, но успех не подтверждён" >&2
      rc=1
    elif [[ $stopped == 1 ]]; then
      for i in $(seq 1 60); do curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz 2>/dev/null && break; sleep 2; done
      curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz 2>/dev/null \
        || { echo "ОШИБКА: Gitea не ответила на healthz после restart — проверьте вручную" >&2; rc=1; }
    fi
  fi
  [[ $rc == 0 ]] && echo "$archive"      # путь — только после подтверждённого restart
  exit "$rc"
}
trap 'finish $?' EXIT

echo "останавливаю gitea и caddy (согласованный snapshot)…" >&2
if [[ $need_restore == 1 ]]; then
  stopped=1          # с этого момента stop мог сработать частично — восстановление обязательно независимо от результата
  if ! docker compose stop gitea caddy >/dev/null 2>&1; then
    echo "stop не удался (возможно, частично) — архив не создаётся, контейнеры восстанавливаются" >&2; exit 1
  fi
  # доказательство остановки перед tar: оба сервиса не в running
  if ! still=$(docker compose ps --status running --services 2>/dev/null); then
    echo "stop выполнен, но ps не подтверждает состояние — архив не создаётся" >&2; exit 1
  fi
  if grep -qx -e gitea -e caddy <<<"$still"; then
    echo "после stop работает: $(grep -x -e gitea -e caddy <<<"$still" | tr '\n' ' ')— архив не создаётся" >&2; exit 1
  fi
fi
sqlite3 "file:$GITEA_HOME/$db?mode=ro" 'PRAGMA quick_check;' | grep -qx ok || { echo "SQLite quick_check не ok — backup прерван" >&2; exit 1; }

tmp=$(mktemp "$BACKUP_DIR/.tmp.XXXXXX")
tar czf "$tmp" -C "$GITEA_HOME" data config certs || { echo "tar не удался" >&2; exit 1; }
[[ -s $tmp ]] || { echo "архив пуст" >&2; exit 1; }
mv "$tmp" "$archive"; tmp=""
chmod 600 "$archive"
# путь к архиву печатает finish() только при rc 0
