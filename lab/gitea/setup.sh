#!/usr/bin/env bash
# Установка Gitea v28.4.0 + Caddy на отдельной ВМ `gitea` (A2, проект Neral_test), neral_platform#12 блок 3.
# Повторный запуск безопасен: конфиги рендерятся через write_if_changed, администратор и токен создаются строго
# один раз (постоянный маркер /etc/gitea-secrets/bootstrap.done; повтор — read-only сверка), секреты не печатаются.
#
# Запуск с машины разработки (значения — inventory.env lab-ctl/gitea, вне git; адрес ВМ — из state после
# `a2.py gitea-wait`):
#   ssh -i "$KEYS_DIR/$GITEA_SSH_KEY_FILE" e2e@<адрес ВМ> \
#     'sudo GITEA_HOST=<адрес или имя из inventory> GITEA_ADMIN_USER=<логин> bash -c "$(cat)"' \
#     < setup.sh
# Скрипт передаётся аргументом (`bash -c "$(cat)"`), не `bash -s`: иначе apt-get читает остаток скрипта из stdin.
# Внутри stdin закрыт (`exec </dev/null`). Ничего не скачивает на машине разработки — всё ставится на ВМ.
#
# Вход (только окружение, не argv — argv виден в `ps`):
#   GITEA_HOST       — SAN сертификата и ROOT_URL: стабильный публичный адрес ВМ (IPv4/DNS) из inventory;
#                      самоподписанный сертификат тестового этапа выпускается именно на него.
#   GITEA_ADMIN_USER — логин первого администратора (создаётся один раз). Не секрет, но задаётся окружением.
# Администратор — отдельный шаг bootstrap (ниже): пароль/токен генерирует Gitea, попадают ВО ВРЕМЕННЫЕ файлы
# /etc/gitea-secrets/{admin-password,admin-token} (root 600), скрипт их не печатает. Они не остаются на ВМ
# навсегда: после переноса на lab-ctl владелец удаляет временную копию `admin-creds.sh forget --yes`.
# При неудаче/потерянном результате bootstrap повтор запрещён до сверки (intent-файл, см. README).
set -euo pipefail
exec </dev/null
export DEBIAN_FRONTEND=noninteractive
umask 027
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=lib.sh
source "$HERE/lib.sh" || { echo "нет lib.sh рядом с setup.sh — скопируйте весь lab/gitea/*.sh (README)" >&2; exit 1; }

# --- закреплённые версии
GITEA_IMAGE="gitea/gitea:28.4.0-rootless"
CADDY_IMAGE="caddy:2.10.2-alpine"
DOCKER_MAJOR=27
GITEA_UID=1000
GITEA_HOME=/opt/gitea
SECRETS=/etc/gitea-secrets

