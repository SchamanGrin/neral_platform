#!/usr/bin/env bash
# Восстановление Gitea из архива backup.sh — ТОЛЬКО на пустую машину/пустой $GITEA_HOME (neral_platform#12 блок 3).
# Явный операторский запуск: restore.sh <архив.tar.gz> [--yes]. Никакого auto deploy.
# Отказ (код 1, до каких-либо действий), если:
#   - архив отсутствует, не regular file, имеет symlink в пути, или это не наш архив (нет data/gitea.db, config/app.ini, certs/);
#   - в $GITEA_HOME уже есть data/config/certs или запущены контейнеры gitea/gitea-caddy — чужое/непустое не перезаписываем;
#   - нет --yes (подтверждение оператора).
# Порядок: распаковка во временный каталог -> сверка состава -> атомарный перенос в $GITEA_HOME -> docker compose up -> healthz.
# Архив не удаляется. Содержимое архива не печатается.
set -euo pipefail
exec </dev/null
umask 077

GITEA_HOME=${GITEA_HOME:-/opt/gitea}
GITEA_UID=1000
archive=${1:-}
confirm=${2:-}

usage() { echo "restore.sh <архив.tar.gz> --yes   (только на пустой $GITEA_HOME; архив не удаляется)" >&2; exit 1; }
[[ -n $archive && -f $archive && ! -L $archive ]] || { echo "архив не задан или не существует (regular file, без symlink): $archive" >&2; usage; }
[[ $confirm == --yes ]] || { echo "нужно явное подтверждение: --yes" >&2; usage; }

# --- только пустой каталог: ничего чужого и непустого не трогаем
for d in data config certs caddy; do
  if [[ -e $GITEA_HOME/$d || -L $GITEA_HOME/$d ]]; then
    echo "отказ: $GITEA_HOME/$d уже существует — restore только на пустой $GITEA_HOME (не перезаписываю чужое)" >&2; exit 1
  fi
done
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx -e gitea -e gitea-caddy; then
  echo "отказ: контейнеры gitea/gitea-caddy запущены — restore только на пустой машине" >&2; exit 1
fi
for f in compose.yaml Caddyfile; do
  [[ -s $GITEA_HOME/$f ]] || { echo "нет $GITEA_HOME/$f — сначала скопируйте compose.yaml и Caddyfile из lab/gitea (README)" >&2; exit 1; }
done

# --- состав архива проверяется до распаковки в целевой каталог; имена без `..`, absolute, symlink
tmp=$(mktemp -d /tmp/gitea-restore.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
tar tzf "$archive" >"$tmp/list"
for must in data/gitea.db config/app.ini certs/gitea.crt certs/gitea.key; do
  grep -qx "$must" "$tmp/list" || { echo "отказ: в архиве нет $must — это не архив backup.sh" >&2; exit 1; }
done
if grep -Eq '(^/|(^|/)\.\.(/|$))' "$tmp/list"; then
  echo 'отказ: в архиве путь с .. или absolute' >&2; exit 1
fi
if tar tzvf "$archive" | awk '$1 ~ /^l/ {print $NF}' | grep -q .; then
  echo "отказ: в архиве есть symlink" >&2; exit 1
fi
tar xzf "$archive" -C "$tmp" --no-same-owner
[[ -f $tmp/data/gitea.db && -s $tmp/data/gitea.db ]] || { echo "отказ: data/gitea.db пуст или отсутствует" >&2; exit 1; }
sqlite3 "file:$tmp/data/gitea.db?mode=ro" 'PRAGMA quick_check;' | grep -q ok || { echo "отказ: SQLite quick_check не ok" >&2; exit 1; }
chmod 600 "$tmp/certs/gitea.key"

# --- атомарный перенос (rename в пределах одной ФС; иначе копирование с сохранением прав)
install -d -m 755 "$GITEA_HOME"
for d in data config certs; do
  mv "$tmp/$d" "$GITEA_HOME/$d"
done
if [[ $(id -u) == 0 ]]; then chown -R "$GITEA_UID:$GITEA_UID" "$GITEA_HOME/data" "$GITEA_HOME/config"; fi
chmod 700 "$GITEA_HOME/data" "$GITEA_HOME/config"; chmod 755 "$GITEA_HOME/certs"

cd "$GITEA_HOME"
docker compose up -d >/dev/null
for i in $(seq 1 60); do
  curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz && break
  sleep 2
done
curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz || { echo "Gitea не поднялась после restore за 120 с" >&2; exit 1; }
echo "восстановлено из $archive; архив сохранён; admin credentials — в архиве (config/app.ini), токен lab-ctl не восстановлен — см. README"
