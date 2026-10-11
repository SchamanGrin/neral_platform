# Вид отчёта: макет, тема, `print.css`, графики, `lint`

Оформление — слоями, от общего к частному: тема модуля → токены пакета `theme.tokens.json` → `print.css` пакета →
свои графики `charts/` и блоки `blocks/`. Лист — A4. Готовые макеты, блоки и тема — `report presets`.

## Макет — `layout` в `report.yaml`

```yaml
layout:
  sections:
    - slot: summary
      title: Итог
      required: true
      blocks:
        - {id: kpi_total, type: kpi, ref: total.current}
        - {type: kpi, ref: total.delta}
        - {type: text}
    - slot: drivers
      title: Факторы
      blocks:
        - {type: chart, refs: [total.previous, total.current], props: {preset: bar}}
        - {type: table, refs: [by_region.delta]}
        - {type: text}
```

- Без `layout` — готовый макет `standard` (итог, подробности, расчёты, методика).
- Абзацы модели попадают в блоки `text` своего раздела (`slot`); числа в `kpi`, `number`, `table`, `chart` — по
  ссылкам на факты: `ref` / `refs` — точные ключи `<as>.<ключ>` (список — `facts.json` черновика), `table: <as>` —
  таблица фактов шага. Ссылаться на элементы данных по имени (`by_region.contrib.Север`) — зашивать данные.
- `id` блока — его имя в `lint` и в `print.css` (`[data-block-id="kpi_total"]`). Дай `id` всем блокам, которые
  оформляешь.
- `page_break` — новый лист; `columns` — блоки в колонках.

## Тема — `theme.tokens.json`

Токены в формате DTCG переопределяют тему модуля: `color.ink`, `color.accent`, `color.up`, `color.down`,
`font.body`, `size.text`, `size.kpi`, `size.margin`. В CSS они — переменные `--nr-<путь через дефис>`.

```json
{"color": {"$type": "color", "accent": {"$value": "#0b6e4f"}}}
```

## `print.css`

Любой CSS поверх темы. Селекторы — `[data-block-id="<id>"]`, `[data-block-type="kpi"]`. Не задавай фиксированную
высоту блокам с текстом (`clipped`), не подключай внешние шрифты и картинки по сети (`external_request`) — кладите
их в `fonts/`, `assets/`.

## Графики

Готовые: `props.preset` — `bar`, `line`, `waterfall`, `stacked`, `scatter`. Свой — Vega-Lite в
`charts/<имя>.vl.json`, в блоке `props.spec: <имя>`; данные графика — факты блока (`refs`), не свои числа.

## `lint` — проверка вёрстки листов

`report draft` проверяет каждый лист и кладёт итог в `result.json` → `lint`: правило, id блока, лист, подсказка.
**Ошибки** — работа не закончена:

| Правило | Что значит | Как чинить |
| --- | --- | --- |
| `overflow` | блок выходит за поле листа | уменьши блок, разбей таблицу, убери фиксированную высоту |
| `clipped` | содержимое обрезано | убери `height` / `overflow: hidden` |
| `overlap` | блок налезает на соседний | убери абсолютное позиционирование, отрицательные отступы |
| `off_page` | блок за пределами листа | проверь ширину и отступы |
| `contrast` | контраст текста < 4,5 : 1 | затемни текст или осветли фон в токенах |
| `empty_page` | пустой лист | убери лишний `page_break` |
| `orphan_heading` | заголовок последний на листе | `page_break` перед разделом или короче раздел выше |
| `external_request` | лист ходит в сеть | шрифты и картинки — файлами пакета |
| `console_error` | ошибка скрипта (свой блок, график) | смотри текст ошибки, чини код блока |
| `font_fallback` | шрифт не загрузился, подставлен другой | положи шрифт в `fonts/` и подключи в `print.css` |

**Предупреждение** `unverified_number` — на листе число, которого нет среди фактов. Выводи числа из фактов (в
своём блоке — `ctx.format(факт)`) или, если число законно (номер раздела, год в подписи), подтверди его в
`methodology.md`, раздел «Принятые предупреждения», с причиной.

## Цикл

После правки — `report draft`; открой PNG только тех листов, где есть замечания (`pages/page-<k>.png` в
`.report/drafts/<n>/`). Сделай листы такими, какие не стыдно распечатать: выравнивание, воздух, читаемые таблицы.