: "${GITEA_HOST:?нужен GITEA_HOST — стабильный адрес/имя ВМ из inventory (SAN сертификата и ROOT_URL)}"
: "${GITEA_ADMIN_USER:?нужен GITEA_ADMIN_USER — логин первого администратора Gitea}"
[[ $GITEA_HOST =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || { echo "GITEA_HOST не адрес/имя" >&2; exit 1; }
[[ $GITEA_ADMIN_USER =~ ^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$ ]] || { echo "GITEA_ADMIN_USER: 2–40 символов [A-Za-z0-9_-]" >&2; exit 1; }

CHANGED=0
write_if_changed() {   # write_if_changed <файл> <права> <владелец> ; содержимое — stdin
  local f=$1 mode=$2 owner=$3 tmp
  tmp=$(mktemp "$(dirname "$f")/.gitea.XXXXXX")
  cat >"$tmp"
  if [[ -f $f ]] && cmp -s "$f" "$tmp" && [[ $(stat -c '%a %U:%G' "$f") == "$mode $owner" ]]; then
    rm -f "$tmp"; return 0
  fi
  chmod "$mode" "$tmp"; chown "$owner" "$tmp"; mv -f "$tmp" "$f"; CHANGED=1; echo "изменён: $f"
}

# --- пакеты ВМ (docker ставится как на lab-ctl — закреплённая major-версия из официального репозитория)
apt-get update -q
apt-get install -y -q --no-install-recommends ca-certificates curl openssl sqlite3 jq
# grep -c, не -q: -q закрывает пайп после первого совпадения, apt-cache получает SIGPIPE (141) на большом выводе,
# pipefail даёт 141 и `if !` ложно выполняет ветку повторно (доказано локально и на живой ВМ, блок 9).
if ! apt-cache policy docker-ce 2>/dev/null | grep -c download.docker.com >/dev/null; then
  # Права явные: umask скрипта 027 дал бы 600 — тогда _apt не читает sources и кандидатов docker-ce нет (блок 9).
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL --retry 3 https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  cat >/etc/apt/sources.list.d/docker.sources <<SRC
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release; echo "$VERSION_CODENAME")
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
SRC
  chmod 644 /etc/apt/sources.list.d/docker.sources
  apt-get update -q
fi
if ! dpkg -s docker-ce >/dev/null 2>&1; then
  # awk читает весь вывод (без `exit`): ранний exit закрывал пайп, apt-cache получал SIGPIPE (141), pipefail ронял скрипт
  # под set -e (доказано на живой ВМ, блок 9).
  DOCKER_PKG=$(apt-cache madison docker-ce | awk -v m="$DOCKER_MAJOR" -F'|' '{gsub(/ /, "", $2)} !found && $2 ~ "^5:" m "\\." {print $2; found = 1}')
  [[ -n $DOCKER_PKG ]] || { echo "docker-ce ${DOCKER_MAJOR}.x нет в репозитории" >&2; exit 1; }
  apt-get install -y -q "docker-ce=$DOCKER_PKG" "docker-ce-cli=$DOCKER_PKG" containerd.io docker-compose-plugin
fi
apt-mark hold docker-ce docker-ce-cli >/dev/null
systemctl enable --now docker >/dev/null 2>&1 || true
systemctl is-active --quiet docker || systemctl start docker

# --- каталоги: данные Gitea принадлежат uid 1000 (rootless-образ), конфиги — root, секреты — root 700
install -d -m 755 "$GITEA_HOME"
install -d -m 755 -o "$GITEA_UID" -g "$GITEA_UID" "$GITEA_HOME/data" "$GITEA_HOME/config"
install -d -m 755 "$GITEA_HOME/certs" "$GITEA_HOME/caddy"
install -d -m 700 "$SECRETS"

# --- самоподписанный сертификат (ECDSA P-256, 10 лет, SAN = GITEA_HOST; IP-адрес — как IP SAN)
if [[ ! -s $GITEA_HOME/certs/gitea.crt ]]; then
  if [[ $GITEA_HOST =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then SAN="IP:$GITEA_HOST"; else SAN="DNS:$GITEA_HOST"; fi
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3650 \
    -subj "/CN=$GITEA_HOST" -addext "subjectAltName=$SAN" \
    -keyout "$GITEA_HOME/certs/gitea.key" -out "$GITEA_HOME/certs/gitea.crt" >/dev/null 2>&1
  chmod 644 "$GITEA_HOME/certs/gitea.crt"; chmod 600 "$GITEA_HOME/certs/gitea.key"
  echo "сертификат: выпущен самоподписанный (SAN $SAN)"
fi
[[ -s $GITEA_HOME/certs/gitea.crt && -s $GITEA_HOME/certs/gitea.key ]] || { echo "нет сертификата в certs/" >&2; exit 1; }

# --- compose и Caddyfile (из этого каталога репозитория; передаются тем же способом, что и этот скрипт — см. README)
for f in compose.yaml Caddyfile; do
  [[ -s $GITEA_HOME/$f ]] || { echo "нет $GITEA_HOME/$f — скопируйте compose.yaml и Caddyfile из lab/gitea (README, «Сборка»)" >&2; exit 1; }
done

# --- app.ini: рендерится один раз (SECRET_KEY/INTERNAL_TOKEN — случайные, дальше не меняются: их потеря
# = потеря шифрованных данных и сессий). Повторный запуск file-секцию и секреты не трогает.
APP_INI=$GITEA_HOME/config/app.ini
if [[ ! -s $APP_INI ]]; then
  install -d -m 755 "$GITEA_HOME/config"
  umask 077
  cat >"$APP_INI" <<INI
APP_NAME = Neral BI Lab Gitea
RUN_USER = git
RUN_MODE = prod
WORK_PATH = /var/lib/gitea

[database]
DB_TYPE = sqlite3
PATH = /var/lib/gitea/data/gitea.db
LOG_SQL = false

[repository]
ROOT = /var/lib/gitea/data/gitea/repositories
DEFAULT_PRIVATE = private
FORCE_PRIVATE = true
DISABLED_REPO_UNITS = repo.packages,repo.actions

[server]
DOMAIN = $GITEA_HOST
ROOT_URL = https://$GITEA_HOST/
PROTOCOL = http
HTTP_ADDR = 0.0.0.0
HTTP_PORT = 3000
APP_DATA_PATH = /var/lib/gitea/data
DISABLE_SSH = true
OFFLINE_MODE = true
LFS_START_SERVER = false
LANDING_PAGE = login

[security]
INSTALL_LOCK = true
SECRET_KEY = $(openssl rand -base64 32 | tr -d '\n')
INTERNAL_TOKEN = $(openssl rand -hex 32)
ENABLE_BASIC_AUTHENTICATION = true
LOGIN_REMEMBER_DAYS = 7
MIN_PASSWORD_LENGTH = 16
PASSWORD_COMPLEXITY = lower,upper,digit

[service]
DISABLE_REGISTRATION = true
ALLOW_ONLY_INTERNAL_REGISTRATION = true
REQUIRE_SIGNIN_VIEW = true
ENABLE_NOTIFY_MAIL = false
DEFAULT_ALLOW_CREATE_ORGANIZATION = false
DEFAULT_KEEP_EMAIL_PRIVATE = true
DISABLE_WEBHOOKS = true
DISABLE_GIT_HOOKS = true
DEFAULT_REPO_UNITS = repo.code,repo.releases

[actions]
ENABLED = false

[packages]
ENABLED = false

[webhook]
ENABLED = false

[session]
PROVIDER = file
PROVIDER_CONFIG = /var/lib/gitea/data/sessions

[log]
LEVEL = Info
ROOT_PATH = /var/lib/gitea/log

[admin]
DISABLE_REGULAR_ORG_CREATION = true

[api]
ENABLE_SWAGGER = false

[ui]
SHOW_USER_EMAIL = false

[other]
SHOW_FOOTER_VERSION = false
INI
  chown "$GITEA_UID:$GITEA_UID" "$APP_INI"; chmod 600 "$APP_INI"
  echo "изменён: $APP_INI"
fi

# --- контейнеры (повтор: up -d идемпотентен; recreate только при изменении образа/конфига compose)
cd "$GITEA_HOME"
docker compose pull -q
docker compose up -d
# обновлённый образ той же версии (digest) и конфиг в volumes — пересоздания не требуется, но дождёмся готовности
for i in $(seq 1 60); do
  if curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz; then break; fi
  sleep 2
done
curl -fsS -o /dev/null http://127.0.0.1:3000/api/healthz || { echo "Gitea не готова за 120 с" >&2; exit 1; }

# --- bootstrap администратора — один раз, с намерением до вызова (lost result = STOP, не повтор).
# CLI: глобальный флаг --config (cmd/main.go v28.4.0) явно задаёт /etc/gitea/app.ini. Пароль генерирует Gitea
# (--random-password), stdout перехватывается в переменные и пишется в файлы 0600; наружу ничего не печатается.
# Состояния (все файлы в $SECRETS, root):
#   .admin-create.intent  — create вызван, результат не подтверждён; повтор запрещён до ручной сверки (снимает оператор)
#   admin-password/token  — ВРЕМЕННЫЕ секреты до переноса на lab-ctl; удаляет admin-creds.sh forget --yes
#   bootstrap.done        — ПОСТОЯННЫЙ несекретный маркер завершённого bootstrap (user=<login>); forget его не трогает.
# Повторный setup при маркере НЕ создаёт администратора, а сверяет его read-only (`admin user list --admin`).
INTENT=$SECRETS/.admin-create.intent
DONE=$SECRETS/bootstrap.done
gitea_cli() { docker exec gitea gitea --config /etc/gitea/app.ini "$@"; }
admin_exists() {   # read-only: есть ли пользователь $GITEA_ADMIN_USER среди admin.
  # Реальный вывод `gitea admin user list --admin` (v28.4.0) — таблица, выровненная ПРОБЕЛАМИ, не TSV (блок 9,
  # доказано на живой ВМ): `ID   Username   Email   IsActive   Type`; разделяем по пробелам, как и dry-fake.
  local listing
  listing=$(gitea_cli admin user list --admin 2>/dev/null) || return 2
  awk -v u="$GITEA_ADMIN_USER" 'NR > 1 && $2 == u { found = 1 } END { exit !found }' <<<"$listing"
}
if [[ -e $DONE ]]; then
  # завершённый bootstrap (возможно, секреты уже перенесены и удалены): только read-only сверка, без create
  if [[ $(cat "$DONE" 2>/dev/null) != "user=$GITEA_ADMIN_USER" ]]; then
    echo "STOP: $DONE принадлежит другому администратору — сменить admin можно только вручную (README)" >&2; exit 1
  fi
  admin_exists && rc=0 || rc=$?
  if [[ $rc != 0 ]]; then
    if [[ $rc == 2 ]]; then echo "STOP: admin user list не удался — состояние администратора неизвестно; без create" >&2
    else echo "STOP: маркер bootstrap.done есть, а администратора $GITEA_ADMIN_USER в БД нет — восстановлены данные без админа? это операторский adopt, не create" >&2; fi
    exit 1
  fi
  if [[ -s $SECRETS/admin-token && -s $SECRETS/admin-password ]]; then
    echo "bootstrap: администратор $GITEA_ADMIN_USER подтверждён (read-only); временные admin-password/admin-token ещё на ВМ — перенесите на lab-ctl и удалите: admin-creds.sh forget --yes"
  else
    echo "bootstrap: администратор $GITEA_ADMIN_USER подтверждён (read-only), секреты на ВМ не хранятся"
  fi
elif [[ -e $INTENT ]]; then
  echo "STOP: найден $INTENT — предыдущий bootstrap не подтвердил результат (сбой/потерянный вывод)." >&2
  echo "      Повторное создание администратора запрещено: сверьте пользователя/токен вручную (README, «Bootstrap»), удалите intent только после сверки." >&2
  exit 1
elif [[ -s $SECRETS/admin-token || -s $SECRETS/admin-password ]]; then
  echo "STOP: есть admin-password/admin-token без $DONE — состояние неполное (bootstrap прерван между записью секретов и маркером)." >&2
  echo "      Сверьте администратора вручную; после подтверждения создайте маркер: echo 'user=$GITEA_ADMIN_USER' > $DONE (root 600). Без create." >&2
  exit 1
else
  # маркера и intent нет: admin мог появиться только извне (восстановленная БД, ручное) — тогда это adopt, не create
  admin_exists && rc=0 || rc=$?
  if [[ $rc == 0 ]]; then
    echo "STOP: администратор $GITEA_ADMIN_USER уже есть в БД, а маркера bootstrap нет (восстановление/ручное создание)." >&2
    echo "      Это операторский adopt: подтвердив состояние, создайте маркер и токен вручную (README). Без create." >&2
    exit 1
  elif [[ $rc == 2 ]]; then
    echo "STOP: admin user list не удался — нельзя доказать отсутствие администратора; без create" >&2
    exit 1
  fi
  umask 077
  : >"$INTENT"; chmod 600 "$INTENT"
  out=$(gitea_cli admin user create --username "$GITEA_ADMIN_USER" --email "gitea-admin@localhost" \
          --admin --random-password --random-password-length 32 --must-change-password=false \
          --access-token --access-token-name lab-ctl --access-token-scopes all 2>/dev/null) \
    || { echo "bootstrap: создание администратора не удалось; intent сохранён ($INTENT) — повтор запрещён до сверки" >&2; exit 1; }
  # Gitea v28.4.0 пишет в stdout (cmd/admin_user_create.go, cprintf -> c.Writer):
  #   "generated random password is '…'" и "Access token was successfully created... <token>"
  password=$(sed -n "s/^generated random password is '\(.*\)'$/\1/p" <<<"$out")
  token=$(sed -n 's/^Access token was successfully created\.\.\. //p' <<<"$out")
  unset out
  if [[ -z $password || -z $token ]]; then
    unset password token
    echo "STOP: Gitea не вернула пароль/токен в ожидаемом виде; intent сохранён ($INTENT), файлы не записаны, повтор запрещён до сверки" >&2
    exit 1
  fi
  printf '%s\n' "$password" >"$SECRETS/admin-password"
  printf '%s\n' "$token" >"$SECRETS/admin-token"
  unset password token
  chmod 600 "$SECRETS/admin-password" "$SECRETS/admin-token"
  printf 'user=%s\n' "$GITEA_ADMIN_USER" >"$DONE"; chmod 600 "$DONE"
  rm -f "$INTENT"
  echo "bootstrap: администратор $GITEA_ADMIN_USER создан; пароль и токен — ВО ВРЕМЕННЫХ файлах $SECRETS (не печатаются)."
  echo "          Перенесите на lab-ctl (README), затем удалите временную копию: admin-creds.sh forget --yes"
fi

echo "готово: https://$GITEA_HOST/ (самоподписанный SAN $GITEA_HOST; проверка клиента — GITEA_CA_FILE)"
