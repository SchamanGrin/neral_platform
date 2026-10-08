#!/usr/bin/env bash
# Проверка машины перед выкаткой (выполняется на сервере: ssh … bash -s < deploy/check-host.sh).
# Машина готовится вручную по deploy/README.md; не соответствует — выкатка останавливается до изменений.
set -uo pipefail
DATA=/srv/reports
MIN_FREE_MB=${MIN_FREE_MB:-1024}
MIN_DOCKER=24
errs=()

if ! command -v docker >/dev/null; then
  errs+=("нет docker")
else
  v=$(docker version --format '{{.Server.Version}}' 2>/dev/null) || errs+=("docker недоступен пользователю $(id -un) (группа docker?)")
  [[ -n ${v:-} && ${v%%.*} -lt $MIN_DOCKER ]] && errs+=("docker $v старее $MIN_DOCKER")
  docker compose version >/dev/null 2>&1 || errs+=("нет docker compose (плагин v2)")
fi

if [[ ! -d $DATA ]]; then
  errs+=("нет каталога $DATA — подключите отдельный диск данных и смонтируйте его в $DATA")
else
  mountpoint -q "$DATA" || errs+=("$DATA — не отдельная точка монтирования (нужен отдельный диск данных)")
  [[ -w $DATA ]] || errs+=("нет прав записи в $DATA у пользователя $(id -un)")
  free=$(df -Pm "$DATA" | awk 'NR == 2 {print $4}')
  ((free >= MIN_FREE_MB)) || errs+=("мало места на $DATA: свободно ${free} МБ, нужно не меньше ${MIN_FREE_MB} МБ")
fi

if ((${#errs[@]})); then
  echo "машина не готова к выкатке:" >&2
  printf '  - %s\n' "${errs[@]}" >&2
  exit 1
fi
echo "машина готова: docker ${v:-?}, $DATA свободно ${free:-?} МБ"
