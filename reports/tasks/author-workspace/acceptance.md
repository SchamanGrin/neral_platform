# author-workspace — приёмка

Каталог критериев спеки 0.8 (раздел 5, A1–A42; раздел 4 — сбои) → сквозные тесты `neral-e2e`, ветка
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
E2E_WHEELHOUSE=<каталог колёс PyYAML, jsonschema и их зависимостей> …   # T1 без сети к PyPI; по умолчанию — PyPI (В1)
E2E_LIVE=1 LLM_API_KEY=… .venv/bin/pytest tests/reports/author-workspace -m live    # T29, платный
```

Без сборки образов и скачивания: `postgres:16` уже на A2, сервис и CLI — `make venv` в `reports`. Страница черновика
(T10, T11) требует `chrome-headless-shell` (`lib/chrome.py`; на A2 его нет — поставить по команде владельца перед
этапом 5).

## Каталог

| T | A | R | Условие → действие | Ожидаемо | Где | Тест |
| --- | --- | --- | --- | --- | --- | --- |
| T1 | A1 | R4 | сервис поднят → страница `/author/`; скачать `skill.tar.gz` и колесо по ссылке страницы; чистый venv, `pip install <колесо>` (зависимости — PyPI; недоступен — ошибка окружения с подсказкой `E2E_WHEELHOUSE`) | на `/author/` — колесо, его SHA-256 и команда установки; в колесе нет `neral_reports_service`, миграций, `openapi.yaml`; скилл — gzip; колесо ≤ 2 МБ, `Requires-Dist` ⊆ {PyYAML, jsonschema}; установка проходит; `report --help` с `draft`, `publish`; нет `psycopg`, `starlette`, `cryptography` | локально | `test_workspace.py::test_T1_wheel_and_skill_from_service` |
| T2 | A2 | R1, R2 | `report init <каталог> --api --installation`; `report new` | `AGENTS.md`, `CLAUDE.md` → `AGENTS.md`, `SKILL.md` в `.claude/skills/` и `.agents/skills/`, `.report` в `.gitignore`; заготовка пакета; ключа в каталоге нет | локально | `test_workspace.py::test_T2_init_creates_workspace_without_key` |
| T3 | A3 | R8 | `report login` с неверным, затем верным ключом из stdin; `REPORT_TOKEN` с неверным ключом; `logout` | неверный — код 2, файла нет; верный — `~/.config/neral-reports/credentials.json` `0600` вне каталога; `REPORT_TOKEN` сильнее файла; `logout` удаляет | локально | `test_workspace.py::test_T3_login_stores_key_outside_workspace` |
| T4 | A3 | R8 | `login` → `draft` → `versions`, `sources` | ключа нет в выводе CLI, `.report/`, трейсе черновика, журналах `api` и `worker` | локально | `test_workspace.py::test_T4_key_never_leaks` |
| T5 | A4 | R3 | `sources`, `tables main`, `new x_sales --table data.sales`, `draft`; ручка описания таблицы | таблицы схемы `data`; столбцы и типы в `dataset.yaml`; ни DSN, ни значений текстовых столбцов в ответах; заготовка проходит `validate` сервиса (версия есть) | локально | `test_data.py::test_T5_tables_and_new_from_table` |
| T6 | A5 | R5, R10–R13 | `report draft` пакета-образца | `ready`, версия 1, `run_id`; `lint` чист; `.report/drafts/1/`: `result`, `document`, `facts`, `trace`, `pages/page-*.png`; PNG и через `…/pages/1.png`; артефакты — `…/artifacts/{document,facts,trace}`; SSE `…/events` доходит до `done`, возобновление по `Last-Event-ID` не повторяет прочитанное; код 0 | локально | `test_draft.py::test_T6_draft_sample` |
| T7 | A6 | R10 | `draft` дважды без правки; правка `methodology.md` → `draft` | та же версия, прогонов не прибавилось; затем версия 2 и один новый прогон | локально | `test_draft.py::test_T7_same_files_same_version` |
| T8 | A7 | R10, R13 | `report.yaml` без `title` → `draft`; тот же `POST /v1/author/drafts` | код 1, ошибка с `file`, `path`, `hint`; `422 {errors}`; версий нет | локально | `test_draft.py::test_T8_schema_error` |
| T9 | A8 | R12, R17 | KPI `kpi_total` переполняет лист (`print.css`) → `draft`, `publish` | код 1; `lint` с блоком `kpi_total`, листом и правилом; `publish` — `409 draft_not_ready`; боевой версии нет | локально | `test_draft.py::test_T9_lint_error_blocks_publish` |
| T10 | A9 | R14, R15 | `report open` (адрес перехвачен через `BROWSER`) → страница в Chrome; повтор адреса; вход без кода; свежий код через `httpx` | `/author/inst/author_sales?code=…`; код убран из адреса; «Черновик», «версия 1», признак `data-report-ready`, без правки; повтор — 404; без сессии — 404; cookie `HttpOnly`, `SameSite=Strict`, ≤ 8 ч; `no-referrer`, `noindex`, `frame-ancestors 'none'`; чужой отчёт той же сессией — 404 | локально | `test_draft.py::test_T10_draft_page_by_code` |
| T11 | A10 | R14 | два черновика → стабильная ссылка, `/v/1`, `open --version 1` | стабильная — «версия 2»; `/v/1` — «версия 1»; `open --version 1` → путь `/v/1` | локально | `test_draft.py::test_T11_stable_and_versioned_links` |
| T12 | A11 | R11 | черновик → токен встраивания (все роли): документ, слоты, прогон | документ и прогон — 403/404; слоты `shared` и `personal` — 404 | локально | `test_draft.py::test_T12_draft_invisible_to_host` |
| T13 | A12 | R17, R18 | `draft` → `publish`; хост запускает отчёт токеном встраивания; `/embed/author_sales` | `<neral-report report="author_sales" mode installation>` с `tokenProvider`, iframe `/embed/author_sales`, без номера версии; `.report/embed.md`; хэш пакета в документе хоста = хэш опубликованной версии | локально | `test_publish.py::test_T13_publish_and_embed` |
| T14 | A13 | R17 | версии 1, 2; `publish` (2) → `publish --version 1` | прогоны хоста на версии 1; при `publish` новых прогонов и вызовов модели нет | локально | `test_publish.py::test_T14_rollback_without_rerun` |
| T15 | A14 | R9 | ключ `rights: [draft]` → `publish`; ключ `reports: ["a*"]` → черновик `b_sales`, затем `a_sales` | `403 forbidden`, код CLI 2; `b_sales` — 403; `a_sales` — версия 1 | локально | `test_keys.py::test_T15_rights_and_report_prefix` |
| T16 | A15, A36 | R6, R7 | ключ с прошедшим `expires`; ключ удалён из конфига с `SIGHUP`; другой — без сигнала; у автора `rot` ключи `k1`, `k2` — отзыв `k1` | истёкший — 401, CLI: «`report login`»; по `SIGHUP` — 401 за ≤ 5 с; без сигнала — 401 ≤ 60 с; `k1` — 401, `k2` работает, `whoami.key_id = k2`; процессы те же | локально | `test_keys.py::test_T16_expired_and_revoked_key` |
| T17 | A16 | R9 | ключ с `scope: t2` → `draft`; `POST /v1/author/drafts` с `scope: t1` в теле | документ на данных t2 (7000) в обоих случаях | локально | `test_draft.py::test_T17_draft_scope_from_key` |
| T18 | A17 | R19 | отчёт автора опубликован; в `packages_dir` тот же `id` и ещё `other_dir` → `sync`; черновик `sales_change` | `sync`: `report_owned_by_author` для `author_sales`, хост — на версии автора, `other_dir` запускается; черновик — `409 report_owned_by_directory`, код 2 | локально | `test_publish.py::test_T18_single_owner` |
| T19 | A18 | R16, R21 | версия 1 опубликована, версия 2 — черновик; оба черновика состарены на 31 день (`author_draft.created_at` в базе), исполнитель перезапущен | черновик → 410, его прогон удалён, `/v/2` — 404/410; версия 1 цела и запускается; аудит удаления | локально | `test_limits.py::test_T19_draft_ttl` |
| T20 | A19 | R20, R21 | версии 1, 2 ключом `owner`; `publish 1` — `owner`, `publish 2` — `second` | `versions`: 2 `published`, 1 `previous`, `author`, `key_id`, `source`, `hash`, `created_at`, `checks`; `author_event`: `owner:draft:1`, `owner:draft:2`, `owner:publish:1`, `second:publish:2` | локально | `test_publish.py::test_T20_versions_and_audit` |
| T21 | A20 | R2 | `publish` → `pull author_sales` во втором рабочем пространстве → `draft` | файлы пакета побайтно равны опубликованным; `draft` — та же версия (хэш совпал) | локально | `test_workspace.py::test_T21_pull_published_version` |
| T22 | A21 | R23 | 10 черновиков подряд (правка методики), заглушка модели | (время `draft` − `finished_at − started_at` прогона) p95 ≤ 20 с | локально, замер | `test_draft.py::test_T22_draft_overhead_p95` |
| T23 | A22 | R22 | `SKILL.md`, `AGENTS.md` после `init` | путь автора: `init`, `sources`, `tables`, `--table`, `draft`, `open`, `publish`, `.report/drafts`; нет `--source`, `report run`, DSN | локально | `test_workspace.py::test_T23_skill_author_path_without_dsn` |
| T24 | A23 | R23a, R25–R27 | `init` → комплект; порча `AGENTS.md` и справки → `init --upgrade` | справки `cli`, `data`, `semantics`, `method`, `design`, `code`, `errors`; 2–3 образца с `README.md`; `AGENTS.md` ≤ 150, `SKILL.md` ≤ 300 строк; upgrade возвращает комплект, файлы пакета не меняются | локально | `test_workspace.py::test_T24_kit_and_upgrade` |
| T25 | A23 | R25 | `report doctor` напрямую и через прокси, подменяющий версию сервиса в `/health` и `/openapi.yaml` на 99.0.0 | напрямую — код 0; через прокси — код ≠ 0, в выводе 99.0.0 | локально | `test_workspace.py::test_T25_doctor_names_version_mismatch` |
| T26 | A24 | R28 | `tools`, `presets`, `schema report|dataset|document`, `explain <код>` | стандартные тулы `compare`, `decompose`, `top_contributors`, `trend`; типы и предикаты, блоки; JSON Schema с `id`, `title`, `prepare`, `layout`; `explain` для каждого кода `errors.md` и кодов этой задачи и `lint` | локально | `test_workspace.py::test_T26_cli_self_description` |
| T27 | A25 | R29 | `profile main data.sales`, `--column segment` | число строк 7 (область t1), max 230, число различных (segment — 2); значений текстовых столбцов и чисел t2 нет | локально | `test_data.py::test_T27_profile_summaries_without_values` |
| T28 | A26 (обязательная часть) | R30 | каждый образец `examples/` (+ `data.sql` в источник) → `draft` | README образца содержателен, без частностей хоста; ошибок `validate` нет, версия создана | локально | `test_examples.py::test_T28_examples_accepted` |
| T29 | A26 (закрывает) | R30 | то же против настоящей модели | `report draft` каждого образца — код 0; без этого прогона до этапа 7 A26 не закрыт | локально, `live` | `test_examples.py::test_T29_examples_draft_live` |
| T30 | A27 | R31 | все `report <команда> --флаг` из `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, справок | каждая команда и флаг есть в `report <команда> --help` | локально | `test_workspace.py::test_T30_kit_commands_exist_in_cli` |
| — | A27 | R31 | модульный тест согласованности; удаление флага из CLI ломает его; коды `errors.md` = коды механизма и сервиса | `make check` зелёный; мутация — красный | проверка репозитория | `make check` в `reports` (этап 4) |
| — | A28 | R32 | репетиция: агент в чистом рабочем пространстве, только комплект и ключ, методика вне образцов | `publish` ≤ 30 мин; агент не выходил за каталог; протокол — `runs/` | ручной — участвует агент и человек-наблюдатель, сквозным тестом не воспроизводится | `tasks/author-workspace/runs/` (до этапа 7) |
| T31 | A29 | R33 | без предела → `draft`; другой сервис с `snapshot_max_bytes: 64` → `draft` | без предела — `ready`, метрика размера слепка в `/metrics`; метрика `reports_snapshot_bytes`; с пределом — `failed`, `snapshot_too_large` с подсказкой про витрину, код 1, слепков не прибавилось | локально | `test_limits.py::test_T31_snapshot_limit` |
| T32 | A30 | R34 | отчёт опубликован; сервис перезапущен с `storage_quota_bytes: 1` → `draft`; прогон хоста | `507 storage_quota_exceeded`, код 2; хост запускает опубликованный отчёт; метрика `reports_storage_quota_ratio` | локально | `test_limits.py::test_T32_storage_quota` |
| T33 | A31 | R35 | источники `main`, `other`; ключ `sources: [main]` → `sources`, `tables other`, `profile other`; пакет с `source.name: other` → `draft` и `POST` | только `main`; `tables` и `profile` — код 2; `403 source_forbidden`, прогонов и версий нет | локально | `test_data.py::test_T33_sources_by_key` |
| T34 | — | R13; разд. 4 | заглушка держит прогон; CLI `draft` убит → заглушка отпущена → `report status` | прогон дошёл; `status` — `ready`, файлы итога в `.report/drafts/<n>/` | локально | `test_draft.py::test_T34_resume_after_cli_drop` |
| T35 | — | R10; разд. 4 | 4 одновременных `POST /v1/author/drafts` одних файлов | все 202, одна версия | локально | `test_draft.py::test_T35_concurrent_identical_drafts` |
| T36 | A35 | R17, R19a, R21; разд. 4 | версии 1 и 2; два `publish` одновременно | оба 200, ответы — версии 1 и 2; одна боевая = версия события `publish` с наибольшим `id`, хост на ней; два события | локально | `test_publish.py::test_T36_concurrent_publish` |
| T37 | — | R12, R17; разд. 4 | у `worker` нет браузера (`REPORTS_CHROME` — несуществующий путь) → `draft`, `publish` | `ready` без `pages`, `lint.error`, код 1; `publish` — `draft_not_ready` | локально | `test_draft.py::test_T37_no_browser_in_worker` |
| T38 | — | R6, R9; разд. 3 | ручки `/v1/author/*` токеном встраивания, ключом CI, без ключа, чужим ключом; ключ автора → `whoami`, `packages:sync` | 403 / 403 / 401 / 401; `whoami` — `installation, author, key_id, rights, reports, sources, expires`; `sync` ключом автора — 403 | локально | `test_publish.py::test_T38_author_routes_reject_other_credentials` |
| T39 | A32 | R24 | `GET /openapi.yaml` | все ручки раздела 3 спеки (с `events`, `artifacts`); версия контракта 1.x, x ≥ 1 | локально | `test_examples.py::test_T39_openapi_author_paths` |
| T40 | A33 | R9a | черновик `owner`; автор `peer` (тот же источник) — итог, PNG, артефакты, события, страница `/v/1`; автор `elsewhere` (`sources: [other]`) — версии, файлы версии, `publish` | `peer`: 404 на всё по черновику, `versions` — 200; `elsewhere`: версии нет в списке, файлы и `publish` — 403; автор `shrink` после сужения `sources` + `SIGHUP` — 404 на свой черновик | локально | `test_keys.py::test_T40_foreign_drafts_and_versions` |
| T41 | A34 | R15 | автор `temp`: черновик → `open` → сессия в `httpx`; отзыв ключа + `SIGHUP` | до отзыва — 200 без кода; после — 404 за ≤ 5 с; `Secure` на `https` — модульный тест (стенд — `http` на loopback) | локально | `test_draft.py::test_T41_page_session_dies_with_key` |
| T42 | A35 | R19a | 5 раундов: в `packages_dir` — `race_sales_<i>`; `sync` (200 или 202 с опросом) и первый `POST /v1/author/drafts` того же `id` стартуют с барьера; каталог — только пакет раунда | ровно один владелец: черновик 202 и `sync` — `report_owned_by_author`, либо черновик `409 report_owned_by_directory`; `package.owner` в базе совпадает; пересечение не гарантировано — блокировку проверяет модульный тест | локально | `test_publish.py::test_T42_first_draft_vs_sync_single_owner` |
| T43 | A38, A42 | R16 | `drafts_cleanup_interval_s: 2`; черновик (`author_draft`) состарен в базе, исполнитель не перезапускается | 410 ≤ 30 с; pid исполнителей те же; A42 — строки `package` отчёта нет (не публиковался) | локально | `test_limits.py::test_T43_cleanup_on_schedule` |
| T44 | A37 | R29 | порог по умолчанию 5; области `t9` (1 строка), `t4` (4), `t5` (5) → `profile` | 1 и 4: `too_few_rows`, нет значений `777…`, дат `2031-…` и числа различных; 5: сводки отданы | локально | `test_data.py::test_T44_profile_small_area_suppressed` |
| T45 | A39 | R10 | `owner` и `peer` отправляют одни файлы | та же версия; разные `draft_id` и `run_id`; итог `peer` — `ready` | локально | `test_keys.py::test_T45_same_files_other_author` |
| T46 | A40 | R13, R14 | два `draft` одной версии с разными `--params`; `open --draft <первый>` | разные `draft_id`; `.report/drafts/<n>/result.json` — второй; первый — 200 по `draft_id`; путь `/d/{draft_id}` | локально | `test_draft.py::test_T46_two_drafts_same_version` |
| T47 | A41 | R17 | версии 1, 2 опубликованы по очереди; черновики состарены, исполнитель перезапущен (уборка) → `publish --version 1` | код 0, версия 1 боевая; `versions` — `checks` у обеих (допуск версии) | локально | `test_limits.py::test_T47_rollback_after_cleanup` |

