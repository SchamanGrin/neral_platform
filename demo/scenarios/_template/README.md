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
| `web/` | `theme.json` — токены темы; `overrides.css` — стили; `widgets/<type>/index.tsx` — своя отрисовка виджета |
| `tests/` | unit-тесты модели |
