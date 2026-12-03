# shellcheck shell=bash
# Рецепт стенда для BI Lab (`lab/` монорепо). Сборки образов проекта нет — шаг build пропускается
# (`build skip`). Проверки `check` двух видов: обычный lab-check — лёгкий локальный unit-check
# (python3 -m unittest, без docker и сети, ставится на любой задаче lab); живой прогон B1
# (контейнер clickhouse-server, генерация seed 1 и 2, замены seed1→seed2→seed2→seed1 одной базой
# lab/gen/loader.py, отпечатки содержимого и метрики SQL против metrics.py — lab/gen/b1_live.py)
# выполняется только когда задача названа явно: STAND_TASK=b1-live (задаёт stand.sh), для него же
# prepare ставит venv с clickhouse-driver. Детали — e2e/tests/lab/b1_case/test_b1_live.py.
# Тестам задачи (tests/lab/<задача>) достаточно путей проектов, которые задаёт стенд (test_env).

# каталог регрессии lab в e2e (R17); пока тестов нет — run без --regression пропустит его со строкой skip
REG_DIR=tests/lab

# venv с clickhouse-driver переживает смену ветки в сессии: prepare в круге test не вызывается
KEEP=(.venv)

# живой прогон B1 — только явно выбранная задача b1-live (задаётся stand.sh --task)
is_b1_live() { [[ ${STAND_TASK:-} == b1-live ]]; }

prepare() {
  if is_b1_live; then
    python3 -m venv .venv
    .venv/bin/pip install -q clickhouse-driver==0.2.9
    .venv/bin/python -c "import clickhouse_driver; print('clickhouse-driver', clickhouse_driver.__version__)"
  fi
}

check() {
  if is_b1_live; then
    .venv/bin/python gen/b1_live.py
  else
    python3 -m unittest discover -s gen -p 'test_*.py'
  fi
}