## Покрытие

- **A:** A1–A42 — все; A26 — обязательно T28 (пакет принят), закрывается T29 (`live`) до этапа 7; A27 — сквозной (T30) + проверка репозитория; A28 — ручной.
- **R:** R1–R35 и R23a — все через A; R24 — A32, T39.
- **Сбои раздела 4:** `validate` — T8; прогон упал — T31; PNG / `lint` не построены — T37; обрыв CLI — T34; два
  `draft` — T35; два `publish` — T36; первый `draft` и `sync` — T42; уборка по расписанию — T43; ключ истёк / отозван — T16; отчёт каталога — T18; слепок — T31; квота — T32;
  источник — T33.
- **Безопасность:** ключ не в выводе, файлах, трейсе, журналах — T3, T4; права и префиксы — T15; срок и отзыв — T16;
  область — T17; чужие учётные данные на ручках автора — T38; чужие черновики и версии — T40; сессия после отзыва — T41; ротация — T16; страница черновика — T10; черновик не виден хосту — T12;
  значения данных не уходят автору — T5, T27, T44; DSN — T5.
- **Замер:** R23 — T22 (порог 20 с, p95 по 10).

## Вопросы приёмки — решены (2026-10-10)

Спека 0.4 не задавала ряд деталей; владелец решил В1–В11, решения внесены в спеку 0.5 и тесты.

