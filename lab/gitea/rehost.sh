#!/usr/bin/env bash
# Явная перенастройка Gitea на новый адрес после restore на другой ВМ (neral_platform#12 блок 3).
# Меняет в app.ini только [server] DOMAIN и ROOT_URL, перевыпускает самоподписанный сертификат (SAN = новый host),
# затем ЯВНО перезапускает gitea (compose up -d не перезапускает контейнер с неизменённым compose — он продолжил бы
# работать со старым DOMAIN/ROOT_URL), ждёт health и проверяет HTTPS. Старые cert/key/app.ini не теряются при неудаче:
# новые файлы готовятся и проверяются во временных, затем заменяются (rename). Секреты не печатает.
#   rehost.sh <новый host> --yes      (на ВМ gitea, root/sudo; контейнеры должны работать)
set -euo pipefail
exec </dev/null
umask 027
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
source "$HERE/lib.sh"
GITEA_HOME=${GITEA_HOME:-/opt/gitea}
new_host=${1:-}
confirm=${2:-}
[[ -n $new_host && $confirm == --yes ]] || { echo "использование: rehost.sh <новый host> --yes" >&2; exit 1; }
[[ $new_host =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || { echo "host не адрес/имя" >&2; exit 1; }
APP_INI=$GITEA_HOME/config/app.ini
for f in "$APP_INI" "$GITEA_HOME/compose.yaml" "$GITEA_HOME/certs/gitea.crt" "$GITEA_HOME/certs/gitea.key"; do
  [[ -s $f && ! -L $f ]] || { echo "нет $f (установленная Gitea с сертификатом setup.sh обязательна)" >&2; exit 1; }
done
cd "$GITEA_HOME"
if ! running=$(docker compose ps --status running --services 2>/dev/null); then
  echo "docker compose ps не удался — состояние контейнеров неизвестно, откат ничего не менял" >&2; exit 1
fi
grep -qx gitea <<<"$running" || { echo "контейнер gitea не работает — сначала docker compose up -d; rehost требует работающей Gitea" >&2; exit 1; }
old_domain=$(gitea_ini_key "$APP_INI" server DOMAIN) || true
[[ -n $old_domain ]] || { echo "в app.ini нет [server] DOMAIN — отказ" >&2; exit 1; }
if [[ $new_host =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then SAN="IP:$new_host"; else SAN="DNS:$new_host"; fi

# --- 1. новые сертификат и ключ во временных файлах (600), проверка, только потом замена
ts=$(date +%s)
new_crt=$GITEA_HOME/certs/.rehost-$ts.crt; new_key=$GITEA_HOME/certs/.rehost-$ts.key
new_ini=                                    # пусто, пока не подготовлен: trap (set -u) срабатывает и при неудаче openssl
trap 'rm -f -- "$new_crt" "$new_key" ${new_ini:+"$new_ini"}' EXIT
if ! openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 \
     -subj "/CN=$new_host" -addext "subjectAltName=$SAN" -keyout "$new_key" -out "$new_crt" >/dev/null 2>&1; then
  echo "выпуск сертификата не удался — старые cert/key сохранены, ничего не изменено" >&2; exit 1
fi
if ! openssl x509 -in "$new_crt" -noout >/dev/null 2>&1 || ! openssl pkey -in "$new_key" -check -noout >/dev/null 2>&1; then
  echo "новые cert/key не прошли проверку openssl — старые сохранены, ничего не изменено" >&2; exit 1
fi
chmod 600 "$new_key"
# --- 2. новый app.ini во временном файле (правка ровно DOMAIN/ROOT_URL), проверка, затем rename
new_ini=$GITEA_HOME/config/.app.ini.rehost-$ts
awk -v h="$new_host" '
  /^\[/ { insec = ($0 == "[server]"); print; next }
  insec && /^[[:space:]]*DOMAIN[[:space:]]*=/ { print "DOMAIN = " h; next }
  insec && /^[[:space:]]*ROOT_URL[[:space:]]*=/ { print "ROOT_URL = https://" h "/"; next }
  { print }' "$APP_INI" >"$new_ini"
if [[ $(gitea_ini_key "$new_ini" server DOMAIN) != "$new_host" || $(gitea_ini_key "$new_ini" server ROOT_URL) != "https://$new_host/" ]] \
   || [[ $(gitea_ini_key "$new_ini" security SECRET_KEY) != "$(gitea_ini_key "$APP_INI" security SECRET_KEY)" ]]; then
  echo "новый app.ini не прошёл сверку (DOMAIN/ROOT_URL/SECRET_KEY) — старый сохранён, ничего не изменено" >&2; exit 1
fi
chown --reference="$APP_INI" "$new_ini"; chmod --reference="$APP_INI" "$new_ini"

# --- 3. применение: gitea останавливается (читает app.ini только на старте), замена файлов, ЯВНЫЙ старт gitea
docker compose stop gitea >/dev/null || { echo "не удалось остановить gitea — файлы не заменены" >&2; exit 1; }
applied=0
mv -f "$new_ini" "$APP_INI" && mv -f "$new_crt" "$GITEA_HOME/certs/gitea.crt" && mv -f "$new_key" "$GITEA_HOME/certs/gitea.key" && applied=1
if [[ $applied != 1 ]]; then
  echo "ОШИБКА замены файлов — состояние неоднородно, gitea остановлена; проверьте $GITEA_HOME/config и certs вручную" >&2
  exit 1
fi
if ! docker compose up -d --force-recreate gitea >/dev/null; then
  echo "ОШИБКА: gitea не запустилась после rehost — данные целы, проверьте docker compose up -d" >&2; exit 1
fi
ready=0
for i in $(seq 1 90); do
  curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz 2>/dev/null && { ready=1; break; }
  sleep 2
done
[[ $ready == 1 ]] || { echo "ОШИБКА: gitea не отвечила на healthz за 180 с после rehost — проверьте логи контейнера" >&2; exit 1; }
# caddy перезапускается, чтобы точно взять новые cert/key bind-mount
docker compose restart caddy >/dev/null || { echo "caddy не перезапущен — gitea работает с новым host, проверьте вход" >&2; exit 1; }
if ! curl -fsS -o /dev/null --cacert "$GITEA_HOME/certs/gitea.crt" "https://$new_host/api/healthz" 2>/dev/null; then
  echo "предупреждение: https://$new_host/api/healthz не ответил с новой ВМ (возможен hairpin NAT) — проверьте снаружи; конфигурация и сертификат применены" >&2
  exit 1
fi
echo "перенастроено: DOMAIN/ROOT_URL -> $new_host (было $old_domain), сертификат перевыпущен (SAN $SAN), gitea перезапущена и готова"
