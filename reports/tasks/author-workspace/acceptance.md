# author-workspace — приёмка

Каталог критериев спеки 0.4 (раздел 5, A1–A31; раздел 4 — сбои) → сквозные тесты `neral-e2e`, ветка
`test/author-workspace`, каталог `tests/reports/author-workspace/`. Проверяемая система — чёрный ящик: процессы
`reports-service migrate | api | worker` и CLI `report` из рабочего дерева `REPORTS_REPO`, HTTP, страница черновика в
`chrome-headless-shell`, база. Модель — управляемая заглушка (`lib/llm_stub.py`), база сервиса и источник — Postgres
теста, пакет и данные — синтетика набора `report-engine`, сервис — набор `reports-service` (`rs_kit.Service`) с
разделом `authors` конфига.

Автор в тестах видит только CLI и ключ: у процесса `report` свой `HOME` (файл ключей), окружение без DSN и ключа
модели; ключ — `REPORT_TOKEN` или `report login`. Отчёт автора — `author_sales`; `sales_change` ведёт каталог.

Маркеры: все тесты `local` (свой сервис и Postgres теста, против сервера — нет); T29 — ещё `live` (настоящая модель,
по команде владельца, `E2E_LIVE=1`). `destructive` нет: стенд compose не поднимается.

## Запуск

На A2 (`~/e2e-run`, правило владельца — все прогоны там):

```bash
cd e2e
REPORTS_REPO=../reports .venv/bin/pytest tests/reports/author-workspace -v -s -m "not live"
E2E_WHEELHOUSE=<каталог колёс PyYAML, jsonschema и их зависимостей> …   # T1, см. вопрос В1
E2E_LIVE=1 LLM_API_KEY=… .venv/bin/pytest tests/reports/author-workspace -m live    # T29, платный
```

Без сборки образов и скачивания: `postgres:16` уже на A2, сервис и CLI — `make venv` в `reports`. Страница черновика
(T10, T11) требует `chrome-headless-shell` (`lib/chrome.py`; на A2 его нет — поставить по команде владельца перед
этапом 5).

## Каталог

