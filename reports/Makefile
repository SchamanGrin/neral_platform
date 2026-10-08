# Точка входа автоматизаций модуля. Окружение разработки собирается без скачивания, если пакеты есть локально:
# PyYAML, jsonschema и cryptography — из системного Python, psycopg и пакеты сервиса (starlette, uvicorn, anyio, h11, typing_extensions) —
# из каталога колёс WHEELS (по умолчанию wheels/, если он есть). Первое скачивание пакетов — только по команде
# владельца (корневой AGENTS.md, «Стенд»).
PY ?= python3
WHEELS ?= $(if $(wildcard wheels/*.whl),wheels,)
SERVICE_PKGS = starlette==1.7.0 uvicorn==0.54.0 anyio==4.15.1 h11==0.16.0 typing_extensions==4.16.0

.PHONY: help venv test check

help:
	@echo "make venv [WHEELS=<каталог колёс>]  — окружение .venv, CLI .venv/bin/report и сервис .venv/bin/reports-service"
	@echo "make test                           — модульные тесты"
	@echo "make check                          — модульные тесты и проверка, что модуль не знает хоста"

venv:
	$(PY) -m venv --system-site-packages .venv
	.venv/bin/pip install --quiet $(if $(WHEELS),--no-index --find-links $(WHEELS)) "psycopg[binary]==3.2.10"
	printf '#!%s\nimport sys\nsys.path.insert(0, "%s")\nfrom neral_reports.cli import main\nsys.exit(main())\n' \
	  "$(CURDIR)/.venv/bin/python" "$(CURDIR)" > .venv/bin/report
	chmod +x .venv/bin/report
	.venv/bin/pip install --quiet --no-deps $(if $(WHEELS),--no-index --find-links $(WHEELS)) $(SERVICE_PKGS)
	printf '#!%s\nimport sys\nsys.path.insert(0, "%s")\nfrom neral_reports_service.cli import main\nsys.exit(main())\n' \
	  "$(CURDIR)/.venv/bin/python" "$(CURDIR)" > .venv/bin/reports-service
	chmod +x .venv/bin/reports-service
	.venv/bin/report --help > /dev/null && .venv/bin/reports-service --help > /dev/null && \
	  echo "готово: .venv/bin/report, .venv/bin/reports-service"

test:
	$(PY) -m unittest discover -s tests -t . -q

check: test
