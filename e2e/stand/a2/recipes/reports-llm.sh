# shellcheck shell=bash
# Рецепт стенда для neral-reports-llm (R15): образ шлюза и проверки PR — цели Makefile проекта.
# Инструменты проверок (Go, shellcheck, hadolint, promtool) — в контейнерах проекта, пакетов хоста не нужно.
# Тесты задачи собирают свои образы сами (GATEWAY_REPO задаёт стенд); build здесь прогревает слои и модули Go.

build() {
  make build GATEWAY_TAG="$(scripts/tag.sh)"
}

check() {
  make check
}

# переменные окружения тестов: тег собранного образа
test_env_vars() {
  echo "GATEWAY_TAG=$(scripts/tag.sh)"
}
