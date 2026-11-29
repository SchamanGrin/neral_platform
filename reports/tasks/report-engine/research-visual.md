# report-engine — визуал отчёта: актуальная практика

Собрано 2026-10-07: три независимых агента с короткой постановкой (без контекста сессии), веб-поиск, первоисточники.
Задача владельца: визуал — одна из главных составляющих, отчёт pixel perfect, механизм оптимален для работы агентов.
Ниже — сводные выводы для спеки (В10–В20), затем полные материалы трёх направлений.

## Сводные выводы для спеки

- **В10. Pixel perfect «экран = PDF при каждом рендере» даёт только раскладка одним движком один раз.** Раскладка
  листов JS в браузере пользователя зависит от его ОС и шрифтов — расхождение с PDF неизбежно (часть 1, вывод 1).
- **В11. Движок листов — Typst** (PyPI `typst` 0.15, Apache-2.0, колесо ~34 МБ, без Chromium): документ JSON →
  исходник Typst → PDF для печати и SVG тех же листов для экрана; межплатформенный детерминизм заявлен в 0.15.
  Цена: оформление пишется на языке Typst (это код модуля, не аналитика), правка перерисовывает лист, а не живой DOM;
  0.x ломает совместимость — версию закреплять (часть 1, выводы 2, 8).
- **В12. Запасной путь — HTML-листы со своей раскладкой + серверный headless Chromium** (~400 МБ) как эталон PDF;
  экран клиента — превью, может расходиться на 1–2 строки (часть 1, вывод 3). paged.js (релиз 2023) и Vivliostyle
  (AGPL) — не брать; Tiptap Pages — бета, платный, без браузерной печати (части 1, 3).
- **В13. Визуал описывается своим узким каталогом блоков с JSON Schema** (текст, число, KPI, таблица, график,
  раскладка): тип + вариант + параметры + ссылки на факты, цвета и шрифты — только именами токенов. Подход A2UI
  (Google, v0.9), json-render (Vercel), Evidence — как образец, не зависимость (части 2, 3).
- **В14. Графики — Vega-Lite, рендер в SVG на сервере `vl-convert-python`** (BSD-3, колесо 33 МБ, без браузера и
  Node; закрепить 1.9.x, 2.0 в RC). Агент не пишет сырой Vega-Lite: пресет (`bar`, `line`, `waterfall`, …) + поля;
  движок разворачивает в спек с темой. Модели редко ломают синтаксис, но ошибаются в смысле и оформлении —
  пресеты + валидация + исправление по ошибке (часть 2, выводы 2–4).
- **В15. Тема — дизайн-токены DTCG 2025.10** (`*.tokens.json`, первая стабильная версия): свой скрипт генерирует из
  них оформление движка листов и `config` Vega-Lite; Style Dictionary (Node) не нужен (часть 2, вывод 5).
- **В16. Таблицы и KPI — по модели Evidence (DataTable, BigValue):** колонки с `format`, дельта с направлением
  «рост — хорошо / плохо», спарклайн; стандарта нет (часть 2).
- **В17. Главная обратная связь агенту — машинная проверка вёрстки** `report lint --json`: переполнение и обрезка,
  выход за поля, наложения, контраст (WCAG), пустые листы, висячие заголовки — с id блока; агент не завершает
  работу, пока она не пройдёт (практика Anthropic — проверка с вердиктом; OpenAI — самопроверка) (часть 3, вывод 1).
- **В18. Картинки листов — CLI, PNG на диск, агент смотрит только изменённые листы** (~4,6 тыс. токенов на лист A4
  при двойной плотности); CLI дешевле MCP браузера (часть 3, вывод 2; оценка 4× — вторичный источник).
- **В19. Регрессия визуала:** эталоны рендерятся в одном контейнере с закреплёнными шрифтами и версией движка;
  PDF → PNG постранично и попиксельное сравнение с малым допуском + структурные проверки (число листов, блок на
  листе) (части 1, 3).
- **В20. Редактор — Tiptap 3 (MIT) внутри блоков**, KPI и графики — неделимые узлы со ссылкой на факт; раскладка
  листов — не редактора (часть 3, выводы 4, 5).
- **В21. Браузер для картинок листов, проверки вёрстки и PDF — `chrome-headless-shell` с закреплённой версией и
  свой клиент на стандартной библиотеке Python через `--remote-debugging-pipe`** (прототип ~60 строк: PNG по листам,
  геометрия и стили блоков, консоль, сеть, PDF за ~2 с). Python-зависимостей ноль; против Playwright — минус ~48 МБ
  скачивания и ~143 МБ на диске (его Node-драйвер). Шелл: 124 МБ скачать / 282 МБ на диске (полный Chrome for
  Testing — 198 / 417). Цена — свой код ~200–300 строк; протокол без semver — версию шелла закреплять. Флаги Chrome
  без клиента (`--screenshot`, `--print-to-pdf`, `--dump-dom`) — только запасной путь. Готовые образы с Playwright и
  browserless (~1 ГБ) — не брать; не брать nodriver / zendriver (AGPL), pyppeteer, pycdp, wkhtmltopdf (заброшены),
  Lightpanda, Servo, Ladybird, WebKit (другая отрисовка) (часть 4). На машине разработки шелл уже есть
  (`~/.cache/ms-playwright/chromium_headless_shell-*`) — скачивание для разработки и тестов не нужно.

## Не подтверждено (проверить прототипом до спеки рендера)

- Скорость сборки Typst для отчёта 10–30 листов с графиками.
- Совпадение SVG-листа Typst в браузере с PDF попиксельно (раскладка одна, сглаживание — браузера).
- Побайтная стабильность SVG `vl-convert` между запусками; совпадение метрик шрифта у `vl-convert` и движка листов.
- Насколько хорошо агенты пишут код на Typst (для разработки тем модуля), количественных данных нет.
- Эффект каталога компонентов на качество генерации — только позиция вендоров и практиков.
- Расхождение отрисовки `chrome-headless-shell` с обычным Chrome на SVG и `@page`; системные библиотеки шелла в образе.


---

## Часть 1. Ресерч: pixel perfect вёрстка листов A4 и печать в PDF

Дата сбора: 2026-10-07. Источники — первичные (документация, релизы, реестры пакетов); выводы автора помечены «(вывод)».

### 1. CSS Paged Media в Chromium (на октябрь 2026)

