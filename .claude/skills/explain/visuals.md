# Визуализации

Картинка нужна, когда она показывает механизм, который читателю иначе пришлось бы собирать из текста: куда идут
данные, кто с кем говорит, что меняется между вариантами, через какие состояния проходит запрос, куда уходит время.
Если фраза скажет быстрее — пиши фразу. Ориентир: в справке 1–4 фигуры, по одной на главную мысль.

## Что рисовать

| Читатель спрашивает | Визуализация | Блок |
| --- | --- | --- |
| Из чего состоит, кто с кем работает | карта системы: люди, наша система, внешние системы, граница (уровень «контекст» C4) | SVG «контекст» |
| Что происходит по шагам между частями | диаграмма последовательности | SVG «последовательность» |
| Как идут данные, без ветвлений | поток из блоков с подписанными стрелками | `.flow` или SVG «поток» |
| Чем отличаются варианты / что меняем | было и стало рядом, в одной раскладке; меняющееся ребро выделено | SVG «было / стало», `.compare` |
| Через какие состояния проходит объект, где он застревает | машина состояний | SVG «состояния» |
| Что делает пользователь | шаги пути | `ol.steps` |
| Что и когда произошло (сбой, ход задачи) | лента времени | `.timeline` |
| Куда уходит время / деньги, сколько было и сколько станет | столбики с общим масштабом, составной столбик | `.bars` |
| Какой вариант выбрать по двум осям | матрица 2×2 (цена × эффект, вероятность × ущерб) | `.matrix` |
| Сравнение вариантов по многим признакам | таблица с маркерами `.yes` / `.no` / `.part` | `table` |
| Где мы в процессе | полоса этапов | `.stages` |

## Правила

- **Рисуй механизм, а не названия.** Коробка «кэш» говорит меньше текста; путь запроса через кэш и стрелка, которая
  исчезает без него, — больше. Показывай то, на чём держится вывод, остальное убирай.
- **Сравнение — это разница на картинке.** Варианты рисуются в одной раскладке, чтобы глаз видел одно изменившееся
  ребро или блок; добавленное — `.add`, убранное — `.del`, обсуждаемое — `.key`.
- **Подписывай стрелки** глаголом: «пишет», «читает раз в 30 с», «возвращает ошибку». Стрелка без подписи — «как-то
  связано». Легенда — только если одно обозначение повторяется.
- **Одна фигура — одна мысль.** `<figure>` + `<figcaption>`, где сказано, что видно на картинке; тот же текст — в
  `aria-label` у `<svg role="img">`.
- **Сложность — по ставкам.** Вопрос про одно звено — три блока; перенос записи через очередь — писатель, очередь,
  читатель и стрелка порядка. Не рисуй всю систему.
- **Числа — честно.** Общий масштаб у сравниваемых столбиков; ширина сегмента — доля от одного и того же целого;
  подпись с единицей (мин, ₽, %).
- **Цвет несёт смысл**, а не украшает: акцент — одно место, о котором речь; предупреждение — потеря, риск, удалённое.

## Механика SVG

- Только inline `<svg class="dg" viewBox="0 0 W H" role="img" aria-label="…">`, родные фигуры (`rect`, `line`,
  `polyline`, `path`, `text`); без `<script>`, `<style>`, `<foreignObject>`, внешних картинок и библиотек.
- Цвета — только классами шаблона (`.box`, `.box.key`, `.box.soft`, `.zone`, `.ln`, `.ln.key|add|del|life`,
  `.head…`, `text.sm`, `text.b`): светлая и тёмная темы переключаются сами. Литеральных цветов нет.
- Сетка: блок 100–150 × 40–48, промежуток 70–100, текст 11–13 px, подписи 1–3 слова; объяснение — в подписи под
  фигурой. Подпись стрелки — над ней и не шире промежутка; не помещается — подпись над блоками или стрелка уголком
  (`polyline`) с подписью на горизонтальном отрезке. Наклонных стрелок с подписью избегай: текст наезжает. Координаты кратны 10 — ровные линии читаются как намеренные.
- Наконечник — `<marker>` в `<defs>` этого же SVG. Id уникальны на странице: префикс фигуры (`f1-a`, `f2-a`).
- Ширина по содержанию: поток — слева направо, слои — сверху вниз; больше 700 по ширине на телефоне не читается —
  переложи в столбик.

## Заготовки

Копируй, меняй подписи и координаты, держись сетки. Префикс id (`f1`) — свой у каждой фигуры.

### Поток

