#!/usr/bin/env bash
# Идемпотентная настройка управляющей ВМ lab-ctl (под root, повторный запуск безопасен и ничего не меняет).
# Запуск с машины разработки (значения — inventory.env, вне git; адрес ВМ — из state после a2.py ctl-create):
#   ssh -i "$KEYS_DIR/$LAB_CTL_KEY_FILE" e2e@<адрес ВМ> 'sudo LAB_CTL_SSH_FROM=<адрес владельца> bash -c "$(cat)"' < setup.sh
# Скрипт передаётся аргументом (`bash -c "$(cat)"`), а не через `bash -s`: иначе apt-get читает из того же stdin
# остаток скрипта и обрывает его (проверено на ВМ, блок 2). Внутри скрипта stdin закрыт (`exec </dev/null`).
# Секреты (ключ SA, токен Gitea, ssh-ключ заданий) скрипт не создаёт и не копирует — их вносит владелец
# (README, «Что вносит владелец»). Сервисы — следующие issue; здесь только заготовки, выключенные.
set -euo pipefail
exec </dev/null
export DEBIAN_FRONTEND=noninteractive

# --- закреплённые версии и имена
DOCKER_MAJOR=27                            # docker-ce в noble (27.x); обновления внутри major-версии допустимы
YC_VERSION="1.29.0"
LAB_USER=lab
LAB_HOME=/home/$LAB_USER
: "${LAB_CTL_SSH_FROM:?нужен адрес владельца для ssh (inventory.env: LAB_CTL_SSH_FROM)}"

# --- помощник: записать файл, только если содержимое, права или владелец отличаются; повторный запуск не трогает mtime.
# Возвращает всегда 0; факт изменения — глобальный флаг CHANGED=1 (сбрасывается перед вызовом тем, кому он важен).
CHANGED=0
write_if_changed() {   # write_if_changed <файл> <права> <владелец> ; содержимое — stdin
  local f=$1 mode=$2 owner=$3 tmp
  tmp=$(mktemp "$(dirname "$f")/.lab-ctl.XXXXXX")
  cat >"$tmp"
  if [[ -f $f ]] && cmp -s "$f" "$tmp" && [[ $(stat -c '%a %U:%G' "$f") == "$mode $owner" ]]; then
    rm -f "$tmp"; return 0
  fi
  chmod "$mode" "$tmp"; chown "$owner" "$tmp"; mv -f "$tmp" "$f"; CHANGED=1; echo "изменён: $f"
}

# --- системные пакеты: python3, git, sqlite3, unattended-upgrades
apt-get update -q
apt-get install -y -q --no-install-recommends \
  python3 python3-venv python3-pip git sqlite3 ca-certificates curl gnupg jq rsync openssh-client \
  unattended-upgrades apt-listchanges
write_if_changed /etc/apt/apt.conf.d/20auto-upgrades 644 root:root <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
write_if_changed /etc/apt/apt.conf.d/50lab-ctl-unattended 644 root:root <<'EOF'
Unattended-Upgrade::Automatic-Reboot "false";
EOF

# --- Docker Engine + compose plugin закреплённой major-версии, из официального репозитория
if ! apt-cache policy docker-ce 2>/dev/null | grep -q download.docker.com; then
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
  apt-get update -q
fi
if ! dpkg -s docker-ce >/dev/null 2>&1; then
  # версия 27.x из репозитория: apt-cache madison пишет поле версии с пробелами — убрать их до сравнения
  DOCKER_PKG=$(apt-cache madison docker-ce | awk -v m="$DOCKER_MAJOR" -F'|' '{gsub(/ /, "", $2)} $2 ~ "^5:" m "\\." {print $2; exit}')
  [[ -n $DOCKER_PKG ]] || { echo "docker-ce ${DOCKER_MAJOR}.x нет в репозитории" >&2; exit 1; }
  apt-get install -y -q "docker-ce=$DOCKER_PKG" "docker-ce-cli=$DOCKER_PKG" containerd.io \
    docker-buildx-plugin docker-compose-plugin
fi
# закрепление major-версии — всегда, а не только при установке: apt-mark hold идемпотентен, без него unattended-upgrades
# увёл бы docker на 28/29-x (в репозитории noble они уже есть)
apt-mark hold docker-ce docker-ce-cli >/dev/null
# зеркала реестра (Docker Hub из РФ нестабилен) и ротация логов контейнеров — диск один; docker перезапускается
# только если конфиг изменился (повторный запуск состояния не меняет)
DOCKER_JSON=/etc/docker/daemon.json
CHANGED=0
write_if_changed "$DOCKER_JSON" 644 root:root <<'JSON'
{
  "registry-mirrors": ["https://mirror.gcr.io", "https://dockerhub.timeweb.cloud"],
  "log-driver": "local",
  "log-opts": { "max-size": "20m", "max-file": "3" }
}
JSON
if [[ $CHANGED == 1 ]]; then
  systemctl enable --now docker
  systemctl restart docker
