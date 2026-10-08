# report-engine — каталог приёмки

Спека 0.12, критерии A1–A39 → сквозные тесты в `neral-e2e`, ветка `test/report-engine`, каталог
`tests/reports/report-engine/`. Чёрный ящик: CLI `report` (`REPORTS_CLI`, по умолчанию `$REPORTS_REPO/.venv/bin/report`),
Postgres теста в контейнере из локального `postgres:16`, страницы отчёта — в локальном `chrome-headless-shell`
(`lib/chrome.py`: свой клиент по `--remote-debugging-pipe`, без зависимостей; путь — `REPORTS_CHROME` или кэш Playwright), данные создаёт тест; модель — управляемая заглушка
OpenAI-совместимого API (`lib/llm_stub.py`). Хоста и его данных тесты не знают: пакеты и данные синтетические
(`report_engine_pkgs.py`); пакеты — в составе спеки 0.6: `report.yaml` (с разделами `claims`, `layout`,
`checks`, `cases`), `dataset.yaml`, `methodology.md`, по необходимости `queries.sql`, `tools.py`. Все тесты — маркер `local`; A10 со сменой схемы — ещё `destructive` (только своя база
теста); A16 — `live` (платный, `E2E_LIVE=1`).

Запуск: `REPORTS_REPO=../reports DEMO_REPO=../demo .venv/bin/pytest tests/reports -m local` из `neral-e2e`.