```html
<figure>
<svg class="dg" viewBox="0 0 600 90" role="img" aria-label="▸">
  <defs><marker id="f1-a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="head" d="M0,0 L10,5 L0,10 z"/></marker></defs>
  <rect class="box" x="10" y="30" width="140" height="48" rx="6"/><text x="80" y="58" text-anchor="middle">▸ Источник</text>
  <rect class="box key" x="230" y="30" width="140" height="48" rx="6"/><text class="b" x="300" y="58" text-anchor="middle">▸ Обработка</text>
  <rect class="box" x="450" y="30" width="140" height="48" rx="6"/><text x="520" y="58" text-anchor="middle">▸ Результат</text>
  <line class="ln" x1="150" y1="54" x2="228" y2="54" marker-end="url(#f1-a)"/><text class="sm" x="190" y="46" text-anchor="middle">▸ шлёт</text>
  <line class="ln" x1="370" y1="54" x2="448" y2="54" marker-end="url(#f1-a)"/><text class="sm" x="410" y="46" text-anchor="middle">▸ пишет</text>
</svg>
<figcaption>▸ Что видно на схеме.</figcaption>
</figure>
```

### Последовательность

Участники — сверху, время — вниз; ответ — пунктиром (`.ln.life` у линии жизни, `stroke-dasharray` у ответа).

```html
<svg class="dg" viewBox="0 0 600 220" role="img" aria-label="▸">
  <defs><marker id="f2-a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="head" d="M0,0 L10,5 L0,10 z"/></marker></defs>
  <rect class="box" x="30" y="10" width="120" height="36" rx="6"/><text x="90" y="33" text-anchor="middle">▸ Браузер</text>
  <rect class="box key" x="240" y="10" width="120" height="36" rx="6"/><text class="b" x="300" y="33" text-anchor="middle">▸ Сервис</text>
  <rect class="box" x="450" y="10" width="120" height="36" rx="6"/><text x="510" y="33" text-anchor="middle">▸ База</text>
  <line class="ln life" x1="90" y1="46" x2="90" y2="210"/><line class="ln life" x1="300" y1="46" x2="300" y2="210"/><line class="ln life" x1="510" y1="46" x2="510" y2="210"/>
  <line class="ln" x1="90" y1="80" x2="298" y2="80" marker-end="url(#f2-a)"/><text class="sm" x="195" y="72" text-anchor="middle">1. ▸ запрос</text>
  <line class="ln key" x1="300" y1="115" x2="508" y2="115" marker-end="url(#f2-a)"/><text class="sm" x="405" y="107" text-anchor="middle">2. ▸ чтение</text>
  <line class="ln" x1="510" y1="150" x2="302" y2="150" stroke-dasharray="5 4" marker-end="url(#f2-a)"/><text class="sm" x="405" y="142" text-anchor="middle">3. ▸ строки</text>
  <line class="ln" x1="300" y1="185" x2="92" y2="185" stroke-dasharray="5 4" marker-end="url(#f2-a)"/><text class="sm" x="195" y="177" text-anchor="middle">4. ▸ ответ</text>
</svg>
```

### Было / стало

Одна раскладка в обеих половинах; разница — в одном блоке и двух стрелках.

```html
<svg class="dg" viewBox="0 0 640 100" role="img" aria-label="▸">
  <defs>
    <marker id="f3-a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="head del" d="M0,0 L10,5 L0,10 z"/></marker>
    <marker id="f3-b" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="head add" d="M0,0 L10,5 L0,10 z"/></marker>
  </defs>
  <text class="b" x="10" y="16">Было</text><text class="b" x="350" y="16">Станет</text>
  <line class="zone" x1="320" y1="0" x2="320" y2="100"/>
  <rect class="box" x="10" y="40" width="90" height="40" rx="6"/><text x="55" y="64" text-anchor="middle">▸ A</text>
  <rect class="box" x="200" y="40" width="90" height="40" rx="6"/><text x="245" y="64" text-anchor="middle">▸ B</text>
  <line class="ln del" x1="100" y1="60" x2="198" y2="60" marker-end="url(#f3-a)"/><text class="sm" x="150" y="52" text-anchor="middle">▸ напрямую</text>
  <rect class="box" x="350" y="40" width="80" height="40" rx="6"/><text x="390" y="64" text-anchor="middle">▸ A</text>
  <rect class="box key" x="455" y="40" width="70" height="40" rx="6"/><text class="b" x="490" y="64" text-anchor="middle">▸ Q</text>
  <rect class="box" x="550" y="40" width="80" height="40" rx="6"/><text x="590" y="64" text-anchor="middle">▸ B</text>
  <line class="ln add" x1="430" y1="60" x2="453" y2="60" marker-end="url(#f3-b)"/>
  <line class="ln add" x1="525" y1="60" x2="548" y2="60" marker-end="url(#f3-b)"/>
  <text class="sm" x="490" y="96" text-anchor="middle">▸ новое звено</text>
</svg>
```

### Состояния