fi
systemctl enable docker >/dev/null 2>&1 || true
systemctl is-active --quiet docker || systemctl start docker

# --- yc CLI закреплённой версии. Установщик: версия — из CLI_VERSION (не из -v: так он молча ставит последнюю),
# каталог — `-i`, `-n` — не трогать rc-файлы. После установки версия проверяется — иначе скрипт падает.
YC_DIR=/usr/local/yandex-cloud
YC_BIN=$YC_DIR/bin/yc
yc_ver() { "$1" version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1; }
if [[ $(yc_ver "$YC_BIN") != "$YC_VERSION" ]]; then
  curl -fsSL --retry 3 https://storage.yandexcloud.net/yandexcloud-yc/install.sh -o /tmp/yc-install.sh
  CLI_VERSION="$YC_VERSION" bash /tmp/yc-install.sh -i "$YC_DIR" -n >/dev/null
  rm -f /tmp/yc-install.sh
  ln -sf "$YC_BIN" /usr/local/bin/yc
  [[ $(yc_ver "$YC_BIN") == "$YC_VERSION" ]] || { echo "yc: ожидалась $YC_VERSION, установилась '$(yc_ver "$YC_BIN")'" >&2; exit 1; }
fi

# --- пользователь lab (сервисы, ssh-ключ заданий), без sudo; docker — через группу (Playwright в C4)
id "$LAB_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$LAB_USER"
usermod -aG docker "$LAB_USER"
install -d -m 700 -o "$LAB_USER" -g "$LAB_USER" "$LAB_HOME/.ssh" "$LAB_HOME/.secrets"

# --- каталоги состояния, архива и скриптов: 700 на каталоги, 600 на файлы; повтор — только приведение прав
install -d -m 700 -o "$LAB_USER" -g "$LAB_USER" /srv/lab /srv/lab/state /srv/lab/archive
install -d -m 755 -o "$LAB_USER" -g "$LAB_USER" /srv/lab/bin
find /srv/lab/state /srv/lab/archive -type f -exec chmod 600 {} +
find /srv/lab/bin -type f -exec chmod 755 {} +

# --- ssh только по ключу: пароль и root-вход запрещены; адрес владельца ограничивает группа безопасности
install -m 0755 -d /etc/ssh/sshd_config.d
SSHD_CONF=/etc/ssh/sshd_config.d/00-lab-ctl.conf
CHANGED=0
write_if_changed "$SSHD_CONF" 644 root:root <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
PubkeyAuthentication yes
EOF
if [[ $CHANGED == 1 ]]; then
  sshd -t && systemctl reload-or-restart ssh          # конфиг изменился — применяем; повтор — ничего не делает
fi

# --- ежедневная копия /srv/lab/state на самой ВМ (7 последних) + скрипт выноса копии (запускает владелец)
write_if_changed /usr/local/bin/lab-state-backup.sh 755 root:root <<'EOF'
#!/usr/bin/env bash
# Ежедневная копия /srv/lab/state -> /srv/lab/archive/state-<дата>.tar.gz (владелец lab; хранятся 7 последних).
set -euo pipefail
umask 077
stamp=$(date +%F)
dest=/srv/lab/archive
tar czf "$dest/state-$stamp.tar.gz" -C /srv/lab state
ls -1t "$dest"/state-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f --
EOF
write_if_changed /etc/cron.d/lab-state-backup 644 root:root <<'EOF'
17 4 * * * lab /usr/local/bin/lab-state-backup.sh
EOF

# --- заготовки systemd (выключены): таймеры reaper (A4) и опроса Gitea (C-трек); наполняет и включает своя задача.
# Юнит валиден (Type=oneshot, ExecStart=/bin/false), поэтому daemon-reload чист, а запуск ничего не делает.
for u in lab-reaper lab-gitea-poll; do
  write_if_changed "/etc/systemd/system/$u.service" 644 root:root <<UNIT
[Unit]
Description=lab-ctl: $u (заготовка; ExecStart и расписание наполняет своя задача — A4 / C-трек)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$LAB_USER
Group=$LAB_USER
WorkingDirectory=/srv/lab
ExecStart=/bin/false

[Install]
WantedBy=multi-user.target
UNIT
  write_if_changed "/etc/systemd/system/$u.timer" 644 root:root <<UNIT
[Unit]
Description=lab-ctl: расписание $u (заготовка, не включена)

[Timer]
OnCalendar=hourly
Persistent=false

[Install]
WantedBy=timers.target
UNIT
done
systemctl daemon-reload
# заготовки не включены: ни enabled, ни active — иначе повторный запуск не был бы «без изменений»
if systemctl is-enabled lab-reaper.timer lab-gitea-poll.timer 2>/dev/null | grep -q enabled; then
  echo "заготовки systemd включены — это делает своя задача (A4, C-трек), не setup.sh" >&2
  exit 1
fi

echo "готово: $(docker version --format '{{.Server.Version}}' 2>/dev/null || docker --version); yc $(yc version 2>/dev/null | head -1)"
