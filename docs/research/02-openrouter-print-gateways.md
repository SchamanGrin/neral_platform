# OpenRouter, печатные редактируемые отчёты, LLM-шлюзы — обзор 2026

Собрано 2026-10-07 (субагент Claude и веб-поиск). Основа разделов 3.5, F5–F6 спецификации и проекта шлюза.

## A. OpenRouter API
| Тема | Что есть | Для нас |
| --- | --- | --- |
| Совместимость | OpenAI Chat Completions; есть SDK `openrouter` | шлюз — OpenAI-совместимый |
| Tool calling | `tools`, `tool_choice`; телеметрия качества tool calls, варианты Exacto | качество зависит от провайдера |
| Structured outputs | `json_schema strict`, не везде гарантируется; плагин `response-healing` | валидируем ответ сами |
| `seed` | только у поддерживающих провайдеров, повторяемость не гарантирует; неподдерживаемые параметры молча игнорируются | детерминизма нет |
| Provider routing | `order`, `only`, `ignore`, `allow_fallbacks`, `require_parameters`, `data_collection`, `zdr`, `sort`, `quantizations`, `max_price` | закрепить провайдера |
| Prompt caching | авто у OpenAI/DeepSeek/Gemini и др.; Anthropic — `cache_control`, запись ×1.25/×2, чтение ×0.1 | статичная часть — в начале |
| Стоимость | `usage.cost` в каждом ответе; `GET /api/v1/generation?id=` | биллинг по `usage`, сверка при обрыве |
| Ретраи / fallback | `models` — запасные модели (ломает повторяемость) | fallback выключен |

Подводные камни: разные квантизации и шаблоны tool calls у провайдеров одной модели; LiteLLM — вредоносные версии
1.82.7/1.82.8 на PyPI 24.03.2026. Источники: [provider selection](https://openrouter.ai/docs/guides/routing/provider-selection.md),
[structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs),
[prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching.md),
[usage accounting](https://www.openrouter.ai/docs/cookbook/administration/usage-accounting),
[Exacto](https://openrouter.ai/blog/provider-variance-introducing-exacto),
[инцидент LiteLLM](https://securitylabs.datadoghq.com/articles/litellm-compromised-pypi-teampcp-supply-chain-campaign/).

## B. Печатный редактируемый отчёт
- Печать: Chromium 131+ поддерживает все 16 margin boxes `@page` и `counter(page)` — колонтитулы и номера чистым CSS;
  Playwright `page.pdf({preferCSSPageSize:true})`. — [Chrome print margins](https://developer.chrome.com/blog/print-margins)
- Paged.js застрял на 0.4.3 (0.5 — бета); Vivliostyle активен (запасной); Typst 0.15 — отличная вёрстка, но второй
  шаблон и не WYSIWYG.
- Редакторы: **Tiptap 3** (ядро MIT, JSON, node views; облачные снапшоты платные — версии делаем сами); BlockNote —
  `xl-*` (PDF/DOCX) под GPL-3.0; Lexical, Plate.
- Модель «отчёт = JSON блоков + шаблон»; атомарные узлы со ссылкой на расчёт; версия = неизменяемая строка со
  снимком значений.

## C. LLM-шлюзы (для выбора «свой шлюз»)
- Bifrost (Go, Apache 2.0): ~11 мкс накладных при 5000 RPS, виртуальные ключи с бюджетами. —
  [benchmarks](https://www.getmaxim.ai/bifrost/resources/benchmarks)
- LiteLLM Proxy (MIT) — самый распространённый, но тяжёлый и с инцидентом 03.2026; Portkey (Apache 2.0 с 03.2026,
  с 05.2026 — Palo Alto Networks); Helicone — наблюдаемость. —
  [dupple](https://dupple.com/learn/best-llm-gateways), [klymentiev](https://klymentiev.com/blog/llm-gateway-guide)
- Хранение журнала: секционирование по дням, выгрузка старых разделов в S3. —
  [Crunchy Data](https://www.crunchydata.com/blog/auto-archiving-and-data-retention-management-in-postgres-with-pg_partman),
  [AWS](https://aws.amazon.com/blogs/database/archive-and-purge-data-for-amazon-rds-for-postgresql-and-amazon-aurora-with-postgresql-compatibility-using-pg_partman-and-amazon-s3)

## D. Встраиваемая аналитика (из ревью Codex, цикл 2)
- Signed / guest embedding: [Metabase](https://www.metabase.com/docs/latest/embedding/securing-embeds),
  [Superset](https://superset.apache.org/user-docs/using-superset/embedding/),
  [Power BI Embedded](https://learn.microsoft.com/en-us/power-bi/developer/embedded/generate-embed-token).
- Токены в URL утекают ([OWASP](https://community.owasp.org/vulnerabilities/Information_exposure_through_query_strings_in_url));
  `postMessage` — проверка origin ([MDN](https://developer.mozilla.org/en-US/docs/Web/API/Window/postMessage));
  `frame-ancestors`; Shadow DOM — не граница безопасности; CORS не удостоверяет пользователя.
