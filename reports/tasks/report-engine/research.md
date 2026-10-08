# report-engine — актуальная практика

Собрано 2026-10-07 (веб-поиск и чтение первоисточников четырьмя субагентами Claude; метаданные пакетов — PyPI JSON
API; расчёты факторного анализа и поведение `json.dumps` / `rfc8785` / PyYAML проверены локально на Python 3.12).
Для спеки `tasks/report-engine/spec.md`. Переиспользованы и перепроверены `docs/research/01-agentic-reports-practice.md`
и `docs/research/02-openrouter-print-gateways.md` в корне рабочего каталога.

Механизм общий: ни хоста, ни данных. Примеры ниже абстрактные; единственный числовой пример — опубликованный эталон
из литературы по методу (Q8), для модульных тестов.

## Вопросы

- Q1. Apache Ossie (OSI): версия, структура, официальная схема и валидатор; что брать в `dataset.yaml`.
- Q2. Валидатор JSON Schema 2020-12 для Python: что легче.
- Q3. JSON Schema тула из сигнатуры и docstring: брать библиотеку или писать своё.
- Q4. OpenRouter: tool calling, strict structured outputs, маршрутизация провайдера, `seed`, кэш, `usage.cost`, ошибки.
- Q5. Агентный цикл: фреймворк или свой; предохранители; формат трейса (OTel GenAI).
- Q6. HTTP-клиент: `httpx` / `openai` / stdlib.
- Q7. Подстановка `{{fact_id}}`: свой подстановщик или Jinja2; как ловить голые числа (в т. ч. русская запись).
- Q8. Факторный анализ: Kitagawa, LMDI-I (нули, отрицательные), проверка суммы, эталоны для тестов.
- Q9. Postgres-драйвер, READ ONLY, `SET LOCAL`, канонические типы.
- Q10. Agent Skills (`SKILL.md`): спецификация и Codex.
- Q11. Каноническая JSON-сериализация для sha256 (RFC 8785 JCS).
- Q12. Формат файлов пакета: PyYAML / ruamel.yaml / TOML / JSON.

## Ответы

