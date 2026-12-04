#!/usr/bin/env bash
# Явная перенастройка Gitea на новый адрес после restore на другой ВМ (neral_platform#12 блок 3).
# Меняет в app.ini только [server] DOMAIN и ROOT_URL (остальное — secrets, пути — не трогает), перевыпускает
# самоподписанный сертификат с SAN = новый host, перезапускает caddy. Ничего не печатает из секретов.
#   rehost.sh <новый host> --yes      (на ВМ gitea, root/sudo; Gitea должна быть установлена, контейнеры могут работать)
# GITEA_HOST прежний берётся из app.ini; после — обновить GITEA_URL/GITEA_CA_FILE на lab-ctl.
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
[[ -s $APP_INI && -s $GITEA_HOME/compose.yaml ]] || { echo "нет установленной Gitea в $GITEA_HOME" >&2; exit 1; }
old_domain=$(gitea_ini_key "$APP_INI" server DOMAIN) || true
[[ -n $old_domain ]] || { echo "в app.ini нет [server] DOMAIN — отказ" >&2; exit 1; }
cd "$GITEA_HOME"
docker compose stop caddy >/dev/null
if [[ $new_host =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then SAN="IP:$new_host"; else SAN="DNS:$new_host"; fi
rm -f "$GITEA_HOME/certs/gitea.crt" "$GITEA_HOME/certs/gitea.key"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 \
  -subj "/CN=$new_host" -addext "subjectAltName=$SAN" \
  -keyout "$GITEA_HOME/certs/gitea.key" -out "$GITEA_HOME/certs/gitea.crt" >/dev/null 2>&1
chmod 644 "$GITEA_HOME/certs/gitea.crt"; chmod 600 "$GITEA_HOME/certs/gitea.key"
# правка ровно двух ключей; SECRET_KEY/INTERNAL_TOKEN и пути не меняются
tmp=$(mktemp "$GITEA_HOME/config/.app.ini.XXXXXX")
awk -v h="$new_host" '
  /^\[/ { insec = ($0 == "[server]"); print; next }
  insec && /^[[:space:]]*DOMAIN[[:space:]]*=/ { print "DOMAIN = " h; next }
  insec && /^[[:space:]]*ROOT_URL[[:space:]]*=/ { print "ROOT_URL = https://" h "/"; next }
  { print }' "$APP_INI" >"$tmp"
if [[ $(id -u) == 0 ]]; then chown "$(stat -c %u:%g "$APP_INI")" "$tmp"; fi
chmod 600 "$tmp"; mv -f "$tmp" "$APP_INI"
docker compose up -d >/dev/null
curl -fsS -o /dev/null --cacert "$GITEA_HOME/certs/gitea.crt" "https://$new_host/api/healthz" \
  || { echo "предупреждение: https://$new_host/api/healthz не отвечил с новым сертификатом (проверьте ROOT_URL/доступ)" >&2; exit 1; }
echo "перенастроено: DOMAIN/ROOT_URL -> $new_host, сертификат перевыпущен (SAN $SAN)"
