#!/usr/bin/env bash
# Подготовка A2 к прогону service-contract: пакеты, venv, образы. Скачивает из сети A2 (не с машины владельца).
set -Eeuo pipefail
cd ~/e2e-run
step() { printf '\n== %s  %s\n' "$(date +%T)" "$*"; }
step "apt: make, python3.12-venv (~5 МБ)"
dpkg -s make python3.12-venv >/dev/null 2>&1 || { sudo apt-get update -q && sudo apt-get install -y -q make python3.12-venv; }
step "venv e2e: pytest, httpx (~5 МБ)"
[ -x e2e/.venv/bin/pytest ] || { python3 -m venv e2e/.venv && e2e/.venv/bin/pip install -q pytest httpx; }
step "образ тестового сервера neral-e2e/fakehost:local (основа docker:29-dind, ~130 МБ)"
docker build -q -t neral-e2e/fakehost:local e2e/lib/fakehost
step "образ reports по SHA ветки (python:3.14-slim + Chrome headless ~110 МБ + apt)"
CHROME_DOWNLOAD=1 make -C reports build
step "образ входа caddy:2.11.7-alpine (~20 МБ)"
docker pull -q caddy:2.11.7-alpine
step "готово: $(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E 'fakehost|neral-reports|caddy:2' | tr '\n' ' ')"
