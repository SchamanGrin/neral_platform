# Neral reports

Модуль AI-отчётов для BI: по кнопке на дашборде формирует подробный отчёт с выводами на основании данных экрана —
страница, готовая к печати в PDF, с правкой и версиями. Все числа считает код, модель пишет выводы со ссылками на них.

Статус: спецификация 1.7 утверждена (2026-10-07) — `docs/spec.md`. Код есть в монорепо:
механизм `neral_reports/`, сервис `neral_reports_service/`, миграции, `service/openapi.yaml` и
`Makefile`; задачи `report-engine`, `reports-service`, `author-workspace` влиты (2026-10-08…11),
их протоколы и решения — `tasks/*/README.md`. Шлюз — отдельный компонент `gw/` (Bifrost); его
готовность этим README не подтверждается — кода в `gw/` нет.

Связанные компоненты монорепо: `demo/` — первый хост (`neral-demo`), `gw/` — LLM-шлюз (`neral-gw`).
Актуальная готовность проверяется по коду, `tests/` и issue, а не по одной строке статуса.

## Автор отчёта

Отчёт собирает автор (аналитик с агентом) в своём рабочем пространстве — без доступа к базе: данные, черновик,
проверка вёрстки и публикация идут через сервис по ключу автора.

1. CLI и скилл — со страницы сервиса `/author/` (колесо `neral_reports-<версия>-py3-none-any.whl`, `uv tool install`
   или `pip install`; зависимости — только PyYAML и jsonschema).
2. `report init <каталог> --api <адрес> --installation <id>` — рабочее пространство и комплект знаний агента
   (`AGENTS.md`, скилл `create-ai-report`, образцы); `report login` — ключ автора из stdin.
3. `report sources` / `tables` / `profile` → `report new <id> --table <схема.таблица>` → правка пакета →
   `report draft` (итог и PNG листов — `.report/drafts/<n>/`) → `report open` → `report publish`.

Ключи авторов — раздел `authors` конфига инсталляции; колесо для раздачи вне сервиса — `make author-wheel`.
Спецификация — `tasks/author-workspace/spec.md`; контракт сервиса — `service/openapi.yaml` (1.1.0).