| T | A | R | Условие → действие → ожидаемый результат | Тест |
| --- | --- | --- | --- | --- |
| T1 | A1 | R3, R4 | `report new` → `validate --json` → `ok`, ошибок 0 | `test_package.py::test_T1_new_package_validates` |
| T1b | A1 | R1–R3 | эталонный синтетический пакет теста проходит `validate` | `test_T1b_synthetic_package_validates` |
| T2 | A2 | R3, R12, R16, R22 | пакет с 12 ошибками во всех частях → код 1, все найдены за проход, у каждой `file/path/code/message/hint` | `test_T2_validate_reports_all_errors` |
| T3 | A3 | R2 | `format_version: "2.0"` → `unsupported_format` | `test_T3_unsupported_format_version` |
| T4 | A4 | R5, R8, R9, R13, R18 | прогон с вызовом тула агентом → 4 артефакта, код 0; числовые блоки связаны с фактами; чужая область данных не попала; ссылки подставлены | `test_run.py::test_T4_run_builds_document_from_facts` |
| T5, T5b | A5 | R8, R14а | голое число → повтор `write` с текстом ошибки → успех; голое число дважды → `checks_failed` | `test_T5_*` |
| T6 ×4 | A6 | R14б–д, R15 | несуществующий факт, ложный предикат, ложное правило, причинность без причинной строки → провал своей проверки | `test_T6_checks_reject[...]` |
| T7 | A7 | R11 | модель бесконечно вызывает тулы → ровно 50 вызовов, `loop_guard` | `test_T7_loop_guard` |
| T8, T8b | A8 | R9, R26 | два прогона → `facts.json` побайтно равны; `replay` → `facts.json` и `document.json` побайтно равны прогону | `test_snapshot.py::test_T8_*` |
| T9–T9c | A9 | R21 | `replay` при изменённых данных и недоступном источнике — данные слепка; запрос не из слепка → `snapshot_miss`; изменён пакет → `package_mismatch` | `test_T9_*` |
| T10, T10b | A10 | R20 | подмена рабочей схемы во время прогона → перезапуск, F0 и F1 — одной версии, `strict`; подмена при каждой попытке → `consistency_lost` после 3 попыток | `test_T10_*` (`destructive`) |
| T10c | A10 | R20 | уровень `version`: метка сменилась → перезапуск, версия в документе новая | `test_T10c_version_label_changed_restarts` |
| T11 | A11 | R22, R23 | все запросы к модели: ключ в `Authorization`, `X-Report-Id/X-Run-Id/X-Step`, `provider`, `temperature`, `seed`, `session_id`, без `parallel_tool_calls` по умолчанию, strict на `write`; T11b — `parallel_tool_calls` из пакета передаётся; T11c — несколько вызовов тулов в одном ответе выполняются в порядке ответа; ключа нет в артефактах и выводе | `test_run.py::test_T11*` |
| T12 | A12 | R10 | код пакета при импорте (validate, run) и вызове не видит ключа модели и пароля источника; к модели из тулов — только факты; длинный строковый факт → `tool_error` | `test_T12_package_code_has_no_secrets` |
| T13–T13l | A13 | R16, R17 | `compare` (в т. ч. база 0), `additive` (рост, падение, обнуление, Δ = 0), `kitagawa` по формуле, `lmdi` — тождество с нулём и `tool_error` при смене знака, `top_contributors`, `trend`; компенсирующие изменения при Δ = 0; пустая выборка — `null`; два нулевых множителя LMDI — эффект поровну | `test_tools.py` |
| T14, T14b | A14 | R18 | запрос с записью → `source_error`, данные не изменились; ответ сверх `max_rows` → `source_error` | `test_snapshot.py::test_T14_*` |
| T15 | A15 | R25 | `SKILL.md`: frontmatter, `name` = каталог, `description` ≤ 1024, < 500 строк; упомянутые команды отвечают на `--help`, ссылки на файлы целы | `test_package.py::test_T15_skill_format` |
| T16 | A16 | R22 | живая модель (`live`, по команде владельца) → код 0, стоимость в трейсе, ключа нет в артефактах | `test_live.py::test_T16_live_model_run` |
| T17 | A17 | R27 | в `neral_reports/` и `skills/` нет слов из словаря хостов (`DEMO_REPO` → имена сценариев, `E2E_HOST_WORDS`) | `test_package.py::test_T17_module_knows_no_host` |
| T17b | — | R6 | `new/validate/run/replay --help` — код 0 | `test_T17b_cli_help_lists_commands` |
| T18–T18e | A18 | R22, R8 | 429 ×2 → успех с паузой `Retry-After`; 429 ×3 → `llm_error`; 400/500 без повтора; `length` → `llm_truncated`; ответ не по схеме → `form` и повтор | `test_run.py::test_T18*` |
| T19–T19c | A19 | R11, R29 | без `LLM_TIMEOUT_S` → `config_missing`, к модели ни запроса; `.env` дополняет; окружение сильнее `.env` | `test_T19*` |
| T20 | §4 | R18 | источник недоступен → `source_error`, код 3, модель не вызывалась | `test_T20_source_unavailable` |
| T21 | §4 | R10 | тул упал на `prepare` → `tool_error`, трейс есть, документа нет | `test_T21_tool_error_on_prepare` |
| T22 | §4 | R10 | тул упал на `agent` → ошибка в следующем запросе к модели, прогон успешен, вызов с ошибкой в трейсе | `test_T22_tool_error_on_agent_goes_to_model` |
| T23 | §4 | R8 | SIGINT во время `agent` → документа нет, трейс есть | `test_T23_interrupt_leaves_no_document` |
| T24 | — | R6 | `--json` — объект `ok/code/errors/out` | `test_T24_json_output_contract` |

