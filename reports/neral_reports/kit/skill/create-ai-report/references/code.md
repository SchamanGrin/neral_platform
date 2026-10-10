# Свой тул и свой блок

Код — исключение: сначала проверь, нельзя ли обойтись стандартным тулом (`report tools`) и своим запросом
(`queries.sql`), готовым блоком или графиком Vega-Lite. Свой тул или блок согласуй с человеком.

## Свой тул — `tools.py`

Нужен, когда расчёта нет среди стандартных: особая формула, несколько запросов, детализация по запросу модели.

```python
from neral_reports import tool, Query, Facts

@tool
def segment_detail(q: Query, segment: str, current: str, previous: str) -> Facts:
    """Изменение выручки по позициям сегмента между двумя периодами.

    Args:
        segment: сегмент.
        current: текущий период.
        previous: базовый период.
    """
    rows = q("by_item", segment=segment)          # только именованные запросы пакета
    cur = {r["item"]: r["amount"] for r in rows if r["period"] == current}
    prev = {r["item"]: r["amount"] for r in rows if r["period"] == previous}
    f = Facts()
    for item in sorted(set(cur) | set(prev)):
        f.add("item_delta." + item, (cur.get(item) or 0) - (prev.get(item) or 0), unit="rub")
    return f.table(rows, key=["period", "item"])  # у таблицы с числами — ключ строки
```

- Докстринг и `Args:` — описание тула для модели: пиши, что он считает и когда его звать.
- Аргументы — `str`, `int`, `float`, `bool`, `list[...]`, `Literal[...]`, `Optional[...]`.
- Данные — только через `q("<имя запроса>", ...)`: запросы из `queries.sql`, с параметром области.
- Числа в таблице становятся фактами; цифры в строковых ячейках — только в столбцах ключа.
- В `prepare` — `{as: детали, tool: segment_detail, args: {...}}`; для модели — имя в `tools`.
- Тул не ходит в сеть и не пишет файлы; ошибка тула — код `tool_error` в итоге черновика.

## Свой блок — `blocks/<имя>.js`

Нужен, когда готовых блоков и графиков не хватает (особая инфографика). В макете — `type: custom:<имя>`,
данные — `data`, числа — из фактов.

```js
export function render(el, data, ctx) {
  const v = document.createElement("div");
  v.textContent = ctx.format(data.fact);       // число — только из факта
  v.style.color = ctx.tokens("color-accent");  // цвета — из темы
  el.appendChild(v);
}
```

- `ctx.format(факт)` — число в формате отчёта; `ctx.tokens(имя)` — значение токена темы; `ctx.mm(n)` — мм в px.
- Без сети, без внешних библиотек; ошибка скрипта — `lint` `console_error`.
