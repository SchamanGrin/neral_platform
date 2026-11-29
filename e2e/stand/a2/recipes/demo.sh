# shellcheck shell=bash
# Рецепт стенда для neral-demo (R15): своего Makefile нет — собственное развёртывание проекта и его проверки.
# Функции вызываются в рабочем дереве проекта на ВМ. Пароли одноразового .env генерирует deploy.sh и не печатает;
# .env и вывод `docker compose config` в итоги не попадают.
# Сессия отладки: смена ветки (`clean -fdx`) сохраняет .env (пароли работающей базы) и данные; шага reset нет —
# данные базы развёртывания круги не откатывают.

KEEP=(.env web/data logs)

build() {
  # .env со случайными паролями, образы, данные всех сценариев (Ауревия ~12 мин), права web, запуск web
  ./deploy.sh
  # образ браузерных тестов (Playwright, ~1,5 ГБ)
  docker compose --profile tools build e2e
}

check() {
  local rc=0
  echo "== pytest (gen)"
  docker compose --profile tools run --rm -T gen python -m pytest -q || rc=1
  echo "== Playwright (e2e)"
  docker compose --profile tools run --rm -T e2e || rc=1
  if [[ -d core/e2e/results/report ]]; then
    mkdir -p "$HOME/run/out/check"
    cp -r core/e2e/results/report "$HOME/run/out/check/playwright-report"
  fi
  return $rc
}
