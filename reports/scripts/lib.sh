#!/usr/bin/env bash
# Общие функции скриптов: сообщения, ожидание здоровья сервисов compose. Подключается через source.

die() {
  echo "ошибка: $*" >&2
  exit 1
}

info() { echo "$*" >&2; }

# compose_wait <compose…> — ждать, пока все долгоживущие сервисы проекта станут healthy (или running без проверки
# здоровья); одноразовые (migrate) должны завершиться с 0. Таймаут — WAIT_TIMEOUT (по умолчанию 180 с).
compose_wait() {
  local deadline=$((SECONDS + ${WAIT_TIMEOUT:-180})) bad
  while ((SECONDS < deadline)); do
    bad=$("$@" ps -a --format '{{.Service}} {{.State}} {{.Health}} {{.ExitCode}}' |
      awk '$1 == "migrate" { if ($2 == "exited" && $NF != "0") print; next }
           $2 != "running" || ($3 != "" && $3 != "healthy" && $3 != "0") { print }')
    [[ -z $bad ]] && return 0
    sleep 3
  done
  info "сервисы не стали здоровыми за ${WAIT_TIMEOUT:-180} с:"
  info "$bad"
  return 1
}
