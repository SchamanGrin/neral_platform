# __TITLE__

Демосценарий Neral demo platform (`scenarios/__ID__/`, адрес `/__SLUG__/`). Скелет создан `neral new` из
`scenarios/_template`: мини-сеть магазинов — сеть → регион → магазин, 24 месяца, выручка, чеки, средний чек,
сюжет «Юг падает во втором году». Замените модель, витрины, дашборд и проверки по брифу.

> Все данные сценария синтетические и созданы исключительно для демонстрационных целей.

```bash
docker compose run --rm gen neral build __ID__     # сборка на staging → проверки → подмена (секунды)
docker compose run --rm gen neral verify __ID__    # проверки по рабочим схемам
docker compose run --rm gen python -m pytest -q scenarios/__ID__
```

| Файл | Что в нём |
| --- | --- |
| `BRIEF.md` | бриф: назначение, роли, метрики, сюжеты (шаблон — `.claude/skills/create-demo-scenario/brief-template.md`) |
| `scenario.yaml` | манифест и декларативные проверки сюжетов |
| `config.yaml` | параметры модели |
| `dashboard.yaml` | метрики, фильтры, views, виджеты (без карты: `table`) |
| `generator/` | `model.py` — модель; `hooks.py` — интерфейс для платформы |
| `sql/` | `raw.sql` — сырой слой; `marts.sql` — витрины; `interfaces.sql` — `metric_values` |
| `web/` | `index.tsx` — страница сценария; `styles.css` — её стили; `theme.json` — токены темы; `overrides.css` — правки без пересборки |
| `tests/` | unit-тесты модели; `e2e/*.spec.ts` — браузерные тесты сюжетов; `visual/` — скриншоты-эталоны (пишет `docker compose run --rm e2e`) |

## Страница сценария

`web/index.tsx` — default-экспорт получает `client` из `@platform`: `client.config()` — `dashboard.yaml` собранной
версии, `client.fn(имя, параметры)` — функция витрины из `scenario.yaml → api`, `client.file(путь)` — файл выгрузки
`hooks.export`. Образец здесь — карточки по функции `summary`; дашборд с картой, фильтрами и drill-down —
`scenarios/aurevia/web` (копировать и адаптировать можно, импортировать — нет). Страница попадает на сайт после
`docker compose up -d --build web`.
