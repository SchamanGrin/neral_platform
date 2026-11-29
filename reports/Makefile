# Точка входа модуля для человека и CI (спека reports-service R34): цели — тонкие, логика — в scripts/ и deploy/.
# Окружение разработки собирается без скачивания, если пакеты есть локально: PyYAML, jsonschema и cryptography — из
# системного Python, psycopg и пакеты сервиса — из каталога колёс WHEELS (по умолчанию wheels/, если он есть).
# Сборка образов и первое скачивание образов и пакетов (build, check, pin, CHROME_DOWNLOAD=1) — только по команде
# владельца (корневой AGENTS.md, «Стенд»).
SHELL := /bin/bash
PY ?= python3
WHEELS ?= $(if $(wildcard wheels/*.whl),wheels,)
SERVICE_PKGS = starlette==1.7.0 uvicorn==0.54.0 anyio==4.15.1 h11==0.16.0 typing_extensions==4.16.0
export COMPOSE_PROJECT_NAME ?= neral-reports
export REPORTS_TAG ?= $(shell scripts/tag.sh)

.PHONY: help venv test check up down clean logs smoke migrate restore publish build deploy pin author-wheel

help: ## перечислить цели
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-12s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

venv: ## окружение .venv: CLI .venv/bin/report и сервис .venv/bin/reports-service (WHEELS=<каталог колёс>)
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

author-wheel: ## колесо CLI автора и архив скилла в dist/ (то же, что раздаёт сервис на /author/)
	$(if $(wildcard .venv/bin/reports-service),.venv/bin/reports-service,$(PY) -m neral_reports_service.cli) author-wheel --out dist

test: ## модульные тесты (в .venv, если он есть)
	$(if $(wildcard .venv/bin/python),.venv/bin/python,$(PY)) -m unittest discover -s tests -t . -q

check: ## все проверки PR: модуль не знает хоста, модульные тесты, shell, Dockerfile, compose, мониторинг, workflow, миграции, OpenAPI
	@scripts/check.sh

up: ## поднять локальный стенд (нужен образ — make build)
	@scripts/local.sh up

down: ## остановить локальный стенд, данные сохраняются
	@scripts/local.sh down

clean: ## удалить локальный стенд вместе с данными
	@scripts/local.sh clean

logs: ## журналы локального стенда
	@scripts/local.sh logs

smoke: ## дымовые проверки локального стенда
	@scripts/local.sh test

migrate: ## снимок базы в S3 (если есть новые миграции) и миграции локального стенда
	@scripts/local.sh migrate

restore: ## восстановить снимок в базу стенда: make restore SNAPSHOT=snapshots/<ключ>
	@scripts/local.sh restore "$(SNAPSHOT)"

publish: ## опубликовать пакеты каталога инсталляции (REPORTS_URL, REPORTS_KEY; по умолчанию — стенд)
	@scripts/publish.sh

build: ## собрать образ neral-reports/service:$(REPORTS_TAG) (браузер — scripts/chrome.sh)
	@scripts/chrome.sh
	docker build --build-arg VERSION=$(REPORTS_TAG) -t neral-reports/service:$(REPORTS_TAG) .

deploy: ## выкатка на сервер (CI; окружение — deploy/README.md)
	@deploy/deploy.sh

pin: ## закрепить сторонние образы по digest в compose, Dockerfile и скриптах
	@scripts/tools.sh pin