| T31 | A31 | R1, R41, R43 | пакет из трёх файлов → `validate` ok, `run` по макету `standard`, факты равны данным | `test_universal.py::test_T31_three_files_package` |
| T32 | A32 | R43 | `--show-sql` показывает построенный запрос; поле не из описания — ошибка; значение фильтра с SQL-инъекцией уходит параметром, данные целы | `test_T32_show_sql_and_safety` |
| T33 | A33 | R42 | Б наследует А, заголовок переопределён; изменение А → `package_mismatch` у `replay` Б; цикл `extends` → ошибка | `test_T33_extends` |
| T34 | A34 | R41 | готовый тип `driver` проверяет строку по умолчанию модуля | `test_T34_preset_kind_checks` |
| T35 | A35 | R4 | `report new --source --table` → черновик описания данных с полями и показателями, `validate` ok | `test_T35_new_from_table` |
| T37 | A37 | R18 | RLS по `reports.scope` и роль без `BYPASSRLS`: SQL без фильтра даёт только строки области | `test_universal.py::test_T37_scope_reaches_rls` |
| T38 | A38 | R22 | HTTP 200 с `error` в теле → `llm_error`, без повтора | `test_run.py::test_T38_error_in_body` |
| T51 | A39 | R34, R37 | свой блок с числом не из фактов → `lint` предупреждение `unverified_number`, `ok` true, код 0; на чистом пакете предупреждений нет | `test_visual.py::test_T51_unverified_number_warning` |
| T36 | A36 | R43, R44 | свои `queries.sql` и построенные запросы → одинаковые факты | `test_T36_built_and_custom_queries_agree` |
| T40 | A20 | R35, R36 | `report.html` без сети: листы A4, все блоки на листах, значение факта в KPI, «стр. N из M», нет сети и ошибок консоли | `test_visual.py::test_T40_report_html_sheets` |
| T41 | A21 | R30, R31 | токены пакета перекрывают тему `default` (`--nr-color-accent`) | `test_T41_theme_tokens_override` |
| T42 | A22 | R30, R31 | `print.css` пакета перекрывает токены и применяется к заголовкам | `test_T42_package_css_wins` |
| T43 | A23 | R33 | свой график Vega-Lite и пресеты `bar`, `waterfall` → SVG, без ошибок консоли | `test_T43_charts` |
| T44 | A24 | R31, R34, §4 | свой блок рисуется; внешний запрос не доходит (локальный сервер без обращений), `lint` — `external_request`; падающий блок — плашка, `lint` — `console_error` | `test_T44_custom_blocks` |
| T45 | A25 | R36 | длинный текст и таблица — ≥ 3 листов, блоки в границах листов, ручной разрыв, шапка таблицы на каждой части, заголовок не последний | `test_T45_pagination` |
| T45b | A25 | R36 | таблица с повтором ключа, без ключа, с числом строкой вне ключа → `tool_error` | `test_T45b_bad_tables` |
| T46 | A26 | R37 | чистый пакет — `ok`; `overflow`, `contrast` (с id блока), `empty_page`; поля проблемы | `test_T46_lint` |
| T47 | A27 | R35, R39 | `render --png` — PNG на каждый лист, пропорции A4; без браузера — `render_unavailable`, HTML есть | `test_T47_png_pages` |
| T48 | A28 | R38 | `render` дважды — побайтно равный HTML; правка CSS пакета — `render_changed` | `test_T48_render_repeatable` |
| T49 | A29 | R36 | печать в PDF из Chromium — страниц столько же, сколько листов | `test_T49_print_matches_sheets` |
| T50 | A30 | R40, R45 | скилл описывает минимальный путь и цикл `render --png` → `lint`; `render`, `lint --help` | `test_T50_skill_design_loop` |
**Покрытие.** A1–A39 — все; R1–R45 — через A (R45 — скилл, проверка T15) (R7 — косвенно: модель получает только тулы, SQL нет в контракте;
R24 — неявно, порядок сообщений не проверяется сквозным тестом, проверка — модульная, этап 4; R28 — проверка
репозитория на этапе 4: закрепление с хэшами). Отказы раздела 4 — T18–T23.

**Ручных проверок нет.** Только с командой владельца — T16 (платный).

**Красная проверка (2026-10-07, спека 0.12):** 76 тестов падают по ожидаемой причине — нет CLI (`make venv` в `neral-reports`),
нет `skills/create-ai-report/SKILL.md`, нет `neral_reports/`; T16 пропущен без `E2E_LIVE=1`. Обвязка проверена
отдельно: подмена схемы меняет OID, заглушка отдаёт факты, 429 с `Retry-After`, поток SSE.
