#!/usr/bin/env bash
# Подготовка демо-машины A2 под demo, reports и шлюз (под root, повторный запуск безопасен).
# Запуск: ssh <ADMIN_USER>@<HOST_PUBLIC_IP> "sudo ADMIN_USER=<ADMIN_USER> bash -s" < setup.sh (значения — inventory.env).
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

# Docker Engine + compose plugin из официального репозитория Docker
if ! command -v docker >/dev/null; then
  apt-get update -q
  apt-get install -y -q ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL --retry 3 https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  cat >/etc/apt/sources.list.d/docker.sources <<SRC
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
SRC
  apt-get update -q
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
# зеркала реестра (Docker Hub из РФ нестабилен) и ротация логов контейнеров — диск один
cat >/etc/docker/daemon.json <<'JSON'
{
  "registry-mirrors": ["https://mirror.gcr.io", "https://dockerhub.timeweb.cloud"],
  "log-driver": "local",
  "log-opts": { "max-size": "20m", "max-file": "3" }
}
JSON
systemctl enable --now docker
systemctl restart docker

# swap 4 ГБ: на 4 ГБ ОЗУ три Postgres и Chrome отчётов без него упрутся в OOM
if ! swapon --show=NAME --noheadings | grep -qx /swapfile; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
echo 'vm.swappiness=10' >/etc/sysctl.d/90-neral.conf && sysctl -q --system

# пользователь выкатки (ключ кладётся отдельно), владелец — в группе docker
id deploy >/dev/null 2>&1 || useradd -m -s /bin/bash -G docker deploy
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
[[ -n ${ADMIN_USER:-} ]] && usermod -aG docker "$ADMIN_USER"   # администратор ВМ — тоже в группе docker

# каталоги проектов на системном диске; привязка к себе — отдельная точка монтирования,
# которой требуют check-host.sh шлюза и reports (данные демо-стенда не берегём)
for p in demo reports gateway; do
  install -d -o deploy -g deploy /srv/$p
  grep -q "^/srv/$p /srv/$p " /etc/fstab || echo "/srv/$p /srv/$p none bind 0 0" >>/etc/fstab
  mountpoint -q /srv/$p || mount /srv/$p
done
echo "готово: $(docker --version); $(docker compose version)"