| # | Вопрос | Решение | Где |
| --- | --- | --- | --- |
| В1 | Откуда автору зависимости колеса | обычное скачивание из интернета: колесо — с сервиса, зависимости — PyPI; раскладка под Ubuntu, macOS, Windows, на MVP реализуется и проверяется Linux | R4, R4a; T1 (`E2E_WHEELHOUSE` — только без сети) |
| В2 | Как автор узнаёт имя колеса | страница поставки `GET /author/` со ссылками и командой установки | R4, раздел 3; T1 |
| В3 | Когда уборка черновиков | `worker` — при запуске и раз в час | R16; T19 (перезапуск исполнителя) |
| В4 | Как `report open` открывает браузер | `webbrowser`, учитывает `BROWSER` | R15; T10 |
| В5 | Данные образцов | `examples/<образец>/data.sql` | R30; T28 |
| В6 | R24 без критерия | A32 | T39 |
| В7 | Признак готовности страницы черновика | `data-report-ready` | R14; T10 |
| В8 | Команда дочитывания итога | одна — `report status` | R13, раздел 4; T34 |
| В9 | Имена метрик | `reports_snapshot_bytes`, `reports_storage_quota_ratio` | R33, R34; T31, T32 |
| В10 | Хранилище «уже заполнено» | квота 1 байт после публикации, сервис перезапущен | T32 |
| В11 | Код выхода CLI на `403` / `409` / `507` | 2 | R13; T15, T18, T32 |
