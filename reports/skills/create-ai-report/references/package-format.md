# Формат пакета отчёта 1.0 — справка

Полные схемы — `neral_reports/schemas/report.schema.json` и `dataset.schema.json` в модуле.

## Файлы

| Файл | Обязателен | Что в нём |
| --- | --- | --- |
| `report.yaml` | да | паспорт: входы, область, модель, тулы, расчёты, выводы, макет, проверки, случаи, тема |
| `dataset.yaml` | да | данные: наборы и поля, показатели, период, область |
| `methodology.md` | да | для кого отчёт, методика, инструкция модели |
| `queries.sql` | нет | свои запросы: `-- name: <имя>`, параметры `:имя`, обязательно `:scope_*` |
| `tools.py` | нет | свои тулы `@tool` |
| `theme.tokens.json`, `print.css`, `charts/`, `blocks/`, `fonts/`, `assets/` | нет | оформление |

Любой из `report.yaml` / `dataset.yaml` может начинаться с `extends: <путь к файлу другого пакета>`: словари
сливаются, списки заменяются, `null` удаляет ключ.

## report.yaml (пример)

```yaml
format_version: "1.0"
id: sales_change
title: Изменение продаж
source: {adapter: postgres, consistency: strict}
params:
  type: object
  required: [current, previous]
  properties:
    current: {type: string, examples: ["2026-02"]}
    previous: {type: string, examples: ["2026-01"]}
scope:
  type: object
  properties: {scope_tenant: {type: string}}
model:
  id: <модель>
  provider: {order: [<провайдер>], allow_fallbacks: false, require_parameters: true, data_collection: deny, zdr: true}
  temperature: 0
  seed: 1                       # только если провайдер поддерживает seed (у Claude на ZDR — нет)
  # parallel_tool_calls: false  # только если провайдер поддерживает; иначе маршрутизация отказывает (404)
tools: [compare, decompose]
prepare:
  - {as: total, tool: compare, args: {metric: amount, current: "${params.current}", previous: "${params.previous}"}}
  - {as: by_segment, tool: decompose,
     args: {metric: amount, by: [segment], method: additive, current: "${params.current}", previous: "${params.previous}"}}
claims:
  kinds:
    change: {$preset: change}
    driver: {$preset: driver}
  rules:
    keep_driver: {predicates: [{sign: {fact: 0, equals: up}}]}
layout:
  extends: module:standard
```

Факты расчётов доступны макету по ссылке `<as>.<ключ>`: `total.delta`, `by_segment.contrib.A`.

## Ключи фактов стандартных тулов

| Тул | Ключи |
| --- | --- |
| `compare` | `current`, `previous`, `delta`, `delta_pct` |
| `decompose` | `delta`; `additive` — `contrib.<элемент>`, `share.<элемент>`; `kitagawa` — `mix`, `rate`; `lmdi` — `effect.<множитель>` |
| `top_contributors` | `contrib.<элемент>`, `share.<элемент>`, `rank_up.<элемент>`, `rank_down.<элемент>` |
| `trend` | `direction`, `slope`, `acceleration` |

## Свой тул

```python
from neral_reports import tool, Query, Facts

@tool
def segment_detail(q: Query, segment: str, current: str, previous: str) -> Facts:
    """Изменение по позициям сегмента.

    Args:
        segment: сегмент.
        current: текущий период.
        previous: базовый период.
    """
    rows = q("by_item", segment=segment)          # только именованные запросы пакета
    f = Facts()
    ...
    return f.table(rows, key=["period", "item"])  # у таблицы с числами — ключ строки
```

Аргументы — `str`, `int`, `float`, `bool`, `list[...]`, `Literal[...]`, `Optional[...]`. Числа в таблице становятся
фактами; цифры в строковых ячейках — только в столбцах ключа.

## Блоки макета

`text`, `heading`, `kpi`, `number`, `table` (`refs` или `table: <as>`), `chart` (`props.preset`: `bar`, `line`,
`waterfall`, `stacked`, `scatter` — или `props.spec`: имя из `charts/`), `methodology`, `image`, `page_break`,
`custom:<имя>`. У блока можно задать `id` и `style.class`.
