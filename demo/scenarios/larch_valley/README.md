# Larch Valley Golf & Resort

Демосценарий Neral demo platform (`scenarios/larch_valley/`, адрес `/larch-valley/`). Скелет создан `neral new` из
`scenarios/_template`: мини-сеть магазинов — сеть → регион → магазин, 24 месяца, выручка, чеки, средний чек,
сюжет «Юг падает во втором году»; страница — карточки метрик с переключателем периода. Замените модель, витрины,
функции, страницу и проверки по брифу.

> Все данные сценария синтетические и созданы исключительно для демонстрационных целей.

```bash
docker compose run --rm gen neral build larch_valley     # сборка на staging → проверки → подмена (секунды)
docker compose run --rm gen neral verify larch_valley    # проверки по рабочим схемам
docker compose run --rm gen python -m pytest -q scenarios/larch_valley
docker compose up -d --build web                # страница web/index.tsx попадает на сайт только с пересборкой
docker compose run --rm gen neral smoke larch_valley     # страница, конфиг, образцы вызовов функций — 200, время в отчёт
docker compose run --rm e2e -g larch_valley              # браузер: общие проверки платформы и tests/e2e сценария
```

| Файл | Что в нём |
| --- | --- |
| `BRIEF.md` | бриф: назначение, роли, метрики, сюжеты (шаблон — `.claude/skills/create-demo-scenario/brief-template.md`) |
| `scenario.yaml` | манифест: SQL-части (`marts`, `functions`), функции для страницы (`api`), образцы вызовов (`smoke`), декларативные проверки сюжетов (`checks`) |
| `config.yaml` | параметры модели |
| `dashboard.yaml` | конфиг страницы: название, дисклеймер (обязательны платформе), метрики, периоды |
| `generator/` | `model.py` — модель; `hooks.py` — интерфейс для платформы |
| `sql/` | `raw.sql` — сырой слой; `marts.sql` — витрины; `interfaces.sql` — `metric_values` (контракт проверок `expect_kpi`, `rollup`) и функция страницы `summary` |
| `web/` | `index.tsx` — страница сценария; `styles.css` — её стили; `theme.json` — токены темы; `overrides.css` — правки без пересборки |
| `tests/` | unit-тесты модели; `e2e/page.spec.ts` — браузерный тест страницы; `visual/` — скриншоты-эталоны (пишет `docker compose run --rm e2e`) |

## Страница сценария

`web/index.tsx` — default-экспорт получает `client` из `@platform`: `client.config()` — `dashboard.yaml` собранной
версии, `client.fn(имя, параметры)` — функция витрины из `scenario.yaml → api`, `client.file(путь)` — файл выгрузки
`hooks.export`. Образец здесь — карточки по функции `summary`; дашборд с картой, фильтрами и drill-down —
`scenarios/aurevia/web` (копировать и адаптировать можно, импортировать — нет). Страница попадает на сайт после
`docker compose up -d --build web`.
