# Точка входа автоматизаций модуля. Окружение разработки собирается без скачивания, если пакеты есть локально:
# PyYAML и jsonschema — из системного Python, psycopg — из каталога колёс WHEELS. Первое скачивание пакетов —
# только по команде владельца (корневой AGENTS.md, «Стенд»).
PY ?= python3
WHEELS ?=

.PHONY: help venv test check

help:
	@echo "make venv [WHEELS=<каталог колёс>]  — окружение .venv и CLI .venv/bin/report"
	@echo "make test                           — модульные тесты"
	@echo "make check                          — модульные тесты и проверка, что модуль не знает хоста"

venv:
	$(PY) -m venv --system-site-packages .venv
	.venv/bin/pip install --quiet $(if $(WHEELS),--no-index --find-links $(WHEELS)) "psycopg[binary]==3.2.10"
	printf '#!%s\nimport sys\nsys.path.insert(0, "%s")\nfrom neral_reports.cli import main\nsys.exit(main())\n' \
	  "$(CURDIR)/.venv/bin/python" "$(CURDIR)" > .venv/bin/report
	chmod +x .venv/bin/report
	.venv/bin/report --help > /dev/null && echo "готово: .venv/bin/report"

test:
	$(PY) -m unittest discover -s tests -t . -q

check: test
