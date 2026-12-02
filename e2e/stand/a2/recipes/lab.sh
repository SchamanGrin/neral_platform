# shellcheck shell=bash
# Рецепт стенда для BI Lab (`lab/` монорепо). Сборки образов проекта нет — шаг build пропускается
# (`build skip`). prepare ставит на ВМ venv с clickhouse-driver, check — живой прогон загрузчика
# retail_small на ClickHouse (issue #8, блок 2): контейнер clickhouse-server, генерация seed 1 и 2,
# серия замен seed1→seed2→seed2→seed1 одной базой, отпечатки содержимого и метрики SQL против
# metrics.py. Детали — lab/gen/b1_live.py и e2e/tests/lab/b1_case/test_b1_live.py.
# Тестам задачи (tests/lab/<задача>) достаточно путей проектов, которые задаёт стенд (test_env).

# каталог регрессии lab в e2e (R17); пока тестов нет — run без --regression пропустит его со строкой skip
REG_DIR=tests/lab

# venv с clickhouse-driver переживает смену ветки в сессии: prepare в круге test не вызывается
KEEP=(.venv)

prepare() {
  python3 -m venv .venv
  .venv/bin/pip install -q clickhouse-driver==0.2.9
  .venv/bin/python -c "import clickhouse_driver; print('clickhouse-driver', clickhouse_driver.__version__)"
}

check() {
  .venv/bin/python gen/b1_live.py
}
