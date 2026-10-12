# shellcheck shell=bash
# Рецепт стенда для neral-reports (R15): окружение, образ, проверки PR — цели Makefile проекта.
# Функции вызываются в рабочем дереве проекта на ВМ; нет функции — шаг пропускается (skip).

# смена ветки в сессии (`clean -fdx`) сохраняет браузер сборки (build/) — его тянет только `make build`
KEEP=(build)

prepare() {
  # PyYAML, jsonschema и cryptography venv берёт из системного Python (--system-site-packages)
  "${APT[@]}" install python3-yaml python3-jsonschema python3-cryptography
  make venv WHEELS=
}

build() {
  # браузер образа скачивается на ВМ (сеть A2), не на машине разработчика
  CHROME_DOWNLOAD=1 make build REPORTS_TAG="$(scripts/tag.sh)"
}

check() {
  make check
}

# переменные окружения тестов: тег собранного образа и браузер сквозных тестов страниц
test_env_vars() {
  echo "REPORTS_TAG=$(scripts/tag.sh)"
  echo "REPORTS_CHROME=$PWD/build/chrome-headless-shell-linux64/chrome-headless-shell"
}