### Q1. Apache Ossie (OSI)

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| В Apache Incubator с 06.2026, переименован в Ossie, репозиторий `apache/ossie`, Apache-2.0 | [ossie.apache.org](https://ossie.apache.org/updates/ossie-enters-apache-incubator/), анонс 2026-07-10 | стандарт живой, но инкубируемый |
| Релиза нет: `main` — `0.2.0.dev0`; единственный тег `osi-0.1.1-rc1` (2026-05-19). Корень между ними сменился: в 0.1.1 — `version, dialects, vendors, semantic_model[]`; в 0.2.0.dev0 — одна модель на документ | [github.com/apache/ossie](https://github.com/apache/ossie), `core-spec/spec.md` на 2026-10-07 | к версии Ossie не привязываться; брать словарь ключей |
| 0.2.0.dev0: корень `version, name, datasets` (обяз.), `description, ai_context, relationships, metrics, custom_extensions`; `datasets[]`: `name, source` (обяз.), `primary_key, unique_keys, description, ai_context, fields`; `fields[]`: `name, expression` (обяз.), `dimension.is_time, label, description, datatype, ai_context`; `metrics[]` (уровень модели): `name, expression`; `expression.dialects[{dialect, expression}]` (`ANSI_SQL`, `OSSIE_SQL_2026` и вендорские); `relationships[]`: `name, from, to, from_columns, to_columns`; `ai_context`: строка или `{instructions, synonyms, examples}`; `custom_extensions[]`: `{vendor_name, data}` | там же | подмножество для `dataset.yaml` |
| Схема `core-spec/ossie-schema.json` (draft 2020-12); валидатор `validation/validate.py` (схема, уникальность имён, ссылки relationships, синтаксис SQL) на `jsonschema>=4.26`, `pyyaml>=6.0.3`, `sqlglot`; на PyPI отдельного пакета нет | там же | схему можно вендорить; `sqlglot` не тянуть |
| Единиц, аддитивности, формата, иерархий, справочников значений в Ossie **нет** | там же | наше расширение — в `custom_extensions` (`vendor_name: neral-reports`) или свои ключи с экспортом |

### Q2. Валидация JSON Schema 2020-12

| Пакет | Релиз | Лицензия | 2020-12 | Вес / нативное |
| --- | --- | --- | --- | --- |
| `jsonschema` 4.26.0 | 2026-01-07 | MIT | да | + `attrs`, `referencing`, `jsonschema-specifications`, `rpds-py` 2026.9.1 (Rust, колесо 0,37 МБ); всего ~0,5 МБ, 5 колёс |
| `fastjsonschema` 2.22.2 | 2026-08-15 | BSD-3 | **нет** (04/06/07) | чистый Python |
| `jsonschema-rs` 0.58.6 | 2026-10-06 | MIT | да (`format` — только с `validate_formats=True`) | одно колесо 5,9 МБ |
| `pydantic` 2.13.5 | 2026-08-28 | MIT | произвольную схему не валидирует | `pydantic-core` 2 МБ |

Источники: PyPI JSON API 2026-10-07; [fastjsonschema docs](https://horejsek.github.io/python-fastjsonschema/);
[jsonschema-rs](https://github.com/Stranger6667/jsonschema/tree/master/crates/jsonschema-py). CVE по этим пакетам
целенаправленно не искались.

### Q3. Схема тула из сигнатуры и docstring

| Что есть | Источник | Для нас |
| --- | --- | --- |
| OpenAI Agents SDK `function_tool`: `inspect` + griffe (docstring) + pydantic | [docs](https://openai.github.io/openai-agents-python/tools/) | тянет pydantic и griffe |
| pydantic-ai: griffe + pydantic, `docstring_format`, `require_parameter_descriptions` | [docs](https://pydantic.dev/docs/ai/tools-toolsets/tools/) | то же |
| griffe 2.3.2 (2026-10-06) — теперь мета-пакет `griffelib` + `griffecli` | PyPI | лишняя зависимость ради docstring |
| Strict OpenAI: `additionalProperties:false` на каждом объекте, все свойства в `required`, необязательное — `type: [T, "null"]`, корень — object, не `anyOf`; не поддерживаются `allOf`, `not`, `if/then/else`, `dependent*`, `patternProperties`; поддерживаются `pattern`, `format` (date, date-time, uuid…), `minimum/maximum`, `minItems/maxItems` | [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs), 2026-10-07 | генератор сразу выдаёт strict-форму |

Свой генератор на `inspect.signature` + `typing.get_type_hints` + разбор Google-docstring (`Args:`) покрывает
нужное: `int/float/str/bool`, `list[T]`, `Literal` → `enum`, `T | None` → `[T,"null"]`, `TypedDict`/dataclass →
объект. Оценка ~150 строк (гипотеза), результат проверяется тем же `jsonschema`.

### Q4. OpenRouter (перепроверено 2026-10-07; обновляет `02-openrouter-print-gateways.md`)

| Тема | Что есть | Источник | Для нас |
| --- | --- | --- | --- |
| Неподдерживаемые параметры | по умолчанию **молча игнорируются**; `provider.require_parameters: true` — маршрут только к провайдерам, поддерживающим все параметры запроса | [provider-selection](https://openrouter.ai/docs/guides/routing/provider-selection.md), [parameters](https://openrouter.ai/docs/api/reference/parameters.md) | `require_parameters: true` обязателен (уже в спеке 3.1) |
| Противоречие | страница structured outputs: у неподдерживающего провайдера запрос «will fail with an error»; provider-selection/parameters: «ignored» | [structured-outputs](https://openrouter.ai/docs/guides/features/structured-outputs.md) vs provider-selection | не полагаться ни на одно: `require_parameters` + свой валидатор ответа |
| Tools | формат OpenAI; `tool_choice`: `auto/none/required/{function}`; `tools` — **в каждом запросе цикла**; `parallel_tool_calls` по умолчанию `true`, отключается `false` | [tool-calling](https://openrouter.ai/docs/guides/features/tool-calling.md) | цикл обрабатывает несколько tool calls в одном ответе либо выключает параллельность — решение спеки |
| Structured outputs | `response_format: {type: json_schema, json_schema: {strict: true, schema}}`; поддержка зависит от **эндпоинта** провайдера; «exact compliance is not guaranteed on every endpoint» | structured-outputs | ответ `write` валидируется схемой всегда |
| Лимиты strict (OpenAI) | ≤5000 свойств всего, ≤10 уровней вложенности, ≤1000 значений enum, ≤120 000 символов имён/enum/const | [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs), проверено 2026-10-07 (вторичный источник называл 100 уровней / 200 свойств — неверно) | `report validate` проверяет схему `write` на эти пределы |
| `provider.*` | `order`, `only`, `ignore`, `allow_fallbacks` (умолч. `true`), `data_collection` (`allow`/`deny`, умолч. `allow`), `zdr`, `sort`, `quantizations`, `max_price` | provider-selection | закреплять провайдера: `order:[один]`, `allow_fallbacks:false`, `data_collection: deny`, `zdr: true` |
| ZDR | `zdr: true` складывается (OR) с настройками аккаунта — ограничение можно добавить, не снять; кэш в памяти хранением не считается | [zdr](https://openrouter.ai/docs/guides/features/zdr.md) | C4 выполнимо параметром запроса |
| `seed`, `temperature` | `seed` — повторяемость не гарантирована, зависит от провайдера; `temperature` 0–2, умолч. 1.0 | parameters | Q2 спеки держится на фактах, не на `seed` |
| reasoning | `reasoning.effort` (`none…max`), `max_tokens`; рассуждения тратят `max_tokens` → пустой ответ с `finish_reason:"length"`; в цикле с тулами `reasoning_details` возвращать модели | [reasoning-tokens](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens.md) | `max_tokens` и `reasoning` — параметры `report.yaml → model`; `length` — отдельная ошибка |
| Prompt caching | авто: OpenAI, DeepSeek, Grok, Groq, Moonshot, Z.AI; явный `cache_control`: Anthropic, Gemini, Qwen; Anthropic запись ×1.25 (5 мин) / ×2 (1 ч), чтение ×0.1; sticky routing 10 мин, `session_id` / `x-session-id` | [prompt-caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching.md) | статичная часть промпта (семантика, методология, схемы тулов) — в начале и неизменна в прогоне; `session_id` = id прогона |
| `usage` | приходит **всегда** (`usage:{include:true}` устарел); `cost`, `cost_details.upstream_inference_cost`, `prompt_tokens_details.cached_tokens/cache_write_tokens`, `completion_tokens_details.reasoning_tokens`; в стриме — в последнем SSE | [usage-accounting](https://openrouter.ai/docs/guides/administration/usage-accounting.md) | стоимость и токены в трейсе — из ответа |
| Ошибки | 400, 401, 402 (нет кредитов), 403 (guardrail), 408, 429, 502, 503; тело `{error:{code,message,metadata}}`; ошибка посреди стрима — SSE `error` + `finish_reason:"error"` при HTTP 200; 429/503 — `Retry-After` | [errors-and-debugging](https://openrouter.ai/docs/api/reference/errors-and-debugging.md) | повтор только 408/429/502/503 с `Retry-After`; 400/401/402/403 — сразу ошибка прогона |
| Заголовки | `HTTP-Referer`, `X-OpenRouter-Title` (`X-Title` — для совместимости) | [app-attribution](https://openrouter.ai/docs/app-attribution.md) | необязательны; адрес и ключ — из `.env` |

### Q5. Агентный цикл и трейс

| Пакет | Версия (PyPI) | Зависимости | Предохранитель | Трейсинг |
| --- | --- | --- | --- | --- |
| `pydantic-ai-slim` | 2.54.0, 2026-10-03 | pydantic, httpx2, anyio, opentelemetry-api, pydantic-graph, genai-prices, griffelib | `UsageLimits.request_limit` — в коде умолчание 50 (документация говорит «no limits» — противоречие) | OTel / Logfire |
| `openai-agents` | 0.23.1, 2026-10-02 | openai, mcp, starlette, websockets, requests, pyjwt… (~12) | `max_turns`, умолч. 10 | **по умолчанию шлёт трейсы в OpenAI** (`tracing_disabled=True`) |
| `smolagents` | 1.26.0, 2026-05-29 | huggingface-hub, rich, jinja2, pillow, boto3… | `max_steps=20` | — |

- Anthropic, «Building effective agents» (2024-12-19): начинать с прямых вызовов API; фреймворки скрывают промпты и
  ответы и усложняют отладку — [источник](https://www.anthropic.com/engineering/building-effective-agents).
- OTel GenAI semantic conventions — статус **Development**; переехали в репозиторий
  [open-telemetry/semantic-conventions-genai](https://github.com/open-telemetry/semantic-conventions-genai) (коммит
  2026-10-06, своих релизов нет), база — core semconv v1.44.0 (2026-08-04). Инференс: `gen_ai.operation.name`
  (`chat`, `execute_tool`, `invoke_agent`), `gen_ai.provider.name` (`openrouter` в перечне нет — допускается своё),
  `gen_ai.request.model/temperature/seed/max_tokens`, `gen_ai.response.id/model/finish_reasons`,
  `gen_ai.usage.input_tokens/output_tokens/cache_read.input_tokens/cache_write.input_tokens/reasoning.output_tokens`,
  `gen_ai.conversation.id`. Тул: `gen_ai.tool.name`, `gen_ai.tool.call.id`; аргументы/результат и сообщения
  (`gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`) — opt-in, «SHOULD NOT capture by
  default».

### Q6. HTTP-клиент

| Пакет | Релиз | Статус |
| --- | --- | --- |
| `httpx` 0.28.1 | 2024-12-06 | релизов ~2 года; с 2026-02-27 issues закрыты, 1.0 — в закрытой разработке ([bswen, 03.2026](https://docs.bswen.com/blog/2026-03-05-httpx-library-status); вторичный источник) |
| `httpx2` 2.13.1 | 2026-09-23 | продолжение httpx от Pydantic с 05.2026 ([PyPI](https://pypi.org/project/httpx2/)): anyio, httpcore2, idna, truststore |
| `openai` 3.26.0 | 2026-10-06 | anyio, httpx2, jiter (Rust), pydantic, sniffio… — ≥ 9 пакетов, 2 нативных |
| `h11` < 0.16.0 | — | CVE-2025-43859 (request smuggling, CVSS 9.1) — [Tenable](https://tenable.com/cve/CVE-2025-43859) |
| stdlib `http.client` | Python 3.12 | таймаут соединения/чтения есть; общий дедлайн, повторы с `Retry-After`, SSE (`readline` + `data:`) — свой код |

Урок цепочки поставок: отравленные `litellm` 1.82.7/1.82.8 (2026-03-24), код в `.pth` исполнялся при любом старте
Python, ключи публикации угнаны через скомпрометированный CI-сканер —
[Snyk](https://snyk.io/es/blog/poisoned-security-scanner-backdooring-litellm/),
[Datadog](https://securitylabs.datadoghq.com/articles/litellm-compromised-pypi-teampcp-supply-chain-campaign/).

### Q7. Подстановка фактов и голые числа

| Что есть | Источник | Для нас |
| --- | --- | --- |
| Jinja2 3.1.6 (2025-03-05), зависит от MarkupSafe; обходы песочницы: CVE-2024-56326 и CVE-2024-56201 (≤3.1.4), CVE-2025-27516 (≤3.1.5, CVSS 8.8) — все при управлении атакующим текстом шаблона | [pallets/jinja advisories](https://github.com/pallets/jinja/security/advisories), PyPI | текст LLM — недоверенный шаблон (prompt injection из данных); движок не нужен |
| Proof-Carrying Numbers: число — токен со ссылкой на утверждение, проверяет рендерер, fail-closed | [arXiv 2509.06902](https://arxiv.org/abs/2509.06902v1), 2025-09 | совпадает со схемой `{{fact_id}}` |
| Доля числовых галлюцинаций у LLM 4–6,5% | [arXiv 2404.06162](https://arxiv.org/abs/2404.06162) | проверка обязательна |
| CLDR 48 `ru`: группы — U+00A0 (на практике и U+202F), дробная — запятая, процент `#,##0 %` с NBSP; LLM пишет минус U+2212 | cldr-json main | нормализовать до поиска цифр |
| Babel 2.18.0 `parse_number` — «limited functionality»; `number-parser` 0.3.2 — заброшен (2023), порядковые только англ. | [Babel](https://babel.pocoo.org/en/latest/numbers.html), [number-parser](https://github.com/scrapinghub/number-parser) | библиотеки не брать |
| Python `\d` без `re.ASCII` ловит цифры других письменностей | документация `re` | искать по NFKC-нормализованному тексту |

Схема проверки (вывод агентов, не стандарт): вырезать `{{…}}` → NFKC, U+00A0/U+202F/U+2009 → пробел, U+2212/U+2013
перед цифрой → `-` → любая цифра вне плейсхолдера — нарушение, кроме белого списка пакета; числа словами («вдвое»,
«треть») — словарь лемм пакета, предупреждение.

### Q8. Факторный анализ

| Что есть | Источник | Для нас |
| --- | --- | --- |
| Kitagawa симметричная: R = Σwᵢrᵢ, Σw = 1; состав = Σ(wᵢᵀ−wᵢ⁰)(rᵢᵀ+rᵢ⁰)/2; ставка = Σ(wᵢᵀ+wᵢ⁰)/2·(rᵢᵀ−rᵢ⁰); сумма = ΔR без остатка; формы с базой периода дают член взаимодействия ΣΔwΔr | [Das Gupta 1993](https://www2.census.gov/library/publications/1993/demographics/p23-186.pdf), [metricgate](https://metricgate.com/docs/kitagawa-decomposition) | mix/rate — симметричная форма |
| Категория с w = 0 в одном периоде: формула работает, но rᵢ отсутствующего периода не определена | там же | правило подстановки rᵢ — параметр тула, по умолчанию явное (например rᵀ := r⁰) |
| Эталон: Das Gupta 1993, Example 5.1 (13 групп, табл. 5.1–5.2): R = 44.727 → 47.694, Δ = 2.967; состав 1.227, ставка 1.740 | Das Gupta 1993 | **проверено локально**: 1.2269 + 1.7403, невязка 2e-16 — модульный тест `decompose` |
| LMDI-I аддитивный: ΔV = ΣₖΣᵢ L(Vᵢᵀ,Vᵢ⁰)·ln(xₖᵢᵀ/xₖᵢ⁰), L(a,b) = (a−b)/(ln a − ln b), L(a,a) = a; полная декомпозиция | Ang 2005, Energy Policy 33:867–871; Ang 2015, Energy Policy 86:233–238 | цепочки произведений |
| Тот же пример через LMDI: 1.2343 + 1.7329 = 2.9672 — **другое разбиение**, чем Kitagawa | проверено локально (самостоятельный расчёт, не публикация) | метод — параметр тула, фиксируется методологией пакета |
| Нули: Ang & Liu 2007 (Energy Policy 35:238–246) — замена на δ 1e-10…1e-20, сходится к пределу; при δ = 1e-10 невязка ~3e-10 | статья за платным доступом; предел проверен численно агентом | реализовать предел аналитически (новая категория — весь вклад фактору, бывшему нулём) |
| Отрицательные: при одном знаке L = (a−b)/ln(a/b) работает; при смене знака ln не определён | Ang & Liu 2007 (Energy Policy 35:739–742), текст недоступен | для метрик со сменой знака LMDI запрещён → Kitagawa / аддитивный вклад; ошибка тула, а не тихий результат |
| Готовые реализации: PyLMDI (GitHub, нет на PyPI) — ошибка `L(a,a)=0`; R `DasGuptR` 2.2.0 (CRAN 2026-08-04) — тесты без числовых ожиданий | [PyLMDI](https://github.com/xiwangxiang/PyLMDI) | эталоном не брать; тесты — опубликованный пример + свойства |

Проверка суммы: на float невязка ~1e-16…1e-14; допуск `|Σ − Δ| ≤ 1e-9·max(1, |V⁰|, |Vᵀ|)`. Decimal для `ln` не
нужен; вход из `numeric` → float в тулах, канон слепка — отдельно (Q11).

### Q9. Postgres-драйвер

| Пакет | Релиз | Лицензия | Поставка | READ ONLY |
| --- | --- | --- | --- | --- |
| `psycopg[binary]` 3.3.6 | 2026-09-18 | LGPL-3.0 | колесо 5,2 МБ, libpq внутри | `conn.read_only = True`; в транзакции `SET LOCAL lock_timeout/statement_timeout` ([docs](https://www.psycopg.org/psycopg3/docs/api/connections.html)) |
| `asyncpg` 0.32.0 | 2026-10-06 | Apache-2.0 | Cython, 3,8 МБ; только async | `transaction(readonly=True)` — не подтверждено |
| `pg8000` 1.31.5 | 2025-09-14 | BSD-3 | чистый Python + `python-dateutil`, `scramp`, `asn1crypto` | только SQL `START TRANSACTION READ ONLY` |

Типы: `numeric` → `Decimal` (asyncpg — по [документации](https://magicstack.github.io/asyncpg/current/usage.html);
psycopg/pg8000 — по памяти), `date` → `date`, `timestamptz` → aware `datetime` (в psycopg — в поясе сессии), `NULL` →
`None`. Для канона — `SET LOCAL TIME ZONE 'UTC'`.

### Q10. Agent Skills

| Что есть | Источник | Для нас |
| --- | --- | --- |
| Обяз.: `name` (1–64, `a-z0-9-`, без `--` и крайних дефисов, = имя каталога), `description` (1–1024: что делает и когда применять). Необяз.: `license`, `compatibility` (≤500), `metadata` (str→str), `allowed-tools` (эксп.) | [agentskills.io/specification](https://agentskills.io/specification) (дата на странице не указана) | frontmatter `create-ai-report` |
| Каталог: `SKILL.md` + `scripts/`, `references/`, `assets/` (ссылки — один уровень); тело < 5000 токенов, **SKILL.md < 500 строк** | там же | справка по формату пакета — в `references/` |
| Валидатор `skills-ref validate` — «только для демонстрации» | [skills-ref](https://github.com/agentskills/agentskills/tree/main/skills-ref) | проверять своим тестом |
| Anthropic: в `name` нельзя «anthropic»/«claude», без XML-тегов; поиск `~/.claude/skills/`, `.claude/skills/` | [Claude docs](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview) | — |
| Codex: `$CWD/.agents/skills` вверх до корня репозитория, `~/.agents/skills`, `/etc/codex/skills`; вызов `$name` или по описанию; бюджет списка скиллов ≤2% контекста / 8000 символов; необяз. `agents/openai.yaml` | [learn.chatgpt.com/docs/build-skills](https://learn.chatgpt.com/docs/build-skills) | скилл — в `.claude/skills/`, доступ Codex — ссылкой `.agents/skills` |

### Q11. Каноническая сериализация (RFC 8785 JCS)

| Что есть | Источник | Для нас |
| --- | --- | --- |
| `rfc8785` 0.1.4 (2024-09-27, Apache-2.0, один файл 7 КБ, без зависимостей): отвергает `Decimal`, `NaN/inf`, целые вне ±(2⁵³−1); float — по ECMAScript (`1.0→1`); ключи — по UTF-16 | [trailofbits/rfc8785.py](https://github.com/trailofbits/rfc8785.py); поведение проверено локально | эталон в тестах, не зависимость |
| `canonicaljson` 2.0.0 — канон Matrix, не JCS | PyPI | не брать |
| `json.dumps(sort_keys=True, separators=(',',':'), ensure_ascii=False, allow_nan=False)` отличается от JCS только float (`1.0` vs `1`) и порядком ключей вне BMP | проверено локально | без float в слепке совпадает с JCS |

### Q12. Формат файлов пакета

| Библиотека | Версия, дата | Поставка | Замечания |
| --- | --- | --- | --- |
| PyYAML 6.0.3 | 2025-09-25 | колёса cp310–cp314 manylinux/musllinux, MIT | YAML 1.1: `safe_load` даёт `no/on → bool`, `2026-10-07 → date`, `017 → 15` (проверено локально); нужен валидатору Ossie |
| ruamel.yaml 0.19.1 | 2026-01-02 | одно `py3-none-any`, MIT | YAML 1.2 (`no` — строка), сохраняет комментарии |
| strictyaml 1.7.3 | 2023-03-10 | тянет `python-dateutil` | не развивается |
| `tomllib` / `json` | stdlib | 0 зависимостей | TOML неудобен для вложенных списков метрик |

## Выводы для спеки

- **В1. Зависимости ядра — три пакета:** `PyYAML` (`safe_load`), `jsonschema` (2020-12; тянет `attrs`, `referencing`,
  `jsonschema-specifications`, `rpds-py`), `psycopg[binary]` — только в переходнике Postgres (extra). LLM-клиент,
  агентный цикл, генератор схем тулов, подстановщик, детектор чисел, JCS-канон — свой код на stdlib. → раздел
  «Зависимости»: перечень с закреплёнными версиями и `--require-hashes`, поставка колёсами; лицензия LGPL-3.0 у
  psycopg — отметить владельцу. → Q2, Q6, Q9, Q12; инцидент `litellm`.
- **В2. Формат пакета — подмножество Ossie 0.2.0.dev0 как словарь имён, без привязки к версии.** Берём `datasets`
  (`name, source, primary_key, fields{name, expression, dimension.is_time, label, datatype, ai_context}`), `metrics`
  (`name, expression.dialects[ANSI_SQL]`), `relationships`, `ai_context`. Единицы, формат, аддитивность, иерархии,
  справочники значений — наше расширение (свои ключи или `custom_extensions`). JSON Schema пакета — своя, совместимая;
  YAML-ловушки 1.1 закрываются схемой (`type: string` для дат/кодов). → Q1, Q12.
- **В3. LLM-клиент — свой на `http.client` к OpenAI-совместимому `/chat/completions`.** Обязательные параметры:
  `provider: {order:[один], allow_fallbacks:false, require_parameters:true, data_collection:"deny", zdr:true}`,
  `tools` в каждом запросе, `parallel_tool_calls` — явное значение (рекомендация: `false` ради повторяемости порядка
  фактов, либо цикл обрабатывает все вызовы ответа по порядку), `session_id` = id прогона. Повторы только
  408/429/502/503 с `Retry-After`; `finish_reason:"length"` и ошибка в теле — отдельные коды ошибок. Ответ `write`
  всегда валидируется схемой (strict не гарантирован эндпоинтом). `report validate` проверяет схему `write` на
  пределы strict (≤5000 свойств, ≤10 уровней, ≤1000 enum, без `allOf/not/if/patternProperties`). Стоимость — из
  `usage.cost`. → Q4.
- **В4. Агентный цикл — свой, без фреймворка;** предохранитель — счётчик вызовов модели (умолч. 50, как
  `request_limit` pydantic-ai) + общий дедлайн. Трейс — JSON с именами полей по OTel GenAI semconv
  (`gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.usage.*`, `gen_ai.tool.name`, `gen_ai.tool.call.id`) и
  записанной версией конвенций (статус Development); тексты сообщений — отдельный раздел трейса, ключ и секреты не
  пишутся. → Q5.
- **В5. Схема тула — своим генератором** (`inspect` + `typing` + Google-docstring) сразу в strict-форме
  (`additionalProperties:false`, все поля в `required`, `[T,"null"]`); неподдерживаемый тип аннотации — ошибка
  `validate`. → Q3.
- **В6. Подстановка — свой подстановщик `{{fact_id}}`** (ASCII-id, неизвестный id — ошибка, остатки `{{ {% {#` —
  ошибка, формат задаёт факт/семантика, а не модель); Jinja2 для текста модели не применять. Детектор голых чисел —
  fail-closed: NFKC + нормализация пробелов и минусов, любая цифра вне плейсхолдера — нарушение, белый список и
  словарь чисел словами — в пакете (числа словами — предупреждение). → Q7.
- **В7. `decompose`:** методы `additive`, `kitagawa` (симметричная, без остатка), `lmdi` (LMDI-I, нули — аналитическим
  пределом, смена знака — ошибка тула); метод выбирает методология пакета (методы дают разное разбиение одних данных).
  Тождество `|Σ − Δ| ≤ 1e-9·max(1,|V⁰|,|Vᵀ|)` — проверка тула и F7. Модульные тесты: Das Gupta 1993 Example 5.1
  (1.227 / 1.740), свойства (полнота, обратимость во времени, предел нуля). → Q8.
- **В8. Слепок и id фактов — канон без float:** `numeric`/`Decimal` → нормализованная десятичная строка
  (`-0 → 0`, без экспоненты), даты — ISO, `timestamptz` — UTC с `Z` (`SET LOCAL TIME ZONE 'UTC'`), `NULL` → `null`,
  целые — в ±(2⁵³−1); сериализация `json.dumps(sort_keys, (',',':'), ensure_ascii=False, allow_nan=False)` UTF-8 →
  sha256; совместимость с JCS проверяет тест с `rfc8785`. Транзакция переходника: `conn.read_only` + `SET LOCAL
  lock_timeout / statement_timeout`. → Q9, Q11.
- **В9. Скилл `create-ai-report`:** frontmatter по agentskills.io (`name` = каталог, `description` ≤1024 с «когда
  применять»), SKILL.md < 500 строк, справка по формату пакета — в `references/`, команды CLI с `--json`; формат
  проверяет свой тест (официальный валидатор — демонстрационный). → Q10.

## Не подтверждено

- Поведение OpenRouter при `strict` у неподдерживающего провайдера без `require_parameters`: документация
  противоречит сама себе (ошибка vs игнор).
- Ограничения strict-схем у не-OpenAI провайдеров через OpenRouter (Anthropic, Gemini) — не проверялись.
- Серверный таймаут OpenRouter на запрос — не найден; нужен свой клиентский.
- Точные правила Ang & Liu 2007 для нулей (таблица случаев) и для отрицательных значений — статьи за платным доступом;
  аналитический предел для нуля проверен только численно.
- Числовой пример LMDI из Ang 2005 — недоступен; LMDI-эталон 1.2343 / 1.7329 — собственный расчёт.
- `asyncpg.transaction(readonly=True)` и тип `numeric → Decimal` у psycopg / pg8000 — по памяти (на решение не влияют:
  выбран psycopg, тип проверит модульный тест).
- Статус `httpx` — по вторичному источнику; на решение не влияет (stdlib).
- CVE у `jsonschema`, `rpds-py`, `psycopg`, PyYAML 6.0.3 через OSV целенаправленно не сверялись — сделать при
  закреплении версий.
- Дата/версия спецификации agentskills.io на странице не указана.

## Источники

Дата обращения для всех — 2026-10-07.

- [Apache Ossie — репозиторий](https://github.com/apache/ossie), [вход в инкубатор](https://ossie.apache.org/updates/ossie-enters-apache-incubator/)
- [OpenRouter: parameters](https://openrouter.ai/docs/api/reference/parameters.md), [provider selection](https://openrouter.ai/docs/guides/routing/provider-selection.md), [structured outputs](https://openrouter.ai/docs/guides/features/structured-outputs.md), [tool calling](https://openrouter.ai/docs/guides/features/tool-calling.md), [ZDR](https://openrouter.ai/docs/guides/features/zdr.md), [prompt caching](https://openrouter.ai/docs/guides/best-practices/prompt-caching.md), [reasoning tokens](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens.md), [usage accounting](https://openrouter.ai/docs/guides/administration/usage-accounting.md), [errors](https://openrouter.ai/docs/api/reference/errors-and-debugging.md), [app attribution](https://openrouter.ai/docs/app-attribution.md)
- [OpenAI Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)
- [OTel GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai)
- [Anthropic — Building effective agents](https://www.anthropic.com/engineering/building-effective-agents)
- [OpenAI Agents SDK — tools](https://openai.github.io/openai-agents-python/tools/), [pydantic-ai — tools](https://pydantic.dev/docs/ai/tools-toolsets/tools/)
- PyPI JSON API: jsonschema, rpds-py, fastjsonschema, jsonschema-rs, pydantic, griffe, httpx, httpx2, openai, psycopg, asyncpg, pg8000, rfc8785, canonicaljson, PyYAML, ruamel.yaml, strictyaml, Jinja2, Babel, pydantic-ai-slim, openai-agents, smolagents
- [psycopg 3 — connections](https://www.psycopg.org/psycopg3/docs/api/connections.html), [asyncpg — usage](https://magicstack.github.io/asyncpg/current/usage.html)
- [trailofbits/rfc8785.py](https://github.com/trailofbits/rfc8785.py)
- [Jinja security advisories](https://github.com/pallets/jinja/security/advisories)
- [Proof-Carrying Numbers, arXiv 2509.06902](https://arxiv.org/abs/2509.06902v1), [arXiv 2404.06162](https://arxiv.org/abs/2404.06162)
- [Babel numbers](https://babel.pocoo.org/en/latest/numbers.html), [number-parser](https://github.com/scrapinghub/number-parser)
- [Das Gupta 1993, Standardization and Decomposition of Rates](https://www2.census.gov/library/publications/1993/demographics/p23-186.pdf), [Kitagawa decomposition](https://metricgate.com/docs/kitagawa-decomposition), [PyLMDI](https://github.com/xiwangxiang/PyLMDI)
- [Agent Skills specification](https://agentskills.io/specification), [skills-ref](https://github.com/agentskills/agentskills/tree/main/skills-ref), [Claude Agent Skills](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview), [Codex skills](https://learn.chatgpt.com/docs/build-skills)
- [h11 CVE-2025-43859](https://tenable.com/cve/CVE-2025-43859), [инцидент litellm — Snyk](https://snyk.io/es/blog/poisoned-security-scanner-backdooring-litellm/), [Datadog](https://securitylabs.datadoghq.com/articles/litellm-compromised-pypi-teampcp-supply-chain-campaign/), [статус httpx — bswen](https://docs.bswen.com/blog/2026-03-05-httpx-library-status)
