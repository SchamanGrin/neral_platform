# Neral e2e

Сквозные приёмочные тесты платформы Neral: модуль отчётов `neral-reports`, хост `neral-demo`,
Lab и связки между ними. Проверок шлюза `neral-gw` в монорепо нет: кода `gw/` тоже нет, старый
тестовый каталог gateway сюда не переносился. По зелёной приёмке задача считается готовой только
в границах реально существующих тестов.

Статус на 2026-12-08: рабочий набор проверок, не каркас. В монорепо есть `tests/reports/`
(report-engine, reports-service, author-workspace, service-contract), `tests/platform/`
(e2e-stand-a2, stand-speed, E03, lab-sandbox) и `tests/lab/b2-runtime/`; стенд временных ВМ —
[`stand/a2`](stand/a2/README.md), клиент Sandbox и reaper — [`stand/yc`](stand/yc/README.md).
Проверок шлюза в монорепо нет: кода `gw/` тоже нет, готовность шлюза e2e не подтверждает.

Запуск локальных тестов:

```bash
cd e2e
python -m venv .venv && .venv/bin/pip install -e .
.venv/bin/pytest tests/reports/report-engine -m local
```

Облачные/стендовые прогоны — через `stand/a2/stand.sh` (см. README стенда), а не с машины разработчика.
Для Lab: локальная Docker-приёмка L2 internal принята; внешний браузерный путь одного задания
принят в R (`06c9ad6`), но полная изоляция/C6 и внешний пилот не приняты, поэтому зелёный
e2e-набор не означает готовность Sandbox.

Правила для агентов — `AGENTS.md`.