| Возможность | Статус в Chromium | С какой версии | Источник |
| --- | --- | --- | --- |
| `@page { size; margin }`, `preferCSSPageSize` в `page.pdf()` | есть | давно; в Puppeteer `preferCSSPageSize` по умолчанию `false` | [pptr.dev PDFOptions, Puppeteer 25.12](https://pptr.dev/api/puppeteer.pdfoptions) |
| Named pages (`page: name`), `page-orientation` | есть | Chrome 85 | [caniuse page-orientation](https://caniuse.com/mdn-css_at-rules_page_page-orientation), [MDN page](https://developer.mozilla.org/docs/Web/CSS/page) |
| Фрагментация `break-before/after/inside` (вкл. `avoid`) для блоков, flex, grid, таблиц | есть (LayoutNG) | блоки 102, flex/grid 103, таблицы 106, печать 108 | [RenderingNG: block fragmentation](https://developer.chrome.com/docs/chromium/renderingng-fragmentation) |
| Margin boxes (16 шт., `@top-center`, `@bottom-right`…), `counter(page)`, `counter(pages)` | есть | Chrome 131 (окт. 2024) | [Chrome blog: print margins](https://developer.chrome.com/blog/print-margins), [New in Chrome 131](https://developer.chrome.com/blog/new-in-chrome-131) |
| `string-set` / running elements (`position: running()`), `target-counter()`, `float: footnote` | **нет** (заявлены как «будущие») | — | [Chrome blog: print margins](https://developer.chrome.com/blog/print-margins) |
| Ожидание шрифтов перед PDF | `waitForFonts: true` по умолчанию; `tagged: true` (эксп.), `outline` (эксп.) | Puppeteer 25.x | [pptr.dev PDFOptions](https://pptr.dev/api/puppeteer.pdfoptions) |

Подвохи: при `@page margin: 0` margin boxes не видны; браузерные колонтитулы печатного диалога надо выключать (`displayHeaderFooter:false`) ([Chrome blog](https://developer.chrome.com/blog/print-margins)). Расхождение переносов строк «экран ↔ печать» в Chromium — известная давняя проблема (исторически Mac) ([webkit-dev 2010](https://lists.webkit.org/pipermail/webkit-dev/2010-August/013725.html)).

### 2. Пагинация в браузере

| Подход | Статус / версия | Лицензия | Плюсы | Минусы, детерминизм |
| --- | --- | --- | --- | --- |
| **paged.js** | npm `pagedjs` 0.4.3 от 2023-07-06 — последний релиз; с 2025 переписывается (грант NGI0, `@pagedjs/paged-page` 0.1.2, сент. 2026, альфа-чанки на web-components) | MIT | полифил GCPM: running heads, `target-counter`, сноски; превью = печать в том же Chromium | стабильная ветка 3 года без релиза, новая — альфа; полифил режет DOM, медленный на больших документах | 
| **Vivliostyle** | `@vivliostyle/core` 2.45.2 (2026), активно развивается | **AGPL-3.0** | самая полная поддержка GCPM (margin boxes, string-set, running, footnotes, page floats) | AGPL — юридический риск для закрытого продукта; тяжёлый вьюер |
| **Своя раскладка в JS** (блоки JSON → листы: измерить высоту, перенести) | — | своя | полный контроль; блок = атом, разрывы только между блоками / строками таблицы; лист = фиксированный `div` 210×297 мм, печать с `@page{size:A4;margin:0}` + `break-after:page` → лист экрана = страница PDF (вывод) | детерминизм только при одинаковых Chromium + шрифтах; на машинах пользователей (Win/Mac/Linux) метрики отличаются → разрывы могут сдвигаться (см. §4) |

Источники: [pagedjs.org журнал](https://pagedjs.org/en/journal/), [a new chapter (2025-05)](https://pagedjs.org/posts/en/a-new-chapter-in-paged.js-life/), [NLnet PagedJS](https://nlnet.nl/project/PagedJS/), npm registry `pagedjs`, `@pagedjs/paged-page`; [Vivliostyle supported CSS](https://docs.vivliostyle.org/en/reference/supported-css-features/), [Vivliostyle changelog](https://docs.vivliostyle.org/en/changelog/), npm `@vivliostyle/core`.

### 3. Детерминированные движки вёрстки

| Движок | Версия (дата) | Лицензия | Поставка | Детерминизм экран = PDF | Комментарий |
| --- | --- | --- | --- | --- | --- |
| **Typst** CLI / Rust | 0.15.0 (2026-06-15), 0.15.1 (2026-07-17) | Apache-2.0 | один бинарник; свои шрифты и шейпинг, без системных зависимостей | **да**: «floating-point calculations are now consistently deterministic across platforms» (0.15); SVG/PNG экспорт больше не экспериментальный (0.15) → экран показывает SVG тех же страниц, что и PDF | PDF/UA-1, PDF/A, теговый PDF (0.14, окт. 2025); HTML-экспорт ещё за флагом; инкрементальная компиляция, быстрее LaTeX |
| **typst (PyPI)** | 0.15.0 (2026-06-16) | Apache-2.0 | wheel ~34 МБ, abi3, CPython 3.8–3.14 | то же | `typst.compile(..., format="pdf"/"svg"/"png")`, `sys_inputs` — данные JSON прямо из Python |
| **typst.ts** (WASM) | 0.7.0 (2026-06-01), на Typst 0.14.2 | Apache-2.0 | `typst-ts-web-compiler` ~28 МБ распаковано | да, компиляция в браузере → SVG/canvas | отстаёт от Typst на минорную версию; альтернатива `typst-wasm` (июль 2026, новая) |
| **WeasyPrint** | 70.0 (2026-09-08) | BSD | Python + Pango (системные либы) | только для PDF; экран Chromium ≠ WeasyPrint (разные движки) | без JS → графики заранее в SVG; поддержка GCPM (margin boxes, running, footnotes); в 68.0 — CVE-2025-68616 (URL fetcher) |
| **Prince / DocRaptor** | Prince 16 | коммерческая: от ~$2000/год (site), $3800 разово/сервер (некоммерч.) | бинарник | только PDF | эталон GCPM; цена и закрытость |
| **LaTeX** | — | свободная | TeX Live сотни МБ–ГБ | да | тяжёл в поставке, медленный, не подходит под правку пользователем |

Источники: [Typst 0.14 blog](https://typst.app/blog/2025/typst-0.14), [changelog 0.15.0](https://typst.app/docs/changelog/0.15.0/), [release v0.15.1](https://github.com/typst/typst/releases/tag/v0.15.1), [PyPI typst](https://pypi.org/project/typst/), [typst.ts releases](https://github.com/Myriad-Dreamin/typst.ts/releases), [typst-wasm](https://forum.typst.app/t/typst-wasm-compile-typst-in-browsers-node-and-serverless-runtimes/9399), [PyPI weasyprint](https://pypi.org/project/weasyprint/), [newreleases weasyprint 68](https://newreleases.io/project/pypi/weasyprint/release/68.0), [Prince purchase](https://www.princexml.com/purchase/).

Совмещение с правкой (вывод): пользователь правит не вёрстку, а JSON блоков (текст/числа/подписи) в форме или inline-редакторе поверх SVG-листа; после правки — перекомпиляция Typst (на сервере через PyPI или в браузере через WASM) и замена SVG листа. Цена: шаблон оформления пишется на языке Typst, а не CSS; графики — SVG (Typst встраивает SVG как изображение).

### 4. Шрифты и одинаковые метрики

| Фактор | Что известно | Мера |
| --- | --- | --- |
| Разные ОС рендерят и хинтуют шрифты по-разному | Playwright: «Screenshots differ between browsers and platforms due to different rendering, fonts and more» ([playwright.dev](https://playwright.dev/docs/test-snapshots)) | эталонный рендер — один контейнер, одна сборка Chromium |
| Хинтинг в headless Chrome на Linux | по умолчанию HINTING_MEDIUM ↔ на десктопе FULL → другая расстановка глифов; лечат `--font-render-hinting=none` / `--disable-font-subpixel-positioning` ([B. Bjarnason](https://notes.baldurbjarnason.com/replies/2021/10/16/12059218.html), [headless_shell.cc](https://chromium.googlesource.com/chromium/src/+/b9b02e0537eac358b8facb9802e16adce590f0ea/headless/app/headless_shell.cc)) | фиксировать флаги |
| Подмена шрифта | при отсутствии начертания Chromium подставит другой шрифт → иные ширины, переносы, разрывы страниц | свои `woff2` через `@font-face` (не системные), все нужные веса; `font-display: block`; ждать `document.fonts.ready` до измерения/печати |
| Typst | шрифты встраиваются в бинарник/передаются явно, шейпинг свой; 0.15 — вариативные шрифты | метрики одинаковы везде ([changelog 0.15](https://typst.app/docs/changelog/0.15.0/)) |

### 5. Регрессия визуала документов

| Приём | Инструмент | Источник |
| --- | --- | --- |
| Скриншот листов в режиме печати | Playwright `emulateMedia({media:'print'})` + `toHaveScreenshot` (`maxDiffPixels`, `stylePath`) | [playwright.dev](https://playwright.dev/docs/test-snapshots) |
| Эталоны только из CI-контейнера (официальный образ Playwright), не с ноутбука; допуск `maxDiffPixelRatio` на сглаживание | практика | [Argos CI](https://argos-ci.com/blog/playwright-visual-regression-testing-ci), [TestQuality](https://testquality.com/playwright-visual-regression-guide/) |
| PDF → PNG по страницам → pixel diff | `diff-pdf-visually` (Python, pdftocairo+ImageMagick), `DiffPDF` (pixelmatch), `pdf-visual-diff` (pdf.js) | [PyPI diff-pdf-visually](https://pypi.python.org/project/diff-pdf-visually/1.1.0/), [PyPI DiffPDF](https://pypi.org/project/DiffPDF/), [doczilla pdf-visual-diff](https://github.com/doczilla-app/pdf-visual-diff) |
| Сверка «экран = PDF» | (вывод) скриншот листа N на экране vs PNG страницы N из PDF при одном DPI; плюс структурные проверки: число страниц, какой блок на каком листе | — |

### 6. Как делают зрелые продукты

| Продукт | Подход | Почему / что следует | Источник |
| --- | --- | --- | --- |
| Power BI paginated (RDL) | собственный страничный движок; PDF-рендерер «physical page renderer», пагинация **отличается** от HTML-рендерера; PDF/UA | pixel perfect только в печатном рендере, экранный просмотр — отдельный режим | [MS Learn: export PDF](https://learn.microsoft.com/en-au/power-bi/paginated-reports/report-builder/export-pdf-file-report-builder), [PDF/UA conformance](https://learn.microsoft.com/en-us/power-bi/report-server/rendering-extension-support) |
| Looker | серверный Chromium (для self-hosted обязателен), режим «single column» с разрывами между плитками | печать через браузер, раскладку упрощают | [Looker: rendered formats](https://docs.cloud.google.com/looker/docs/best-practices/rendered-format-options-downloading-delivering-dashboards) |
| Metabase | клиентский `html2canvas` + `jspdf` (растр), плюс серверный API PDF | быстро, но растр, без текста и pixel perfect | [Metabase discourse](https://discourse.metabase.com/t/export-dashboard-as-pdf/18050) |
| Evidence.dev | «Export PDF» страницы из браузера + Print Format Components (разрывы страниц) | печать браузером, разметка разрывов автором | [Evidence exports](https://docs.evidence.dev/core-concepts/exports), [Print Format Components](https://docs.evidence.dev/components/print-format-components) |
| Quarto | PDF через LaTeX (по умолчанию) или Typst (встроен с 1.4) | для PDF — детерминированный движок, не браузер | [Quarto PDF basics](https://quarto.org/docs/output-formats/pdf-basics.html), [Quarto Typst](https://quarto.org/docs/output-formats/typst/) |
| Datawrapper | — | не подтверждено | — |

### Выводы

1. **Настоящий pixel perfect «экран = PDF при каждом рендере» даёт только одна раскладка, посчитанная одним движком один раз.** Если листы раскладываются JS в браузере пользователя, разрывы зависят от его ОС и шрифтов — расхождение между пользователями и с серверным PDF гарантировано рано или поздно.
2. **Рекомендация — Typst как движок листов** (PyPI `typst` 0.15, Apache-2.0, wheel ~34 МБ, без Chromium): Python собирает из JSON блоков исходник Typst → PDF для печати и SVG тех же страниц для экрана. Детерминизм между платформами заявлен в 0.15, PDF/UA и PDF/A из коробки. Цена: шаблоны оформления на языке Typst, графики в SVG, редактор правит JSON и перерисовывает лист (сотни мс), а не «живой» DOM.
3. **Запасной путь — HTML/CSS листы + серверный headless Chromium** (~400 МБ): фиксированные `div` A4, своя JS-раскладка блоков, `@page{size:A4;margin:0}`, свои `woff2`, `document.fonts.ready`, флаги хинтинга. Экран клиента — превью; эталон — PDF с сервера. Плюс: естественная правка в DOM и привычный CSS. Минус: тяжёлая поставка, экран клиента может не совпасть с PDF на 1–2 строки.
4. **paged.js и Vivliostyle не брать в основу:** paged.js — стабильный релиз 2023 г., новая версия в альфе; Vivliostyle — AGPL-3.0.
5. **Нативный Chromium 131+ закрывает колонтитулы и номера страниц** (margin boxes, `counter(page/pages)`), но не running heads, сноски и перекрёстные ссылки — для отчёта со «ссылками на факты» по номерам страниц этого мало.
6. **WeasyPrint (BSD, 70.0) и Prince** дают хороший PDF, но экран в Chromium будет другим движком → pixel perfect только если экран показывает их растр; Prince — платный.
7. **Регрессия:** эталоны рендерятся в одном контейнере; сравнение PDF→PNG постранично (`pdftocairo` + pixelmatch/Pillow) с малым допуском, плюс структурные проверки (страниц N, блок X на листе Y). Для Typst — сравнение SVG/PNG почти побайтно.
8. **Риск Typst:** молодой формат (0.x, ломающие изменения между минорными версиями), WASM-сборка отстаёт на версию — фиксировать версию движка в поставке отчёта.

### Не подтверждено

- Подход Datawrapper к PDF (официальное описание не найдено).
- Фактическая скорость компиляции Typst для отчёта 10–30 листов с графиками (нужен замер; публикации — общие «быстрее LaTeX»).
- Совпадение рендера Typst-SVG в браузере с PDF на уровне пикселей (SVG рисует браузер — возможны различия сглаживания, не раскладки).
- Размер CLI-бинарника Typst 0.15 (оценка по wheel ~34 МБ) и размер рендерера typst.ts отдельно от компилятора.
- Внутренняя реализация PDF-экспорта Evidence (браузерная печать или серверный Chromium).
- Даты/планы поддержки `string-set` и `target-counter()` в Chromium.

---

## Часть 2. Ресерч: декларативный визуал отчёта, который надёжно пишет агент

Дата сбора: 2026-10-07. Версии — по реестрам PyPI/npm/GitHub API на эту дату (проверено запросом), остальное — по первоисточникам по ссылкам.

### 1. Грамматики графиков

| Вариант | Версия (дата) | Серверный рендер без браузера | Детерминизм / печать | Размер / зависимости | Лицензия, сопровождение |
| --- | --- | --- | --- | --- | --- |
| **Vega-Lite** + `vl-convert-python` | vega-lite 6.4.3 (2026-04-24); vl-convert-python 1.9.0.post1 стабильная (2026-01-21), **2.0.0rc7 (2026-09-14)** | Да: Python-колесо, внутри встроенный V8 (Deno) + официальный компилятор VL и рендерер Vega; SVG/PNG/PDF/JPEG; браузер и Node не нужны | Тот же код Vega, что в браузере; шрифты — регистрируемые каталоги, локальные файлы блокированы по умолчанию. Явной гарантии побайтного детерминизма в документации нет | Колесо manylinux x86_64: 33 МБ (1.9), ~46 МБ (2.0rc); ноль Python-зависимостей | BSD-3; активная разработка (2.0 в RC: API `VlcConfig`, `vl-convert serve`) |
| **Apache ECharts** (option JSON) | 6.0.0 (2025-07-30), 6.1.0 (2026-05-19) | SSR в SVG-строку «zero-dependency» (`ssr:true`, `renderToSVGString`), но **нужен Node.js**; размеры width/height обязательны | Документация заявляет воспроизводимый SVG. Ширина текста без canvas — по таблице оценок (12px sans-serif) → подписи/переносы могут отличаться от Chromium; лечится `setPlatformAPI({measureText})` | npm-пакет; плюс Node в поставке | Apache-2.0; живой проект, есть ECharts MCP для LLM |
| **Observable Plot** | 0.6.17 (2025-02-14) — релизов >1.5 года | Только через виртуальный DOM (jsdom/linkedom) в Node; авторы: SSR «практичен для простых графиков» | Зависит от jsdom; измерения текста нет | Node + jsdom | ISC; темп замедлился |
| **Chart.js** | 4.5.1 (2025-10-13) | Нет SVG: canvas; на сервере — node-canvas (нативные зависимости) | Растровый вывод, не pixel-perfect в печати | — | MIT; не подходит под PDF-вектор |
| **Свой SVG-рендерер на Python** | — | Да, чистый Python | Полный контроль, побайтный детерминизм достижим; измерение текста — самим (fonttools) | 0 внешних | Своя цена: оси, шкалы, подписи, переносы, легенды — месяцы работы |

Источники: [vl-convert (GitHub)](https://github.com/vega/vl-convert), [релиз v2.0.0-rc3](https://github.com/vega/vl-convert/releases/tag/v2.0.0-rc3), [PyPI vl-convert-python](https://pypi.org/project/vl-convert-python/), [ECharts SSR](https://echarts.apache.org/handbook/en/how-to/cross-platform/server), [ECharts 6 features](https://echarts.apache.org/handbook/en/basics/release-note/v6-feature), [zrender platform.ts (оценка ширины текста)](https://echarts.apache.org/en/js/vendors/zrender@6.1.0/src/core/platform.ts), [Plot SSR discussion](https://github.com/observablehq/plot/discussions/1759), [Plot getting started](https://observablehq.com/plot/getting-started).

Ключ для pixel perfect: **один и тот же движок и одни и те же шрифты** при показе и печати. Если SVG делается на сервере и вставляется в страницу как готовая разметка (текст в `<text>` или в кривых), Chromium только отрисовывает — результат стабилен. Размер в мм задаётся у контейнера на листе A4; SVG рисуется в px при фиксированном `viewBox` и масштабируется.

### 2. Что LLM пишут надёжнее

| Исследование | Дата | Что меряли | Вывод для нас |
| --- | --- | --- | --- |
| [VisCoder2 / VisPlotBench](https://arxiv.org/abs/2510.23642) | 2025-10, ред. 2026-04 | Исполнимость кода визуализаций на 8+ языках | GPT-4.1, доля исполнимого: **SVG 95.4%, HTML 89.8%, Vega-Lite 84.5%, Python 64.3%**, Mermaid 68.7%, LaTeX 31.3%. Разметочные форматы «близки к насыщению»; самоотладка по ошибке сильно поднимает долю |
| [Text2Vis](https://arxiv.org/abs/2507.19969) (EMNLP 2025) | 2025-07 | Python matplotlib/seaborn + ответ | GPT-4o: исполнимо 87%, но **полностью верно — 26%**; с циклом актёр-критик — 42%. Основные ошибки — логика расчёта и данные, а не синтаксис |
| [VisEval](https://arxiv.org/abs/2407.00981) (IEEE VIS 2024) | 2024-07 | 2 524 запроса, валидность/легальность/читаемость | Исполнимость высокая (matplotlib ~95%), но читаемость и корректность заметно ниже |
| [nvBench 2.0](https://arxiv.org/abs/2503.12880) | 2025-03 | Неоднозначные запросы NL2VIS | Основной источник ошибок — неоднозначность намерения, а не формат |
| [VegaChat](https://arxiv.org/abs/2601.15385) | 2026-01 | Генерация Vega-Lite с валидацией и авто-исправлением | Валидация по схеме + исправление по трассе ошибки дают «почти ноль» невалидных/пустых графиков |
| [Evaluating LLMs for Vis](https://arxiv.org/abs/2507.22890) | 2025-06 | Python и Vega-Lite | Простые графики (бар, пирог) — хорошо; сложные (violin) — плохо |

Практика валидации: Vega-Lite публикует JSON Schema (`vega-lite/v6.json`); рекомендация — валидировать каждый спек до компиляции (сообщения компилятора невнятны), исправлять по трассе. Strict structured outputs у провайдеров плохо переваривают полную схему VL (обсуждение: [OpenAI community](https://community.openai.com/t/api-rejects-valid-json-schema/906163)) — практичнее **своя узкая схема блока** + валидация после генерации.

Вывод: агент надёжнее всего пишет **короткий JSON по узкой схеме с готовым каталогом**; ошибки смысла (числа, логика) убираются тем, что числа считает код, а не модель.

### 3. Дизайн-токены и тема

| Что | Статус на 2026-10 | Источник |
| --- | --- | --- |
| DTCG Design Tokens Format **2025.10** | Первая стабильная версия, 2025-10-28; Final Community Group Report (не W3C Standard). Модули: Format, Color (Display P3, OKLCH, CSS Color 4), **Resolver** (темы/режимы/бренды) | [анонс W3C CG](https://www.w3.org/community/design-tokens/2025/10/28/design-tokens-specification-reaches-first-stable-version/), [TR 2025.10](https://www.designtokens.org/tr/2025.10/) |
| Style Dictionary | 5.6.0 (2026-10-03), DTCG 2025.10 — базовый формат; Node.js | npm `style-dictionary`; [jsdelivr](https://www.jsdelivr.com/package/npm/style-dictionary) |
| Поддержка | Figma, Tokens Studio, Style Dictionary читают 2025.10 (по вторичным источникам) | [zeroheight help](https://help.zeroheight.com/hc/en-us/articles/48049028236187) |

Как отделять тему: содержание отчёта ссылается только на **семантические токены** (`color.series.1`, `color.positive`, `font.body`, `space.m`), тема — файл `*.tokens.json` (DTCG), из которого генерируются CSS-переменные для страницы и `config` для графиков (Vega-Lite `config`/ECharts `theme`). Нам не нужен Style Dictionary: токены простые, генерацию CSS и конфига графиков пишет Python за сотню строк; формат DTCG брать ради совместимости с Figma.

### 4. Шаблоны отчётов как данные

| Подход | Модель | Что взять |
| --- | --- | --- |
| Power BI paginated (RDL) | XML-схема: источники, наборы, регионы `Tablix`/`Chart`, страница в мм, выражения | Модель страницы и регионов; XML громоздок для агента ([RDL](https://learn.microsoft.com/power-bi/paginated-reports/report-definition-language)) |
| Evidence.dev | Markdown + SQL + компоненты `<BigValue>`, `<DataTable>`, `<LineChart>` (ECharts внутри) | Лучший образец **каталога блоков и их пропсов** для BI ([BigValue](https://docs.evidence.dev/components/data/big-value), [DataTable](https://docs.evidence.dev/components/data/data-table)) |
| Quarto 1.10.19 (2026-10-06), Typst 0.15.1 (2026-07-17) | Markdown/разметка + шаблоны; Typst — компилятор в PDF, детерминирован | Typst — запасной путь для PDF без Chromium; но второй движок вёрстки = два визуала |
| Datawrapper | Chart JSON `metadata.{data,describe,visualize,annotate,publish}` | Образец разделения: данные / подписи / оформление / публикация ([chart properties](https://developer.datawrapper.de/docs/chart-properties)) |
| Adaptive Cards | JSON-карточки по схеме, хост рендерит своими стилями | Идея «хост задаёт стиль, JSON — только структура» |
| **Google A2UI** | v0.8 (2025-12), **v0.9 (2026-04-17)**, v0.9.1; RC v1.0. Каталог = JSON Schema компонентов + `theme`; агент шлёт дерево компонентов, данные — отдельно через JSON Pointer; семантическое версионирование каталога | Ровно наш паттерн: **каталог + дерево + модель данных раздельно** ([catalogs](https://a2ui.org/concepts/catalogs/), [InfoQ](https://infoq.com/news/2026/07/google-a2ui-genui)); `@a2ui/lit` 0.12.0 (2026-09-28) |
| **Vercel json-render** | 2026-01, Apache-2.0; каталог компонентов на Zod, LLM пишет JSON строго по каталогу, валидация, стриминг; есть рендер в PDF | Тот же паттерн; JS-стек ([InfoQ](https://infoq.com/news/2026/03/vercel-json-render)); `@json-render/core` 0.21.0 (2026-09-18) |

Вывод: индустрия сошлась на схеме **«каталог компонентов (JSON Schema) + JSON-дерево от агента + данные отдельно + тема у хоста»**. Брать формат как образец, не как зависимость (A2UI/json-render — для интерактивного UI, не для печати A4).

### 5. Таблицы и KPI

Отраслевого стандарта спецификации таблиц нет. Сложившаяся практика (Evidence, RDL, Datawrapper):
- колонка: `id`, `title`, `format` (строка формата, напр. `#,##0.0`, `pct1`), `align`, `width`, `contentType` ∈ {`text`,`number`,`delta`,`bar`,`color`(шкала),`sparkline`,`link`};
- итоги/подытоги, группы колонок, условная окраска строк/ячеек правилом;
- KPI (`BigValue`): значение, формат, сравнение и дельта со стрелкой, направление «рост — хорошо/плохо», спарклайн (`line|area|bar`).
Формат чисел — по образцу Excel/ICU, правила окраски — пороговые/шкальные; всё это кодирует движок, агент только выбирает пресеты.

### Выводы

1. **Формат визуала — свой узкий каталог блоков в JSON Schema** (текст, число, KPI, таблица, график, раскладка), по образцу A2UI/json-render/Evidence. Агент собирает дерево из готовых блоков и ссылается на факты по id; цвета/шрифты — только семантические токены. Цена: схема + рендерер блоков, ~1–2 недели. Риск — разрастание каталога; лечится версионированием по правилам A2UI.
2. **Графики — Vega-Lite, рендер в SVG на сервере через `vl-convert-python`.** Единственный вариант «Python-колесо, без браузера и Node», BSD-3, полная JSON Schema, у LLM ~85% исполнимости «с ходу» и почти 100% с валидацией и исправлением. Цена: колесо 33–46 МБ один раз; риск — 2.0 ещё RC (зафиксировать 1.9.x, перейти после релиза).
3. **Агенту не давать писать сырой Vega-Lite**: блок графика = пресет (`line`, `bar`, `waterfall` для факторного анализа, …) + поля; движок разворачивает пресет в полный VL-спек с темой. Это убирает главный источник ошибок (не синтаксис, а оформление и смысл) и даёт единый стиль.
4. **Детерминизм**: SVG строится один раз на сервере, вставляется в лист как разметка; шрифты отчёта — одни файлы, зарегистрированные и в vl-convert, и в Chromium (`@font-face` из поставки). Проверка — снапшот SVG/PDF в тестах.
5. **ECharts — запасной вариант**, если нужны типы, которых нет в VL: требует Node в поставке и неточно меряет текст без canvas. Observable Plot и Chart.js — нет (SSR через jsdom / только canvas).
6. **Тема — DTCG 2025.10 `*.tokens.json`** (стабилен, есть Resolver для тем), генерация CSS-переменных и `config` Vega-Lite своим Python-скриптом; Style Dictionary не нужен (Node-зависимость ради малого).
7. **Таблицы и KPI** — по модели Evidence (`DataTable`/`BigValue`): колонки с `format`/`contentType`, дельта с полярностью, спарклайн как маленький VL-график. Стандарта нет — фиксируем свою схему.
8. **Свой SVG-рендерер не писать** сейчас: месяцы работы ради того, что vl-convert даёт готовым; оставить только для спарклайнов, если VL окажется тяжёл.

### Не подтверждено

- Побайтная идентичность SVG от vl-convert между запусками и версиями — явных гарантий в документации нет, проверить тестом.
- Совпадение метрик текста vl-convert (свой рендер шрифтов) и Chromium — возможны сдвиги подписей; проверить на шрифтах проекта.
- Размер колеса 2.0 финального и дата релиза 2.0.
- Точность LLM именно на «пресетах» (наша узкая схема) — бенчмарков нет, оценки по аналогии с Vega-Lite/SVG.
- Доли поддержки DTCG 2025.10 в Figma/Tokens Studio — по вторичным источникам.
- Цифры VisPlotBench — исполнимость, не корректность графика.

---

## Часть 3. Ресерч: цикл, в котором агент делает визуал отчёта быстро и без ошибок

Дата сбора: 2026-10-07. Источники — первичные, где нашлись; вторичные помечены «(вторичн.)».

### 1. Визуальная обратная связь агенту

| Факт | Источник, дата |
| --- | --- |
| Anthropic: главное правило — дать агенту проверку, которую он запускает сам («tests, a build, a screenshot to compare»); для UI — «take a screenshot of the result and compare it to the original. list differences and fix them»; жёсткий гейт — Stop hook, который не даёт закончить ход, пока проверка не прошла | [Claude Code best practices](https://code.claude.com/docs/en/best-practices), актуально на 10.2026 |
| Anthropic: модели по умолчанию дают «средний» дизайн (distributional convergence); лечится скиллом с явным направлением (~400 токенов), подгружаемым по требованию | [Improving frontend design through skills](https://www.claude.com/blog/improving-frontend-design-through-skills), 12.11.2025 |
| OpenAI: GPT-5.4 обучен на фронтенд и самопроверку; рекомендует задать дизайн-систему заранее (≤2 шрифта, 1 акцент), давать референсы-скриншоты, проверять через Playwright (вьюпорты, сравнение с референсом), скилл `frontend-skill`; low/medium reasoning часто лучше для фронтенда | [Designing delightful frontends with GPT-5.4](https://developers.openai.com/blog/designing-delightful-frontends-with-gpt-5-4), 20.03.2026 |
| Chrome DevTools MCP (Google): `take_screenshot`, `evaluate_script`, `emulate`, трассы, Lighthouse; `--headless`, `--slim`, есть CLI без MCP; v1.0 — май 2026, ~53k звёзд | [GitHub ChromeDevTools/chrome-devtools-mcp](https://github.com/ChromeDevTools/chrome-devtools-mcp); (вторичн.) [toolhalla](https://toolhalla.ai/blog/chrome-devtools-mcp-ai-browser-debugging-2026) |
| Microsoft рекомендует для кодинг-агентов `playwright-cli` (скилл) вместо Playwright MCP: снимки/скриншоты пишутся на диск, агент читает только нужное; ~4× меньше токенов (27k vs 114k на задачу) | (вторичн.) [webfuse](https://www.webfuse.com/blog/playwright-mcp-vs-playwright-cli), [morphllm](https://morphllm.com/playwright-mcp) |
| Зрение Claude: стоимость = ⌈w/28⌉×⌈h/28⌉ токенов; Claude 4.7+ — до 2576 px по длинной стороне и 4784 визуальных токенов, остальные — 1568 px; крупнее — даунскейл (мелкий текст теряется) | [Claude Vision docs](https://platform.claude.com/docs/en/build-with-claude/vision) |

Расчёт для A4: лист 794×1123 CSS px; при DPR 2 → 1588×2246 ≈ 57×81 = **~4,6k токенов на лист**, без даунскейла на Claude 4.7+. 10-страничный отчёт целиком ≈ 46k токенов — дорого гонять каждый круг; смотреть только изменённые листы или кропы блоков.

### 2. Автоматические проверки вёрстки (агент запускает сам)

| Проверка | Как | Инструмент / основание |
| --- | --- | --- |
| Переполнение/обрезка блока | `scrollHeight > clientHeight`, `scrollWidth > clientWidth` по каждому блоку | DOM в headless Chromium; так же устроены [rlint](https://socket.dev/npm/package/rlint), [cssprobe-cli](https://mcpservers.org/servers/mack-peng/cssprobe-cli) (JSON-вывод, мелкие проекты — брать идею, не зависимость) |
| Выход за поля листа | `getBoundingClientRect` блока ⊄ content-box листа | то же |
| Наложения | попарное пересечение прямоугольников блоков одного листа; `elementFromPoint` для «перекрытых» | то же; [layout-doctor-mcp](https://glama.ai/mcp/servers/h-kazuki-pixel/layout-doctor-mcp/tools/layout_check) |
| Контраст WCAG | axe-core правило `color-contrast` → JSON (`id`, `impact`, `target`, `failureSummary` с фактическим коэффициентом) | [@axe-core/playwright 4.12](https://cdn.jsdelivr.net/npm/@axe-core/playwright@4.12.1/README.md); есть Python-обёртки или вызов `axe.run()` через `evaluate` |
| Пустые страницы, «висячий» заголовок | пустой лист = нет блоков; заголовок последний на листе | своим правилом в раскладчике; в CSS — `break-after: avoid` (Chromium поддерживает с LayoutNG, печать с Chrome 108) |
| Колонтитулы, номера страниц в печати | `@page` margin boxes + `counter(page)/counter(pages)` | Chrome 131+ — [developer.chrome.com/blog/print-margins](https://developer.chrome.com/blog/print-margins) |
| Сравнение с эталоном | PNG листа vs эталон, pixelmatch/порог | Playwright `toHaveScreenshot` (`maxDiffPixels`, `maxDiffPixelRatio`, `stylePath`) — [playwright.dev](https://playwright.dev/docs/test-snapshots) |
| Экран = печать | растрировать PDF (`page.pdf`) и сравнить с листом на экране | гипотеза практики, см. «Не подтверждено» |

Машиночитаемый вывод: единый JSON `{"ok":false,"issues":[{"rule":"overflow","block":"kpi-3","page":2,"px":14,"fix_hint":"..."}]}` с id блока из JSON документа — агент правит конкретный блок, а не «смотрит на картинку». Это совпадает с паттерном Anthropic «проверка → pass/fail → итерация».

### 3. Дизайн-система как код для агентов

| Факт | Источник, дата |
| --- | --- |
| Vercel `json-render`: каталог разрешённых компонентов на Zod-схемах, LLM выдаёт JSON только из каталога; есть рендер в PDF; Apache-2.0, запуск 01.2026, >13k звёзд | [InfoQ](https://infoq.com/news/2026/03/vercel-json-render), 03.2026 |
| Google A2UI: декларативный JSON UI, клиент держит каталог доверенных компонентов; v0.8 stable, v0.9 — кастомные каталоги | [Google Developers Blog](https://developers.googleblog.com/introducing-a2ui-an-open-project-for-agent-driven-interfaces/), [a2ui.org/catalogs](https://a2ui.org/concepts/catalogs/) |
| W3C DTCG: формат токенов дизайна — первая стабильная версия 2025.10 | [W3C CG, 28.10.2025](https://www.w3.org/community/design-tokens/2025/10/28/design-tokens-specification-reaches-first-stable-version/) |
| Практики: генеративный UI сдвигается к «агент выбирает из allow-list компонентов», ошибки свободной генерации — неверная шкала отступов, выдуманные варианты; лекарство — enum размеров/вариантов, семантические токены | (вторичн.) [MUI blog](https://recipes.mui.com/blog/ai-design-system-trends), [UXPin](https://www.uxpin.com/studio/?p=58424) |
| OpenAI и Anthropic оба: ограничения (≤2 шрифта, 1 акцент, явное направление) поднимают качество против «среднего» | см. п. 1 |

Вывод для модуля: блок = `{type, variant, props, data_ref}`; `type`/`variant` — enum из каталога с JSON Schema и примером; стиль — только токены (DTCG JSON → CSS custom properties); свободный CSS агенту закрыт. `report validate --json` проверяет схему до рендера.

### 4. Редактор документа с листами

| Вариант | Пагинация A4 | Лицензия / цена | Риски для pixel perfect |
| --- | --- | --- | --- |
| Tiptap 3 core | нет | MIT, бесплатно; 3.0 stable (2025); Static Renderer JSON→HTML без редактора | — |
| Tiptap Pages (Pro) | да: A4/Letter…, колонтитулы, сноски, разрывы | план Team $149/мес (год) / $179; Business $999; on-prem — только Enterprise; приватный npm-реестр | **beta** (с 23.09.2025), пинить версии; неделимый блок выше листа → бесконечный цикл раскладки; нет per-page шаблонов; **нет интеграции с печатью браузера** — PDF через отдельный Conversion. [overview](https://tiptap.dev/docs/pages/getting-started/overview.md), [pricing](https://tiptap.dev/pricing), [анонс](https://tiptap.dev/blog/release-notes/structured-paginated-real-meet-tiptap-pages) |
| Tiptap Conversion | DOCX — в браузере, «faithful but not lossless» | в подписке | экспорт ≠ экран | 
| BlockNote | пагинации нет (по найденному); PDF-экспорт через `xl-pdf-exporter` (react-pdf, своя вёрстка) | XL-пакеты AGPL-3.0, коммерция — Business $390/мес | PDF рендерится отдельным движком ≠ экран. [pricing](https://www.blocknotejs.org/pricing) |
| Lexical | штатной пагинации не найдено | MIT | — |
| CKEditor 5 Pagination | есть | коммерческая | вне выборки (не ProseMirror) |
| Paged.js | полифил Paged Media, перезапуск «next» с 09.2025 | MIT | для печати; не редактор. [pagedjs.org](https://pagedjs.org/posts/en/kickstarting-the-next-iteration-of-paged.js) |

Кастомные узлы (KPI, график) — штатно через NodeView в Tiptap/ProseMirror; данные — атрибут `fact_ref`, рендер из фактов; в Pages такой узел неделим → должен гарантированно помещаться в лист (проверка из п. 2).

### 5. Визуальные тесты в CI (2026)

| Практика | Источник |
| --- | --- |
| Эталоны генерировать и сверять в одном Docker-образе (ОС+браузер), не с ноутбука | [playwright.dev](https://playwright.dev/docs/test-snapshots); (вторичн.) [testquality](https://testquality.com/playwright-visual-regression-guide/), [argos](https://argos-ci.com/blog/playwright-visual-regression-testing-ci) |
| `toHaveScreenshot` сам отключает CSS-анимации и ждёт шрифты; динамику — `mask`/`stylePath` | там же |
| Детерминизм текста: `--font-render-hinting=none`, `--disable-lcd-text`; шрифты — локальные файлы в образе, не системные/CDN | [Argos: stabilize text rendering](https://argos-ci.com/docs/learn/reliability-and-flakiness/flaky-tests/stabilize-text-rendering) |
| Допуски подбираются по месту: строгий порог — флейки субпиксельного текста; мягкий — пропуск регрессий; типично `maxDiffPixelRatio` ~0.01 и ниже для документов | (вторичн.) testquality |
| Python: Playwright for Python имеет скриншоты, но `toHaveScreenshot` — только в JS test runner; в pytest — сравнение своими средствами (pixelmatch-порт/Pillow) | гипотеза, см. «Не подтверждено» |

### Выводы

1. **Цикл агента = `report render --json` → `report lint --json` → (при необходимости) PNG изменённых листов.** Основной сигнал — детерминированные проверки DOM (переполнение, выход за поля, наложения, контраст axe, пустые листы, висячие заголовки) с id блока; картинка — второй контур для «вкуса». Это прямо рекомендуют Anthropic (проверка pass/fail, Stop hook) и OpenAI (Playwright-самопроверка). Цена: ~200–400 строк своего линтера на Playwright for Python, без новых зависимостей кроме Chromium.
2. **Скриншоты — через CLI, не MCP:** PNG по листам на диск (DPR 2 → ~4,6k токенов/лист у Claude 4.7+), агент открывает только изменённые листы или кроп блока. MCP (Playwright/Chrome DevTools) — для интерактивной отладки человеком, не в цикле: в 4 раза дороже по токенам.
3. **Свобода агента — только в выборе из каталога:** блоки `type/variant/props` с JSON Schema и примерами, стили — токены DTCG 2025.10, свободного CSS нет. Это общий тренд 2026 (json-render, A2UI) и главный рычаг «без ошибок»; плюс короткий скилл «направление визуала отчёта» (по образцу frontend-design). Риск: каталог беднеет — нужен процесс добавления варианта человеком.
4. **Раскладку по листам A4 делать своей (детерминированный раскладчик блоков по листам фиксированного размера), а не отдавать редактору.** Один и тот же HTML листов — и на экране, и в `page.pdf` (`@page {size: A4; margin: 0}`, лист = `div` 210×297 мм, разрыв после листа) → pixel perfect по построению. Tiptap Pages — beta, $149+/мес, нет печати браузером, зависание на неделимом блоке выше листа; брать его рискованно.
5. **Редактор — Tiptap 3 core (MIT) внутри блоков** (текст выводов, подписи), KPI/график — NodeView/неделимые блоки с `fact_ref`; после правки — перераскладка тем же раскладчиком и тот же линт. Цена Pages не нужна; риск — поведение курсора на границе листов придётся решать запретом разрыва текстового блока или переносом блока целиком.
6. **CI: эталонные PNG листов эталонного отчёта в одном Docker-образе** со встроенными шрифтами, `--font-render-hinting=none --disable-lcd-text`, порог ~0.1–1 % пикселей; плюс проверка «экран = PDF» растрированием PDF. Риск: обновление Chromium в образе сдвигает эталоны — пинить версию образа.
7. **Цель «отчёт за 30 минут» реалистична, если визуал не создаётся заново:** шаблон отчёта = набор блоков каталога; агент меняет данные/порядок/варианты, а не вёрстку.

### Не подтверждено

- Точная экономия `playwright-cli` vs MCP (4×) — из вторичных источников, первичного замера Microsoft не нашёл.
- Количественные исследования, что каталог компонентов повышает качество генерации, — только мнения практиков и позиция вендоров; академических замеров не найдено.
- Совпадение пиксель-в-пиксель растра `page.pdf` и экранного скриншота того же HTML — практическая гипотеза; нужна проверка на стенде (сглаживание шрифтов в PDF-растеризаторе отличается).
- Поддержка `orphans/widows` в Chromium для печати — не подтверждено; `break-after: avoid` — подтверждено.
- Наличие пагинации в BlockNote и Lexical — не найдено ни в документации, ни в релизах (вероятно, нет).
- Дата и содержание `frontend-skill` в `openai/skills` и текст `SKILL.md` `anthropics/skills/frontend-design` — не прочитаны напрямую (страница GitHub не отдала содержимое).
- `toHaveScreenshot` отсутствует в Playwright for Python (только JS runner) — по памяти модели, не перепроверено.

---

## Часть 4. Ресерч: лёгкая замена Playwright для PNG листов, lint вёрстки и PDF (на 2026-10-07)

Задача: самодостаточный HTML с листами A4 и Vega-Lite (SVG в браузере) → (1) PNG по листам, (2) lint геометрии
(rect, scroll*, computed style, консоль, сеть), (3) PDF. Пользователи — Chromium. Linux x86_64, медленная сеть.

Метки: **[проверено]** — замер/запуск на машине разработчика 2026-10-07; **[источник]** — по ссылке; **[оценка]** — без подтверждения.

### 1. Размеры: что придётся скачать и хранить

| Компонент | Скачать | На диске | Зависимости | Лицензия | Источник |
| --- | --- | --- | --- | --- | --- |
| `playwright` 1.63.0 (2026-09-15), колесо manylinux x86_64 | 48 MB | 143 MB (из них `driver/node` 127 MB) | `pyee`, `greenlet` | Apache-2.0 | PyPI JSON + центральный каталог zip [проверено] |
| Chrome for Testing 155.0.8059.39 `chrome-linux64.zip` (= Playwright `chromium`) | 198 MB | 417 MB (`chrome` 298 MB) | системные libs (X11/GTK/NSS…) | BSD + сторонние | CfT JSON + HEAD/zip [проверено] |
| CfT `chrome-headless-shell-linux64.zip` (= Playwright `chromium-headless-shell`) | 124 MB | 282 MB (бинарь 205 MB); локально установленный 262 MB | меньше: без X11/Wayland/D-Bus | то же | [проверено], [chrome-headless-shell](https://developer.chrome.com/blog/chrome-headless-shell) |
| Debian 13 пакет `chromium-headless-shell` 154.0.8037.92 | 63 MB `.deb` (+`chromium-common`, libs) | н/д | apt-зависимости (список включает libx11, libnss3, libgbm…) | BSD | [packages.debian.org](https://packages.debian.org/trixie/chromium-headless-shell) [проверено] |
| `websocket-client` 1.9.2 | 0.1 MB | — | нет | Apache-2.0 | PyPI [проверено] |
| `websockets` 17.2 | ~0.2 MB | — | нет | BSD-3 | PyPI [проверено] |
| `selenium` 4.50.0 | 12 MB | 28 MB | trio, urllib3, certifi, websocket-client… | Apache-2.0 | PyPI [проверено] |
| `puppeteer-core` 25.12.0 (npm) | 6 MB + Node.js рантайм | — | ws, chromium-bidi, devtools-protocol… | Apache-2.0 | registry.npmjs.org [проверено] |

Playwright: браузер на Linux x86_64 — это сборки Chrome for Testing (`cftUrl('linux64/chrome-linux64.zip')` в
`registry/index.ts` v1.63.0) [проверено](https://github.com/microsoft/playwright/blob/v1.63.0/packages/playwright-core/src/server/registry/index.ts).
`browsers.json` 1.63.0: chromium и chromium-headless-shell rev 1243, 153.0.8010.12.

**Итого «Playwright + headless shell»: ≈172 MB скачать, ≈425 MB на диске; «stdlib-CDP + headless shell»: ≈124 MB и ≈282 MB.**
Разница — Node-драйвер Playwright (48/143 MB).

### 2. Варианты по функциям

| Вариант | PNG по листам | Lint (rect/стили/консоль/сеть) | PDF | Поставка | Сопровождение | Вердикт |
| --- | --- | --- | --- | --- | --- | --- |
| **Playwright Python** + `chromium-headless-shell` | да (`clip`, `element.screenshot`) | да, всё из коробки (`page.on('console')`, `route`) | да (`page.pdf`) | колесо 48 MB + браузер; `install --only-shell` | Microsoft, релиз раз в ~месяц | эталон удобства, +143 MB на диске |
| Playwright с системным браузером | да | да | да | `channel='chrome'/'msedge'` — только брендовые Chrome/Edge stable/beta; `executable_path=` — любой Chromium (совместимость версий не гарантирована) | — | убирает скачивание браузера, но не Node-драйвер [docs](https://playwright.dev/python/docs/browsers) |
| **Прямой CDP через `--remote-debugging-pipe`, только stdlib** | да (`Page.captureScreenshot` + `clip` по rect листа) | да (`Runtime.evaluate`, `Runtime.consoleAPICalled`, `Network.requestWillBeSent`, перехват — `Fetch.enable`) | да (`Page.printToPDF`) | 0 Python-зависимостей; ~60 строк кода | протокол Chrome стабилен, но не семвер; клиент свой | **[проверено]**: 2 листа PNG 793×1122, lint JSON, консоль, сеть, PDF — за 2 с |
| Прямой CDP по WebSocket (`websocket-client`) | да | да | да | +0.1 MB | — | то же, но нужен порт и лишняя зависимость; pipe проще |
| Готовые CDP-клиенты: `pydoll` 3.0.0 (MIT, 2026-09-29) | да | да | да | тянет aiohttp, pydantic, websockets, aiofiles | активный | тяжелее stdlib-варианта, без выигрыша |
| `nodriver` 0.50.5 / `zendriver` 0.17.1 | да | да | да | websockets, mss… | активные | **AGPL-3.0** — не брать |
| `pycdp` 0.2.0 (2023, 1 КБ), `chrome-devtools-protocol` 0.4.0 (2020) | — | — | — | — | заброшены | не брать |
| `pyppeteer` 2.0.0 (2024-02) | да | да | да | websockets<11, urllib3<2 | последний push 2024-06, де-факто заброшен | не брать |
| Selenium 4.50 | только viewport/элемент; CDP — через обёртку | частично (BiDi/CDP) | `print_page` | 12 MB + chromedriver | активный | тяжелее и беднее CDP |
| Голые флаги Chrome (`--screenshot`, `--print-to-pdf`, `--dump-dom`, `--virtual-time-budget`) | только один PNG окна `--window-size` (весь документ, не по листам; резать Pillow-ом) | только то, что JS страницы сам запишет в DOM → `--dump-dom` (rect/scroll/стили — да; консоль и сеть — нет, если не перехватывать в JS) | да | 0 зависимостей | флаги задокументированы [Chrome headless](https://developer.chrome.com/docs/chromium/headless) | **[проверено]**: lint-JSON через `--dump-dom`, PNG 794×2246, PDF; 3 запуска браузера на отчёт |
| Go: `chromedp` v0.20.1 (2026-10-05, MIT) / `rod` v0.116.2 (2024-07, MIT) | да | да | да | один статический бинарь (~10–20 MB [оценка]) + браузер | chromedp активен, rod без релизов 2 года | имеет смысл, только если нужен отдельный CLI не на Python |
| Puppeteer (Node) | да | да | да | Node.js + 6 MB | активный | Node в образе = тот же вес, что у Playwright |

### 3. Альтернативные движки (не Chromium)

| Движок | Статус (2026) | Layout + JS + скриншот | Совпадение с Chromium | Вердикт |
| --- | --- | --- | --- | --- |
| Lightpanda 1.0.0 (2026-10-02, AGPL-3.0, образ 84 MB) | активен, CDP-совместим | скриншот/PDF «рендерят markdown страницы», не пиксели; layout зачаточный | нет | для визуала не годится [releases](https://github.com/lightpanda-io/browser/releases), [обзор](https://wavect.io/blog/lightpanda-headless-browser-ai-agents/) |
| Servo 0.7.0 (2026-10-05), crate с 0.1.0 (2026-04) | embedding API, headless pixel readback | да, но покрытие CSS/SVG неполное; нужен свой Rust-бинарь | нет | эксперимент [servo.org](https://servo.org/blog/2026/04/13/servo-0.1.0-release/) |
| Ladybird | pre-alpha, alpha обещана на 2026; `--headless` со скриншотом | да | нет | не готов [ladybird.org](https://ladybird.org/) |
| WebKit (WPE/webkitgtk, Playwright webkit) | зрелый | да | нет (другой движок; пользователи на Chromium) | эталоны разойдутся с пользователем |
| wkhtmltopdf/wkhtmltoimage | архив с 2023-01-02, QtWebKit ~2015 | устаревший JS/CSS | нет | не брать [status](https://wkhtmltopdf.org/status.html) |
| WeasyPrint 70.0 (2026-09) | активен | без JS → Vega-Lite не нарисуется | нет | не подходит |

### 4. Образы Docker (сжатый размер, linux/amd64)

| Образ | Размер | Источник |
| --- | --- | --- |
| `mcr.microsoft.com/playwright/python:v1.63.0-noble` | ≈1014 MB (все браузеры + Node + Python) | MCR manifest [проверено] |
| `ghcr.io/browserless/chromium:latest` (v2.38.x) | ≈979 MB | GHCR manifest [проверено] |
| `chromedp/headless-shell:155.0.8059.40` (2026-10-07) | ≈157 MB | Docker Hub API [проверено] |
| `lightpanda/browser:1.0.0` | ≈84 MB | Docker Hub API [проверено] |

Свой образ «python-slim + CfT headless shell + системные libs» [оценка]: ≈ 50 MB (python-slim) + 124 MB (шелл) + ≈30–60 MB libs/шрифты.
Шрифты — обязательный слой для одинаковой отрисовки (кириллица), учитывать в эталонах.

### Выводы

1. **Рекомендация: свой минимальный CDP-клиент на stdlib через `--remote-debugging-pipe` + `chrome-headless-shell` из Chrome for Testing с закреплённой версией.**
   Покрывает PNG по листам, полный lint (геометрия, стили, консоль, сеть, перехват) и PDF; 0 Python-зависимостей;
   экономия ≈48 MB скачивания и ≈143 MB диска против Playwright. Прототип (~60 строк) отработал за 2 с. Цена:
   поддержка своего кода (ожидания загрузки, таймауты, обработка падений браузера, ≈200–300 строк в итоге).
   Риск: CDP не семвер — закрепить версию шелла и прогонять тест при её обновлении.
2. **Браузер — только `chrome-headless-shell` (124 MB / 282 MB), не полный Chrome (198/417 MB).** Это та же сборка, что
   `playwright install --only-shell chromium`. Для эталонов зафиксировать версию, шрифты и `deviceScaleFactor`.
   Риск: шелл — «старый headless», не 1:1 с Chrome пользователя в мелочах; для отчёта к печати это приемлемо.
3. **Голые флаги — запасной режим без клиента**: lint через JS страницы → `--dump-dom`, PDF через `--print-to-pdf`,
   PNG одним кадром с нарезкой. Консоль и сеть не видны; три запуска браузера; годится для smoke-проверки, не для агента.
4. **Playwright оставить для e2e в `neral-e2e`, где он уже уместен**; в модуль отчётов его не тянуть. При желании
   единой поставки — Playwright с `executable_path` на тот же шелл (без второй копии браузера).
5. **Не брать**: nodriver/zendriver (AGPL), pyppeteer, pycdp, wkhtmltopdf, WeasyPrint, Lightpanda (нет пиксельной отрисовки),
   Servo/Ladybird/WebKit (другой движок — эталоны разойдутся с Chromium пользователя).
   Готовые образы Playwright/browserless (~1 GB) — несовместимы с медленной сетью; `chromedp/headless-shell` (157 MB) —
   допустимая готовая база, если не собирать свой образ.

### Не подтверждено

- Точный набор системных библиотек для CfT `chrome-headless-shell` в `python:3.x-slim` и итоговый размер образа — не собирал (сборка — по команде владельца).
- Размер одиночного бинаря chromedp/rod — оценка.
- Расхождения отрисовки `chrome-headless-shell` и новой headless/обычного Chrome на SVG Vega-Lite и `@page` — не замерял.
- Совместимость Playwright 1.63 с произвольной версией шелла через `executable_path` — документацией не гарантируется.
- Даты релиза Lightpanda 1.0.0 в выдаче GitHub отображались некорректно; дата 2026-10-02 — по Docker Hub.
- Прототип проверен на локальном шелле 151.0.7922.34 (из кэша Playwright), не на текущем 155.