Счастливый путь — по прямой слева направо; сбой — вниз, отдельной веткой.

```html
<svg class="dg" viewBox="0 0 640 140" role="img" aria-label="▸">
  <defs><marker id="f4-a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="head" d="M0,0 L10,5 L0,10 z"/></marker></defs>
  <rect class="box" x="10" y="30" width="100" height="40" rx="20"/><text x="60" y="54" text-anchor="middle">▸ в очереди</text>
  <rect class="box key" x="180" y="30" width="100" height="40" rx="20"/><text class="b" x="230" y="54" text-anchor="middle">▸ идёт</text>
  <rect class="box" x="350" y="30" width="100" height="40" rx="20"/><text x="400" y="54" text-anchor="middle">▸ готово</text>
  <rect class="box" x="520" y="30" width="100" height="40" rx="20"/><text x="570" y="54" text-anchor="middle">▸ выпущено</text>
  <rect class="box" x="350" y="100" width="100" height="40" rx="20"/><text x="400" y="124" text-anchor="middle">▸ ошибка</text>
  <line class="ln" x1="110" y1="50" x2="178" y2="50" marker-end="url(#f4-a)"/><text class="sm" x="145" y="42" text-anchor="middle">▸ взят</text>
  <line class="ln" x1="280" y1="50" x2="348" y2="50" marker-end="url(#f4-a)"/><text class="sm" x="315" y="42" text-anchor="middle">▸ успех</text>
  <line class="ln" x1="450" y1="50" x2="518" y2="50" marker-end="url(#f4-a)"/><text class="sm" x="485" y="42" text-anchor="middle">▸ проверено</text>
  <polyline class="ln del" points="230,70 230,120 348,120" marker-end="url(#f4-a)"/><text class="sm" x="290" y="112" text-anchor="middle">▸ сбой</text>
</svg>
```

### Контекст системы

Наша система — в центре и в границе; люди и внешние системы — вокруг; на стрелках — что передаётся.

```html
<svg class="dg" viewBox="0 0 700 200" role="img" aria-label="▸">
  <defs><marker id="f5-a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="head" d="M0,0 L10,5 L0,10 z"/></marker></defs>
  <rect class="zone" x="240" y="62" width="180" height="100" rx="8"/><text class="sm" x="250" y="154">▸ граница системы</text>
  <rect class="box soft" x="20" y="88" width="130" height="44" rx="6"/><text x="85" y="114" text-anchor="middle">▸ Пользователь</text>
  <rect class="box key" x="255" y="82" width="150" height="56" rx="6"/><text class="b" x="330" y="114" text-anchor="middle">▸ Наша система</text>
  <rect class="box" x="550" y="30" width="130" height="44" rx="6"/><text x="615" y="56" text-anchor="middle">▸ Внешний сервис</text>
  <rect class="box" x="550" y="146" width="130" height="44" rx="6"/><text x="615" y="172" text-anchor="middle">▸ База</text>
  <line class="ln" x1="150" y1="110" x2="253" y2="110" marker-end="url(#f5-a)"/><text class="sm" x="196" y="102" text-anchor="middle">▸ открывает</text>
  <polyline class="ln" points="405,100 470,100 470,52 548,52" marker-end="url(#f5-a)"/><text class="sm" x="509" y="44" text-anchor="middle">▸ спрашивает</text>
  <polyline class="ln" points="405,120 470,120 470,168 548,168" marker-end="url(#f5-a)"/><text class="sm" x="509" y="160" text-anchor="middle">▸ пишет</text>
</svg>
```

### CSS-блоки (без SVG)

```html
<ol class="steps"><li><span><b>▸ Шаг.</b> ▸ Что видит и делает пользователь.</span></li></ol>

<div class="timeline">
  <div class="tl"><time>▸ 14:02</time>▸ событие</div>
  <div class="tl bad"><time>▸ 14:10</time>▸ сбой</div>
  <div class="tl key"><time>▸ 14:40</time>▸ исправлено</div>
</div>

<div class="compare">
  <div><h3>▸ Вариант А</h3><p>▸</p></div>
  <div class="key"><h3>▸ Вариант Б — рекомендую</h3><p>▸</p></div>
</div>

<div class="matrix" role="img" aria-label="▸">
  <span class="ax ay">эффект →</span><div class="cell key">▸ мало стоит, много даёт</div><div class="cell">▸ дорого, много даёт</div>
  <span class="ax ay"></span><div class="cell">▸ дёшево, мало даёт</div><div class="cell">▸ дорого, мало даёт</div>
  <span></span><span class="ax">цена →</span><span></span>
</div>
```

Столбики и полоса этапов — в `template.html`. Составной столбик — несколько `.seg` в одном `.bar`
(`.alt` — второстепенная часть, `.warn` — потери).
