#!/bin/sh
# Ключи хоста, ключ выкатки из PUBKEY, sshd в фоне, затем dockerd с группой docker.
set -eu
ssh-keygen -A >/dev/null
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
printf '%s\n' "$PUBKEY" > /home/deploy/.ssh/authorized_keys
chown deploy:deploy /home/deploy/.ssh/authorized_keys && chmod 600 /home/deploy/.ssh/authorized_keys
[ -d /srv/gateway ] && chown deploy:deploy /srv/gateway
/usr/sbin/sshd -e
exec dockerd-entrypoint.sh dockerd -G docker
