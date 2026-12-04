#!/usr/bin/env bash
# Согласованный backup Gitea (neral_platform#12 блок 3): SQLite + repositories + config + сертификат + сессии.
# Порядок: stop (gitea, caddy) -> архив -> start (trap: даже при ошибке контейнеры подняты обратно).
# Архив 600, каталог 700; содержимое не логируется. Существующие backup не удаляет и не перезаписывает.
#
# Запуск на ВМ `gitea` (root или sudo): backup.sh [имя-архива без пути и расширения, по умолчанию gitea-<UTC>]
# Выход: путь к архиву в stdout. Рецепт восстановления на пустой машине — restore.sh того же каталога.
set -euo pipefail
exec </dev/null
umask 077

GITEA_HOME=${GITEA_HOME:-/opt/gitea}
BACKUP_DIR=${GITEA_BACKUP_DIR:-/srv/gitea-backup}
[[ -d $GITEA_HOME/data && -f $GITEA_HOME/config/app.ini ]] || { echo "нет установленной Gitea в $GITEA_HOME (setup.sh)" >&2; exit 1; }
[[ -d $GITEA_HOME/certs && -s $GITEA_HOME/certs/gitea.key ]] || { echo "нет сертификата в $GITEA_HOME/certs (setup.sh)" >&2; exit 1; }
name=${1:-gitea-$(date -u +%Y%m%dT%H%M%SZ)}
[[ $name =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,100}$ ]] || { echo "имя архива: [A-Za-z0-9._-], до 101 символа, без пути" >&2; exit 1; }
install -d -m 700 "$BACKUP_DIR"
archive="$BACKUP_DIR/$name.tar.gz"
[[ ! -e $archive ]] || { echo "архив $archive уже есть — не перезаписываю" >&2; exit 1; }

cd "$GITEA_HOME"
was_running=0
docker compose ps --status running --services 2>/dev/null | grep -q '^gitea$' && was_running=1
restart() {
  if [[ $was_running == 1 ]]; then
    echo "запускаю контейнеры обратно…" >&2
    docker compose up -d >/dev/null
  fi
}
trap 'rc=$?; restart; exit $rc' EXIT

echo "останавливаю gitea и caddy (согласованный snapshot)…" >&2
docker compose stop gitea caddy >/dev/null
# после stop SQLite — на диске без WAL-читателей; проверяем, что БД есть и открывается (readonly, без печати)
[[ -f $GITEA_HOME/data/gitea.db ]] || { echo "нет $GITEA_HOME/data/gitea.db — нечего копировать" >&2; exit 1; }
sqlite3 "file:$GITEA_HOME/data/gitea.db?mode=ro" 'PRAGMA quick_check;' | grep -q ok || { echo "SQLite quick_check не ok — backup прерван" >&2; exit 1; }

tmp=$(mktemp "$BACKUP_DIR/.tmp.XXXXXX")
tar czf "$tmp" -C "$GITEA_HOME" data config certs
mv "$tmp" "$archive"
chmod 600 "$archive"
echo "$archive"
