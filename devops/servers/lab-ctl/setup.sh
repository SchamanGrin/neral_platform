#!/usr/bin/env bash
# Идемпотентная настройка управляющей ВМ lab-ctl (под root, повторный запуск безопасен и ничего не меняет).
# Запуск с машины разработки (значения — inventory.env, вне git; адрес ВМ — из state после a2.py ctl-create):
#   ssh -i "$KEYS_DIR/$LAB_CTL_KEY_FILE" e2e@<адрес ВМ> "sudo LAB_CTL_SSH_FROM=<адрес владельца> bash -s" < setup.sh
# Секреты (ключ SA, токен Gitea, ssh-ключ заданий) скрипт не создаёт и не копирует — их вносит владелец
# (README, «Что вносит владелец»). Сервисы — следующие issue; здесь только заготовки, выключенные.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# --- закреплённые версии и имена
DOCKER_MAJOR=27                            # docker-ce в noble (27.x); обновления внутри major-версии допустимы
YC_VERSION="1.29.0"
LAB_USER=lab
LAB_HOME=/home/$LAB_USER
: "${LAB_CTL_SSH_FROM:?нужен адрес владельца для ssh (inventory.env: LAB_CTL_SSH_FROM)}"

# --- системные пакеты: python3, git, sqlite3, unattended-upgrades
apt-get update -q
apt-get install -y -q --no-install-recommends \
  python3 python3-venv python3-pip git sqlite3 ca-certificates curl gnupg jq rsync openssh-client \
  unattended-upgrades apt-listchanges
cat >/etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
cat >/etc/apt/apt.conf.d/50lab-ctl-unattended <<'EOF'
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
  DOCKER_PKG=$(apt-cache madison docker-ce | awk -v m="$DOCKER_MAJOR" -F'|' '$2 ~ "^5:"m"\\." {gsub(/ /, "", $2); print $2; exit}')
  [[ -n $DOCKER_PKG ]] || { echo "docker-ce ${DOCKER_MAJOR}.x нет в репозитории" >&2; exit 1; }
  apt-get install -y -q "docker-ce=$DOCKER_PKG" "docker-ce-cli=$DOCKER_PKG" containerd.io \
    docker-buildx-plugin docker-compose-plugin
  apt-mark hold docker-ce docker-ce-cli >/dev/null
fi
# зеркала реестра (Docker Hub из РФ нестабилен) и ротация логов контейнеров — диск один; docker перезапускается
# только если конфиг изменился (повторный запуск состояния не меняет)
DOCKER_JSON=/etc/docker/daemon.json
if ! cmp -s "$DOCKER_JSON" <<'JSON'
{
  "registry-mirrors": ["https://mirror.gcr.io", "https://dockerhub.timeweb.cloud"],
  "log-driver": "local",
  "log-opts": { "max-size": "20m", "max-file": "3" }
}
JSON
then
  cat >"$DOCKER_JSON" <<'JSON'
{
  "registry-mirrors": ["https://mirror.gcr.io", "https://dockerhub.timeweb.cloud"],
  "log-driver": "local",
  "log-opts": { "max-size": "20m", "max-file": "3" }
}
JSON
  systemctl enable --now docker
  systemctl restart docker
else
  systemctl enable docker >/dev/null 2>&1 || true
  systemctl is-active --quiet docker || systemctl start docker
fi

# --- yc CLI закреплённой версии (ставит в /usr/local/bin/yc)
if ! command -v yc >/dev/null 2>&1 || [[ $(yc version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1) != "$YC_VERSION" ]]; then
  curl -fsSL --retry 3 https://storage.yandexcloud.net/yandexcloud-yc/install.sh -o /tmp/yc-install.sh
  bash /tmp/yc-install.sh -v "$YC_VERSION" >/dev/null
  rm -f /tmp/yc-install.sh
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
cat >/etc/ssh/sshd_config.d/00-lab-ctl.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin prohibit-password
PubkeyAuthentication yes
EOF
sshd -t && systemctl reload-or-restart ssh

# --- ежедневная копия /srv/lab/state на самой ВМ (7 последних) + скрипт выноса копии (запускает владелец)
cat >/usr/local/bin/lab-state-backup.sh <<'EOF'
#!/usr/bin/env bash
# Ежедневная копия /srv/lab/state -> /srv/lab/archive/state-<дата>.tar.gz (владелец lab; хранятся 7 последних).
set -euo pipefail
umask 077
stamp=$(date +%F)
dest=/srv/lab/archive
tar czf "$dest/state-$stamp.tar.gz" -C /srv/lab state
ls -1t "$dest"/state-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f --
EOF
chmod 755 /usr/local/bin/lab-state-backup.sh
cat >/etc/cron.d/lab-state-backup <<'EOF'
17 4 * * * lab /usr/local/bin/lab-state-backup.sh
EOF
chown root:root /etc/cron.d/lab-state-backup
chmod 644 /etc/cron.d/lab-state-backup

# --- заготовки systemd (выключены): таймеры reaper (A4) и опроса Gitea (C-трек); включают следующие issue
for u in lab-reaper lab-gitea-poll; do
  install -m 0644 /dev/null "/etc/systemd/system/$u.service"
  cat >"/etc/systemd/system/$u.service" <<UNIT
[Unit]
Description=lab-ctl: $u (заготовка, не включать до задачи A4/C-трек)
After=network-online.target
Wants=network-online.target

[Service]
User=$LAB_USER
Group=$LAB_USER
WorkingDirectory=/srv/lab
ExecStart=/srv/lab/bin/$u.sh
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
done
systemctl daemon-reload
# заготовки не включены: ни enabled, ни active — проверка повторного запуска
if systemctl is-enabled lab-reaper.service lab-gitea-poll.service 2>/dev/null | grep -q enabled; then
  echo "заготовки systemd включены — это делает своя задача (A4, C-трек), не setup.sh" >&2
  exit 1
fi

echo "готово: $(docker version --format '{{.Server.Version}}' 2>/dev/null || docker --version); yc $(yc version 2>/dev/null | head -1)"
