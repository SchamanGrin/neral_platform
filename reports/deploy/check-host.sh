#!/usr/bin/env bash
# Проверка машины перед выкаткой (выполняется на сервере: ssh … DATA_DIR=… bash -s < deploy/check-host.sh).
# Машину готовит площадка (neral-devops contract.md); сервис проверяет только то, без чего не встанет: Docker и compose,
# каталог данных DATA_DIR на запись и свободное место. Не готова — выкатка останавливается до изменений на машине.
set -uo pipefail
DATA=${DATA_DIR:?не задан DATA_DIR}
MIN_FREE_MB=${MIN_FREE_MB:-1024}
MIN_DOCKER=29
MIN_COMPOSE=5
errs=()

if ! command -v docker >/dev/null; then
  errs+=("нет docker")
else
  v=$(docker version --format '{{.Server.Version}}' 2>/dev/null) || errs+=("docker недоступен пользователю $(id -un) (группа docker?)")
  [[ -n ${v:-} && ${v%%.*} -lt $MIN_DOCKER ]] && errs+=("docker $v старее $MIN_DOCKER")
  if cv=$(docker compose version --short 2>/dev/null); then
    cv=${cv#v}
    [[ ${cv%%.*} -lt $MIN_COMPOSE ]] && errs+=("docker compose $cv старее $MIN_COMPOSE")
  else
    errs+=("нет docker compose (плагин v2)")
  fi
fi

if [[ ! -d $DATA ]]; then
  errs+=("нет каталога данных $DATA (DATA_DIR) — его готовит площадка")
else
  [[ -w $DATA ]] || errs+=("нет прав записи в $DATA (DATA_DIR) у пользователя $(id -un)")
  free=$(df -Pm "$DATA" | awk 'NR == 2 {print $4}')
  ((free >= MIN_FREE_MB)) || errs+=("мало места в $DATA (DATA_DIR): свободно ${free} МБ, нужно не меньше ${MIN_FREE_MB} МБ")
fi

if ((${#errs[@]})); then
  echo "машина не готова к выкатке:" >&2
  printf '  - %s\n' "${errs[@]}" >&2
  exit 1
fi
echo "машина готова: docker ${v:-?}, compose ${cv:-?}, $DATA свободно ${free:-?} МБ"
