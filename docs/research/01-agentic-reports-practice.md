# Обзор практики 2025–2026: агентные аналитические отчёты поверх BI

Собрано 2026-10-07 (субагент Claude, веб-поиск). Основа решений спецификации — разделы 2, 3.2, 3.3, 6 `reports/docs/spec.md`.

**Главное.** Индустрия сошлась на схеме: декларативная семантика (YAML) → агент через тулы/MCP → *все числа считает
код*, LLM только выбирает расчёты и интерпретирует, с обязательными ссылками на факты и механическим валидатором.
«0% расхождения цифр» недостижимо через модель (инференс недетерминирован даже при temperature=0 из-за
batch-invariance ядер GPU) — только архитектурно: цифры попадают в текст подстановкой из результатов тулов.

## 1. Семантический слой
- **OSI / Apache Ossie**: Snowflake, dbt Labs, Salesforce и др. (09.2025), спецификация финализирована 01.2026, 30+
  участников (Cube, Databricks, Qlik, Lightdash), в Apache Incubator с 06.2026. YAML/JSON: datasets, fields, metrics,
  relationships, блок `ai_context` для агентов; конвертеры dbt. —
  [Snowflake](https://www.snowflake.com/en/blog/open-semantic-interchanges-specs-finalized/),
  [dbt](https://courses.getdbt.com/blog/the-osi-spec-updates),
  [Ossie](https://ossie.apache.org/updates/ossie-enters-apache-incubator/),
  [GitHub](https://github.com/open-semantic-interchange/OSI)
- **dbt MetricFlow** — открыт, но тянет dbt. **Cube** — сервер + собственный MCP; позиция (09.2026): агент выбирает
  «сертифицированные» метрики, не пишет SQL, «доказательство под каждое утверждение». —
  [Cube](https://cube.dev/articles/semantic-layer-for-ai-agents-2026)
- **Лёгкий вариант без dbt**: Boring Semantic Layer (Python поверх Ibis, MCP, contribution analysis). —
  [BSL](https://github.com/boringdata/boring-semantic-layer)

**Взято:** свой `dataset.yaml` — подмножество Ossie; исполнение своим кодом поверх SQL.

## 2. «Расчёты в коде, LLM интерпретирует»
- `tool_choice: required` на количественных шагах; структурированный вывод с `source` у каждого числа; механическая
  сверка; число без источника = дефект. — [tianpan.co, 05.2026](https://tianpan.co/blog/2026-05-17-agent-narrated-a-number-it-should-have-computed)
- Ограничения надёжнее вне цикла генерации (фреймворк, не промпт); цитаты без проверки точность не поднимают. —
  [arkforge](https://arkforge.tech/en/blog/hallucinations-at-system-boundaries/)
- Недетерминизм: 1000 прогонов при temperature=0 → 80 разных ответов. —
  [разбор Thinking Machines](https://www.morphllm.com/defeating-nondeterminism-llm-inference)

**Взято:** факты с id, текст с `{{fact_id}}`, валидатор голых чисел.

## 3. Стабильность и качество выводов
- **pass^k** (успех во всех k прогонах): τ-bench — GPT-4o 0,60 при k=1 → 0,38 при k=4. —
  [τ-bench](https://arxiv.org/pdf/2406.12045), [ReliabilityBench 2026](https://arxiv.org/pdf/2601.06112)
- Claim extraction → сверка (DeepEval Faithfulness, DAG-метрики). — [DeepEval](https://www.deepeval.com/docs/metrics-faithfulness)
- LLM-судья нестабилен: ~13,6% переворотов парных предпочтений. — [arXiv 2606.19544](https://arxiv.org/abs/2606.19544)
- Фреймворки: DeepEval/promptfoo (promptfoo куплен OpenAI в 03.2026), Braintrust/LangSmith, Inspect.

**Взято:** выводы — структурированные утверждения, расхождение = 1 − F1 детерминированно; судья — только для текста.

## 4. Упаковка: Agent Skills и MCP
- `SKILL.md` — открытый стандарт (Anthropic, 12.2025), 40+ клиентов, включая Codex и Claude Code. —
  [noqta](https://noqta.tn/en/news/skill-md-open-standard-30-ai-coding-tools-adoption-2026)

**Взято:** скилл `create-ai-report`; пакет отчёта — каталог частей; MCP — позже.

## 5. Факторный анализ
- Kitagawa (mix/rate), LMDI для мультипликативных цепочек, Shapley для многих факторов. —
  [koji.so](https://www.koji.so/docs/mix-shift-rate-composition-decomposition), [arXiv 2608.29735](https://arxiv.org/pdf/2608.29735),
  [BytePlus DataWind](https://docs.byteplus.com/zh-CN/docs/DataWind/Measure_Attribution_-_Algorithm)

**Взято:** тул `decompose` с проверкой «сумма вкладов = Δ».

## 6. Агентный рантайм
- PydanticAI — лёгкий, для линейного «вход → тулы → структурированный выход»; LangGraph — сложные графы;
  в PydanticAI есть `OpenRouterModel`. — [ertas](https://www.ertas.ai/compare/pydantic-ai-vs-langgraph)
- OpenRouter: `provider.order` + `allow_fallbacks:false` + `require_parameters:true`, `seed`. —
  [Provider routing](https://openrouter.ai/docs/features/provider-routing)

**Взято:** свой тонкий цикл; гибрид — обязательное кодом до модели.
