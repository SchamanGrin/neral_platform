#!/bin/sh
# Ключи хоста, ключ выкатки из PUBKEY, sshd в фоне, затем dockerd с группой docker.
# DATA_DIR — каталог данных сервиса на отдельном диске (`/srv/<сервис>`), по умолчанию — шлюза.
set -eu
ssh-keygen -A >/dev/null
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
printf '%s\n' "$PUBKEY" > /home/deploy/.ssh/authorized_keys
chown deploy:deploy /home/deploy/.ssh/authorized_keys && chmod 600 /home/deploy/.ssh/authorized_keys
DATA_DIR="${DATA_DIR:-/srv/gateway}"
[ -d "$DATA_DIR" ] && chown deploy:deploy "$DATA_DIR"
/usr/sbin/sshd -e
exec dockerd-entrypoint.sh dockerd -G docker
