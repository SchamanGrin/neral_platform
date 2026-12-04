# shellcheck shell=bash
# Рецепт стенда для BI Lab (`lab/` монорепо). Функции вызываются в рабочем дереве проекта на ВМ (lab/).
# Платформенный runtime (B2): образы собираются на ВМ стенда, не на машине разработчика; проверки —
# только stdlib (unittest), без Docker и сети. Паролей и state здесь нет — тесты создают их во временном
# каталоге; интеграционный сценарий сам уничтожает стек (`lab.sh destroy --yes`), отказ cleanup виден.
#
# Запуск интеграции (ведущий, после ревью): каталог tests/lab/b2-runtime есть только в ветке neral-e2e,
# поэтому --tests обязателен; без него регрессия tests/lab не попадёт в набор (main её не содержит):
#   stand.sh run --task b2-runtime --repo lab=feature/b2-runtime --tests feature/b2-runtime --regression lab

# смена ветки в сессии (`clean -fdx`) сохраняет браузер runtime/build — его готовит build (тот же
# chrome-headless-shell, что у сквозных тестов страниц reports), скачивание повторяется только после потери
# KEEP (шаг build выполняется заново только при смене SHA)
KEEP=(runtime/build)

build() {
  # платформенные образы ВМ задания: загрузчик raw (B1 + clickhouse-driver), dbt (dbt-core + dbt-clickhouse)
  # и BI (два target одного Dockerfile: runtime — FastAPI + собранный нейтральный пример, builder — node +
  # предустановленные зависимости для offline-сборки frontend решения; npm ci/pip install — только здесь,
  # при сборке образа на ВМ стенда).
  # Сторонние образы compose (clickhouse, postgres, airflow, caddy) тянет шаг `pull` стенда по images.py —
  # он пропускает neral-lab/* (локальные теги), поэтому локальные образы pull не пытается.
  docker build -q -t "$(sed -n 's/^DBT_IMAGE=//p' runtime/.env.example)" -f runtime/images/Dockerfile.dbt .
  docker build -q -t "$(sed -n 's/^LOADER_IMAGE=//p' runtime/.env.example)" -f runtime/images/Dockerfile.loader .
  docker build -q -t "$(sed -n 's/^BI_BUILDER_IMAGE=//p' runtime/.env.example)" --target builder -f runtime/bi/Dockerfile .
  docker build -q -t "$(sed -n 's/^BI_IMAGE=//p' runtime/.env.example)" --target runtime -f runtime/bi/Dockerfile .
  # браузер для ОБЯЗАТЕЛЬНОЙ браузерной проверки BI (e2e/lib/chrome.py, CDP): та же закреплённая сборка
  # Chrome for Testing (версия + sha256 в reports/scripts/chrome.sh), что у сквозных тестов страниц reports.
  # Скачивание ~110 МБ — на ВМ стенда из сети A2 (на машине владельца запрещено); уже скачанный не повторяется
  # (chrome.sh проверяет sha256 и выходит). reports/ — сосед lab/ в монорепо; сборка — в runtime/build (KEEP).
  local reports
  reports=$(cd .. && pwd)/reports
  [[ -f $reports/scripts/chrome.sh ]] || { echo "lab: нет $reports/scripts/chrome.sh — браузер BI не подготовлен" >&2; return 1; }
  (cd "$reports" && CHROME_DOWNLOAD=1 bash scripts/chrome.sh) || return 1
  # копия (не перенос): build/ браузера reports остаётся его собственному рецепту
  mkdir -p runtime/build && rm -rf runtime/build/chrome-headless-shell-linux64 \
    && cp -a "$reports/build/chrome-headless-shell-linux64" runtime/build/ \
    && [[ -x runtime/build/chrome-headless-shell-linux64/chrome-headless-shell ]]
}

check() {
  # тесты внутренней логики рядом с кодом: данные/загрузчик B1 и команды/конфиги runtime B2
  (cd gen && python3 -m unittest test_retail_small) && (cd runtime && python3 -m unittest test_runtime)
}

# переменные окружения тестов: путь проекта (в монорепо тесты идут из e2e ветки, lab — соседний каталог).
# remote.sh test_env экспортирует их до запуска наборов — LAB_REPO читает e2e/tests/lab/b2-runtime.
test_env_vars() {
  echo "LAB_REPO=$PWD"
  # браузер обязательной браузерной проверки BI (готовит build): сборка закреплена reports/scripts/chrome.sh
  echo "REPORTS_CHROME=$PWD/runtime/build/chrome-headless-shell-linux64/chrome-headless-shell"
}
