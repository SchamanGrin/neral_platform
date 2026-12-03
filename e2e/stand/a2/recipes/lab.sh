# shellcheck shell=bash
# Рецепт стенда для BI Lab (`lab/` монорепо): реализация не начата (только документы) — своего Makefile, Dockerfile
# и проверок нет. Функций build и check нет: шаг build пропускается (`build skip`), проверки — `check skip`.
# Когда у проекта появятся сборка и проверки — добавить их здесь, как в reports/gw/demo.
# Тестам задачи (tests/lab/<задача>) достаточно путей проектов, которые задаёт стенд (test_env в remote.sh).

# каталог регрессии lab в e2e (R17); пока тестов нет — run без --regression пропустит его со строкой skip
REG_DIR=tests/lab
