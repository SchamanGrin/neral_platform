# Neral e2e

Сквозные приёмочные тесты платформы Neral: шлюз `neral-reports-llm`, модуль отчётов `neral-reports`, хост
`neral-demo` и связки между ними. По зелёной приёмке задача считается готовой.

Статус: каркас (2026-10-07). Первая задача — `infra-deploy` шлюза (`tests/gateway/infra-deploy/`).

Запуск (после появления тестов):

```bash
python -m venv .venv && .venv/bin/pip install -e .
GATEWAY_REPO=../reports-llm GATEWAY_URL=https://localhost .venv/bin/pytest tests/gateway -m "local"
```

Правила для агентов — `AGENTS.md`.