| T | A | R | Условие → действие | Ожидаемо | Где | Тест |
| --- | --- | --- | --- | --- | --- | --- |
| T1 | A1 | R4 | сервис поднят → скачать `skill.tar.gz` и колесо (`/author/…`); чистый venv, `pip --no-index` | скилл — gzip; колесо ≤ 2 МБ, `Requires-Dist` ⊆ {PyYAML, jsonschema}; установка без PyPI; `report --help` с `draft`, `publish`; нет `psycopg`, `starlette`, `cryptography` | локально | `test_workspace.py::test_T1_wheel_and_skill_from_service` |
| T2 | A2 | R1, R2 | `report init <каталог> --api --installation`; `report new` | `AGENTS.md`, `CLAUDE.md` → `AGENTS.md`, `SKILL.md` в `.claude/skills/` и `.agents/skills/`, `.report` в `.gitignore`; заготовка пакета; ключа в каталоге нет | локально | `test_workspace.py::test_T2_init_creates_workspace_without_key` |
| T3 | A3 | R8 | `report login` с неверным, затем верным ключом из stdin; `REPORT_TOKEN` с неверным ключом; `logout` | неверный — код 2, файла нет; верный — `~/.config/neral-reports/credentials.json` `0600` вне каталога; `REPORT_TOKEN` сильнее файла; `logout` удаляет | локально | `test_workspace.py::test_T3_login_stores_key_outside_workspace` |
| T4 | A3 | R8 | `login` → `draft` → `versions`, `sources` | ключа нет в выводе CLI, `.report/`, трейсе черновика, журналах `api` и `worker` | локально | `test_workspace.py::test_T4_key_never_leaks` |
| T5 | A4 | R3 | `sources`, `tables main`, `new x_sales --table data.sales`, `draft`; ручка описания таблицы | таблицы схемы `data`; столбцы и типы в `dataset.yaml`; ни DSN, ни значений текстовых столбцов в ответах; заготовка проходит `validate` сервиса (версия есть) | локально | `test_data.py::test_T5_tables_and_new_from_table` |
| T6 | A5 | R5, R10–R13 | `report draft` пакета-образца | `ready`, версия 1, `run_id`; `lint` чист; `.report/drafts/1/`: `result`, `document`, `facts`, `trace`, `pages/page-*.png`; PNG и через `…/pages/1.png`; код 0 | локально | `test_draft.py::test_T6_draft_sample` |
| T7 | A6 | R10 | `draft` дважды без правки; правка `methodology.md` → `draft` | та же версия, прогонов не прибавилось; затем версия 2 и один новый прогон | локально | `test_draft.py::test_T7_same_files_same_version` |
| T8 | A7 | R10, R13 | `report.yaml` без `title` → `draft`; тот же `POST /v1/author/drafts` | код 1, ошибка с `file`, `path`, `hint`; `422 {errors}`; версий нет | локально | `test_draft.py::test_T8_schema_error` |
| T9 | A8 | R12, R17 | KPI `kpi_total` переполняет лист (`print.css`) → `draft`, `publish` | код 1; `lint` с блоком `kpi_total`, листом и правилом; `publish` — `409 draft_not_ready`; боевой версии нет | локально | `test_draft.py::test_T9_lint_error_blocks_publish` |
| T10 | A9 | R14, R15 | `report open` (адрес перехвачен через `BROWSER`) → страница в Chrome; повтор адреса; вход без кода; свежий код через `httpx` | `/author/inst/author_sales?code=…`; код убран из адреса; «Черновик», «версия 1», листы, без правки; повтор — 404; без сессии — 404; cookie `HttpOnly`, `SameSite=Strict`, ≤ 8 ч; `no-referrer`, `noindex`, `frame-ancestors 'none'`; чужой отчёт той же сессией — 404 | локально | `test_draft.py::test_T10_draft_page_by_code` |
| T11 | A10 | R14 | два черновика → стабильная ссылка, `/v/1`, `open --version 1` | стабильная — «версия 2»; `/v/1` — «версия 1»; `open --version 1` → путь `/v/1` | локально | `test_draft.py::test_T11_stable_and_versioned_links` |
| T12 | A11 | R11 | черновик → токен встраивания (все роли): документ, слоты, прогон | документ и прогон — 403/404; слоты `shared` и `personal` — 404 | локально | `test_draft.py::test_T12_draft_invisible_to_host` |
| T13 | A12 | R17, R18 | `draft` → `publish`; хост запускает отчёт токеном встраивания; `/embed/author_sales` | `<neral-report report="author_sales" mode installation>` с `tokenProvider`, iframe `/embed/author_sales`, без номера версии; `.report/embed.md`; хэш пакета в документе хоста = хэш опубликованной версии | локально | `test_publish.py::test_T13_publish_and_embed` |
| T14 | A13 | R17 | версии 1, 2; `publish` (2) → `publish --version 1` | прогоны хоста на версии 1; при `publish` новых прогонов и вызовов модели нет | локально | `test_publish.py::test_T14_rollback_without_rerun` |
| T15 | A14 | R9 | ключ `rights: [draft]` → `publish`; ключ `reports: ["a*"]` → черновик `b_sales`, затем `a_sales` | `403 forbidden`, код CLI 2; `b_sales` — 403; `a_sales` — версия 1 | локально | `test_keys.py::test_T15_rights_and_report_prefix` |
| T16 | A15 | R6, R7 | ключ с прошедшим `expires`; ключ удалён из конфига с `SIGHUP`; другой — без сигнала | истёкший — 401, CLI: «`report login`»; по `SIGHUP` — 401 за ≤ 5 с; без сигнала — 401 ≤ 60 с; процессы те же | локально | `test_keys.py::test_T16_expired_and_revoked_key` |
| T17 | A16 | R9 | ключ с `scope: t2` → `draft`; `POST /v1/author/drafts` с `scope: t1` в теле | документ на данных t2 (7000) в обоих случаях | локально | `test_draft.py::test_T17_draft_scope_from_key` |
| T18 | A17 | R19 | отчёт автора опубликован; в `packages_dir` тот же `id` и ещё `other_dir` → `sync`; черновик `sales_change` | `sync`: `report_owned_by_author` для `author_sales`, хост — на версии автора, `other_dir` запускается; черновик — `409 report_owned_by_directory`, код 2 | локально | `test_publish.py::test_T18_single_owner` |
| T19 | A18 | R16, R21 | версия 1 опубликована, версия 2 — черновик; обе состарены на 31 день (`created_at` в базе), исполнитель перезапущен | черновик → 410, его прогон удалён, `/v/2` — 404/410; версия 1 цела и запускается; аудит удаления | локально | `test_limits.py::test_T19_draft_ttl` |
| T20 | A19 | R20, R21 | версии 1, 2 ключом `owner`; `publish 1` — `owner`, `publish 2` — `second` | `versions`: 2 `published`, 1 `previous`, `key_name`, `hash`, `created_at`, `checks`; `author_event`: `owner:draft:1`, `owner:draft:2`, `owner:publish:1`, `second:publish:2` | локально | `test_publish.py::test_T20_versions_and_audit` |
| T21 | A20 | R2 | `publish` → `pull author_sales` во втором рабочем пространстве → `draft` | файлы пакета побайтно равны опубликованным; `draft` — та же версия (хэш совпал) | локально | `test_workspace.py::test_T21_pull_published_version` |
| T22 | A21 | R23 | 10 черновиков подряд (правка методики), заглушка модели | (время `draft` − `finished_at − started_at` прогона) p95 ≤ 20 с | локально, замер | `test_draft.py::test_T22_draft_overhead_p95` |
| T23 | A22 | R22 | `SKILL.md`, `AGENTS.md` после `init` | путь автора: `init`, `sources`, `tables`, `--table`, `draft`, `open`, `publish`, `.report/drafts`; нет `--source`, `report run`, DSN | локально | `test_workspace.py::test_T23_skill_author_path_without_dsn` |
| T24 | A23 | R23a, R25–R27 | `init` → комплект; порча `AGENTS.md` и справки → `init --upgrade` | справки `cli`, `data`, `semantics`, `method`, `design`, `code`, `errors`; 2–3 образца с `README.md`; `AGENTS.md` ≤ 150, `SKILL.md` ≤ 300 строк; upgrade возвращает комплект, файлы пакета не меняются | локально | `test_workspace.py::test_T24_kit_and_upgrade` |
| T25 | A23 | R25 | `report doctor` напрямую и через прокси, подменяющий версию сервиса в `/health` и `/openapi.yaml` на 99.0.0 | напрямую — код 0; через прокси — код ≠ 0, в выводе 99.0.0 | локально | `test_workspace.py::test_T25_doctor_names_version_mismatch` |
| T26 | A24 | R28 | `tools`, `presets`, `schema report|dataset|document`, `explain <код>` | стандартные тулы `compare`, `decompose`, `top_contributors`, `trend`; типы и предикаты, блоки; JSON Schema с `id`, `title`, `prepare`, `layout`; `explain` для каждого кода `errors.md` и кодов этой задачи и `lint` | локально | `test_workspace.py::test_T26_cli_self_description` |
| T27 | A25 | R29 | `profile main data.sales`, `--column segment` | число строк 7 (область t1), max 230, число различных (segment — 2); значений текстовых столбцов и чисел t2 нет | локально | `test_data.py::test_T27_profile_summaries_without_values` |
| T28 | A26 | R30 | каждый образец `examples/` (+ `data.sql` в источник) → `draft` | README образца содержателен, без частностей хоста; ошибок `validate` нет, версия создана | локально | `test_examples.py::test_T28_examples_accepted` |
| T29 | A26 | R30 | то же против настоящей модели | `report draft` каждого образца — код 0 | локально, `live` | `test_examples.py::test_T29_examples_draft_live` |
| T30 | A27 | R31 | все `report <команда> --флаг` из `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, справок | каждая команда и флаг есть в `report <команда> --help` | локально | `test_workspace.py::test_T30_kit_commands_exist_in_cli` |
| — | A27 | R31 | модульный тест согласованности; удаление флага из CLI ломает его; коды `errors.md` = коды механизма и сервиса | `make check` зелёный; мутация — красный | проверка репозитория | `make check` в `reports` (этап 4) |
| — | A28 | R32 | репетиция: агент в чистом рабочем пространстве, только комплект и ключ, методика вне образцов | `publish` ≤ 30 мин; агент не выходил за каталог; протокол — `runs/` | ручной — участвует агент и человек-наблюдатель, сквозным тестом не воспроизводится | `tasks/author-workspace/runs/` (до этапа 7) |
| T31 | A29 | R33 | без предела → `draft`; другой сервис с `snapshot_max_bytes: 64` → `draft` | без предела — `ready`, метрика размера слепка в `/metrics`; с пределом — `failed`, `snapshot_too_large` с подсказкой про витрину, код 1, слепков не прибавилось | локально | `test_limits.py::test_T31_snapshot_limit` |
| T32 | A30 | R34 | отчёт опубликован; сервис перезапущен с `storage_quota_bytes: 1` → `draft`; прогон хоста | `507 storage_quota_exceeded`, код 2; хост запускает опубликованный отчёт; метрика заполнения квоты | локально | `test_limits.py::test_T32_storage_quota` |
| T33 | A31 | R35 | источники `main`, `other`; ключ `sources: [main]` → `sources`, `tables other`, `profile other`; пакет с `source.name: other` → `draft` и `POST` | только `main`; `tables` и `profile` — код 2; `403 source_forbidden`, прогонов и версий нет | локально | `test_data.py::test_T33_sources_by_key` |
| T34 | — | R13; разд. 4 | заглушка держит прогон; CLI `draft` убит → заглушка отпущена → `report status` | прогон дошёл; `status` — `ready`, файлы итога в `.report/drafts/<n>/` | локально | `test_draft.py::test_T34_resume_after_cli_drop` |
| T35 | — | R10; разд. 4 | 4 одновременных `POST /v1/author/drafts` одних файлов | все 202, одна версия | локально | `test_draft.py::test_T35_concurrent_identical_drafts` |
| T36 | — | R17, R21; разд. 4 | версии 1 и 2; два `publish` одновременно | оба 200; одна боевая, хост на ней; два события `publish` | локально | `test_publish.py::test_T36_concurrent_publish` |
| T37 | — | R12, R17; разд. 4 | у `worker` нет браузера (`REPORTS_CHROME` — несуществующий путь) → `draft`, `publish` | `ready` без `pages`, `lint.error`, код 1; `publish` — `draft_not_ready` | локально | `test_draft.py::test_T37_no_browser_in_worker` |
| T38 | — | R6, R9; разд. 3 | ручки `/v1/author/*` токеном встраивания, ключом CI, без ключа, чужим ключом; ключ автора → `whoami`, `packages:sync` | 403 / 403 / 401 / 401; `whoami` — `installation, key_name, rights, reports, expires`; `sync` ключом автора — 403 | локально | `test_publish.py::test_T38_author_routes_reject_other_credentials` |
| T39 | — | R24 | `GET /openapi.yaml` | все ручки раздела 3 спеки; версия контракта 1.x, x ≥ 1 | локально | `test_examples.py::test_T39_openapi_author_paths` |

## Покрытие

- **A:** A1–A31 — все; A27 — сквозной (T30) + проверка репозитория; A28 — ручной.
- **R:** R1–R35 и R23a — все через A; R24 — без A в спеке, покрыт T39 (вопрос В6).
- **Сбои раздела 4:** `validate` — T8; прогон упал — T31; PNG / `lint` не построены — T37; обрыв CLI — T34; два
  `draft` — T35; два `publish` — T36; ключ истёк / отозван — T16; отчёт каталога — T18; слепок — T31; квота — T32;
  источник — T33.
- **Безопасность:** ключ не в выводе, файлах, трейсе, журналах — T3, T4; права и префиксы — T15; срок и отзыв — T16;
  область — T17; чужие учётные данные на ручках автора — T38; страница черновика — T10; черновик не виден хосту — T12;
  значения данных не уходят автору — T5, T27; DSN — T5.
- **Замер:** R23 — T22 (порог 20 с, p95 по 10).

## Допущения тестов и вопросы к ревью (этап 3)

Спека не задаёт эти детали; тесты приняли вариант ниже. Ревью Codex и владелец подтверждают или правят спеку.

| # | Вопрос | Как в тестах | Рекомендация |
| --- | --- | --- | --- |
| В1 | Откуда автору зависимости колеса (PyYAML, jsonschema → attrs, referencing, rpds-py — бинарный) без PyPI (R4, A1) | `pip --no-index`, колёса зависимостей — из `E2E_WHEELHOUSE`; без него T1 красный | сервис раздаёт и колёса зависимостей под платформу автора (`/author/wheels/`), либо R4 разрешает PyPI для двух зависимостей — решить в спеке |
| В2 | Как автор узнаёт имя колеса (версия в имени) | ссылка на колесо есть в `GET /author/` или `openapi.yaml` | `GET /author/` — страница поставки со ссылками и командой установки |
| В3 | Когда идёт уборка черновиков (R16) | после рестарта исполнителя — в пределах 90 с | при старте `worker` и раз в час |
| В4 | Как `report open` открывает браузер | стандартно (`webbrowser`, учитывает `BROWSER`); тест подставляет `BROWSER` | так и записать в R15 |
| В5 | Как данные образцов попадают в источник (R30 «на тестовых данных модуля») | `examples/<образец>/data.sql`, тест грузит его и расширяет `schemas` источника | `data.sql` в образце — записать в R30 |
| В6 | R24 без критерия | T39: все ручки раздела 3 в `openapi.yaml`, версия 1.x (x ≥ 1) | добавить A32 в спеку |
| В7 | Страница черновика ставит признак готовности | `data-report-ready` как страница документа (`reports-service` R37) | записать в R14 |
| В8 | Команда дочитывания итога (раздел 4: `draft --resume` / `status`) | `report status --json` | оставить одну — `report status` |
| В9 | Имена метрик слепка и квоты (R33, R34) | подстроки `snapshot`+`bytes` и `quota` в `/metrics` | задать имена в спеке: `reports_snapshot_bytes`, `reports_storage_quota_ratio` |
| В10 | Хранилище «уже заполнено» для R34 | квота 1 байт после публикации, сервис перезапущен | — |
| В11 | Код выхода CLI на `403` / `409` / `507` | 2 («ошибка вызова: права») | так и записать в R13 |
