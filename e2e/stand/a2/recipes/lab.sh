# shellcheck shell=bash
# Рецепт стенда для BI Lab (`lab/` монорепо). Функции вызываются в рабочем дереве проекта на ВМ (lab/).
# Платформенный runtime (B2): образы собираются на ВМ стенда, не на машине разработчика; проверки —
# только stdlib (unittest), без Docker и сети. Паролей и state здесь нет — тесты создают их во временном
# каталоге; интеграционный сценарий сам уничтожает стек (`lab.sh destroy --yes`), отказ cleanup виден.
#
# Запуск интеграции (ведущий, после ревью): каталог tests/lab/b2-runtime есть только в ветке neral-e2e,
# поэтому --tests обязателен; без него регрессия tests/lab не попадёт в набор (main её не содержит):
#   stand.sh run --task b2-runtime --repo lab=feature/b2-runtime --tests feature/b2-runtime --regression lab

# каталог регрессии lab в e2e (тесты B2 — tests/lab/b2-runtime)
REG_DIR=tests/lab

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
}

check() {
  # тесты внутренней логики рядом с кодом: данные/загрузчик B1 и команды/конфиги runtime B2
  (cd gen && python3 -m unittest test_retail_small) && (cd runtime && python3 -m unittest test_runtime)
}

# переменные окружения тестов: путь проекта (в монорепо тесты идут из e2e ветки, lab — соседний каталог).
# remote.sh test_env экспортирует их до запуска наборов — LAB_REPO читает e2e/tests/lab/b2-runtime.
test_env_vars() {
  echo "LAB_REPO=$PWD"
}
