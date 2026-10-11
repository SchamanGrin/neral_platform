# stand-speed — каталог приёмки

Спека 0.3. Тесты — `neral-e2e`, ветка `test/stand-speed`, `tests/platform/stand-speed/`. Проверяемая система — команда
`stand/a2/stand.sh` из рабочего дерева `E2E_REPO` (до влива — копия ветки `feature/stand-speed`) и облако A2: облако
читается через API (ключ тестового проекта, только чтение), результат — по коду команды, её выводу и итогам в
`--out`. Код стенда не импортируется; помощники — `ss_kit.py` и общие со стендом `../e2e-stand-a2/st_kit.py`.

**Где идут тесты.** На машине разработчика, как приёмка e2e-stand-a2: стенд — запускающая сторона. Маркер `cloud` —
платные ВМ A2 (`m1.medium` ≈ 10 ₽/ч), запускает агент. Тест судит только ВМ своих задач (`stand-speed-<вид>`) и в
конце сверяет, что их нет и публичных адресов не прибавилось. Ветки проектов, в которые тест добавляет коммиты, —
локальные клоны `main` во временном каталоге теста: рабочие деревья разработчика не меняются.

**Пробники** (`probes/`, имена не `test_*`): `probe_ok.py` — зелёный; `probe_minute.py` — зелёный на 1 мин;
`probe_leftover.py` / `probe_clean.py` — оставить ресурсы Docker / проверить чистку и кэш; `par/` — 4 модуля × 2
теста по 30 с; `excl/` — 2 модуля с монопольным тестом первым. Каталог пробников стенд получает с аргументом pytest
`-o python_files=probe_*.py`. Долгий пробник — `../e2e-stand-a2/probes/probe_slow.py`.

| T | A | R | Условие | Действие | Ожидаемый результат | Где | Маркеры | Тест |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| T1 | A1 | R1, R2, R8 | клон `reports`, ветка `ss-probe` | `up --repo reports=ss-probe --tests test/stand-speed` | код `0`; шаги `vm`, `ready`, `code`, `prepare`, `build`, `pull` — `end 0`; шагов `task`/`regression`/`check`/`exclusive` нет; одна ВМ `e2e-stand-speed-sess-s-…`; `status` — её строка с остатком простоя (0–60 мин) и срока (1–8 ч); каталог сессии `runs/<задача>/session/` — права 700, `known_hosts` хеширован (`\|1\|`) | облако | `cloud` | `test_session.py::test_T1_up_prepares_session` |
| T2 | A9 | R1 | сессия T1 | `up` ещё раз; `test` и `down` задачи без сессии | все три — код `2`; причины «сессия есть», «сессии нет»; новых ВМ нет | облако | `cloud` | `test_session.py::test_T2_session_conflicts_exit2` |
| T3 | A2 | R3, R4, R6 | сессия; в ветку добавлен коммит в `neral_reports_service/__init__.py` | `test` с `probe_minute.py`; затем `test` с `probe_ok.py` без коммитов | круг 1: код `0`, `bundle reports <старый>..<новый>`, `build end 0` (не `skip`), `shas` — новая голова, `codes` — только `task`, строка `session <имя ВМ> круг <n>`; круг 2: код `0`, `build skip`, бандла `reports` нет, `session <то же имя> круг <n+1>`; ВМ задачи за круги — одна | облако | `cloud` | `test_session.py::test_T3_incremental_circle` |
| T4 | A5 | R4, R6 | круг 1 T3 (правка одного файла, тесты ≈ 1 мин) | замер от запуска `test` до кода | ≤ 480 с | облако (итоги T3) | `cloud` | `test_session.py::test_T4_reports_circle_under_8_min` |
| T5 | A3 | R3 | сессия; ветка: `reset --hard HEAD~1` + новый коммит | `test` с `probe_ok.py` | код `0`; `bundle reports full <новый>`; `shas` — новая голова | облако | `cloud` | `test_session.py::test_T5_rewritten_branch_full_bundle` |
| T6 | A4 | R5 | сессия | круг `probe_leftover.py` (запоминает ресурсы Docker, оставляет контейнер, том, сеть `ss-probe-*`); круг `probe_clean.py` | оба — код `0`, то есть во втором круге до тестов: остатков нет, ресурсы базового слепка на месте, `Build Cache` не `0B`, `daemon.json` — `builder.gc` включён с пределом; `clean end 0` раньше `task start` | облако (ВМ) | `cloud` | `test_session.py::test_T6_circle_cleans_to_base` |
| T7 | A10 | R11, R14 | сессия; пробники `par/` | `test --workers 4` | код `0`; набор `task` < 120 с (последовательно — 240); `task.xml` — 8 passed; тесты модуля — на одном воркере, воркеров ≥ 2 (свойства junit); `logs/task-gw*.log` ≥ 2 с шагами пробника; в выводе — шаги с префиксом `[task/gw<n>]` и `PASSED`; `task.log` — `slowest 20 durations` | облако | `cloud` | `test_session.py::test_T7_parallel_by_module` |
| T8 | A11 | R12 | сессия; пробники `excl/` | `test --workers 4` | код `0`; `task.xml` — 5 passed (один файл на набор); монопольный тест стартовал не раньше конца последнего параллельного; шаг `exclusive end 0` | облако | `cloud` | `test_session.py::test_T8_exclusive_after_parallel` |
| T9 | A9 | R10; раздел 3 (коды `test`) | сессия; круг с `probe_slow.py` идёт (`task start`) | второй `test`; затем `SIGINT` первому | второй — код `2`, «круг идёт»; первый — код `130`, `task.log` привезён; ВМ сессии на месте | облако | `cloud` | `test_session.py::test_T9_second_test_and_interrupt` |
| T10 | A13 | R2 | итоги T1–T9 | поиск в выводе всех команд, итогах и каталоге сессии | нет значения ключа API, id проекта, адресов и id ВМ (тест узнаёт их из API во время модуля); `~/.ssh/known_hosts` разработчика не изменился | облако (итоги) | `cloud` | `test_session.py::test_T10_no_secrets_ips_ids` |
| T11 | A9 | R1 | сессия | `down` | код `0`; ВМ сессии нет; `status` её не показывает; `known_hosts` сессии удалён | облако | `cloud` | `test_session.py::test_T11_down_deletes_session` |
| T12 | A6 | R7, R8 | — | `up --idle 15m`, ни одной команды; через 20 мин от конца `up` — `reap` | к 20-й минуте ВМ выключена своим таймером (`power_state` не `on`); после `reap` ВМ нет, `status` её не показывает | облако | `cloud` | `test_lifetime.py::test_T12_idle_session_powers_off_and_reaped` |
| T13 | A7 | R9 | `probe_slow.py` | `run --idle 15m`; после `ready end 0` — `kill -9` группе процессов; `reap` через 5 и через 17 мин | через 5 мин ВМ на месте; через 17 мин удалена (срок `run` — 3 ч, удалить мог только простой) | облако | `cloud` | `test_lifetime.py::test_T13_abandoned_run_reaped_by_idle` |
| T14 | A8 | R8 | ВМ `keep-stand-speed-<время>` (через `a2.py create`) | через 11 мин — `reap` | ВМ на месте; удаляется тестом в конце | облако | `cloud` | `test_lifetime.py::test_T14_reap_keeps_foreign_vm` |
| T15 | A12 | R11, R13, R15 | `reports` `main`; ветка тестов — `E2E_FULL_TESTS` (по умолчанию текущая ветка `E2E_REPO`) | `run --task-tests tests/reports/service-contract --regression reports`: один `--workers 0`, затем три `--workers 4`; тариф — по умолчанию | у каждого из трёх: код = коду эталона; исход каждого теста `task.xml` и `regression.xml` = эталону; `vm` — `flavor=m1.medium`, `cpus=4`, `mem_peak_mb` ≤ 7168; от запуска до кода ≤ 900 с | облако | `cloud` | `test_runs.py::test_T15_full_reports_parallel` |
| T16 | A15 | R17 | клоны `reports` и `gw`, ветки `ss-code` с коммитом вне `tasks/` | `run --repo reports=ss-code --repo gw=ss-code` без `--regression`; после `vm end 0` — `SIGINT` | заголовок прогона в `stand.log`: регрессия — ровно `reports` и `gw`; ВМ удалена | облако | `cloud` | `test_runs.py::test_T16_regression_all_touched_projects` |
| T17 | A16 | R17 | клон `reports`, ветка `ss-tasks` — коммит только в `tasks/` | `run --repo reports=ss-tasks` с `probe_ok.py`, без `--regression` | `stand.log` — `regression skip reports: код = main`; `codes` без `regression`; код `0` | облако | `cloud` | `test_runs.py::test_T17_regression_skipped_without_code` |
| T18 | A14 | R16 | корневой (`ROOT_REPO`), `neral-e2e`, `neral-devops` | чтение документов | `dev-test-fix` и README стенда содержат `stand.sh up`, `test`, `down`, `run`; README — `--workers`; паспорт `servers/a2-test` — `m1.medium` и сессии | документы | — | `test_docs.py::test_T18_process_uses_session` |

**Покрытие.** A1–A16 — каждый тестом (A9 — T2, T9, T11). R1 — T1, T2, T11; R2 — T1, T10; R3 — T3, T5; R4 — T3, T4;
R5 — T6; R6 — T3, T4; R7 — T12 (простой; запрет круга за 10 мин до `ttl` — ручной, ниже); R8 — T1, T12, T14;
R9 — T13; R10 — T9; R11 — T7, T15; R12 — T8; R13, R15 — T15; R14 — T7; R16 — T18; R17 — T16, T17.

**Отказы (раздел 4 спеки):** ноутбук выключен в сессии — T12; во время `run` — T13; `test` без сессии — T2; два
`test` сразу — T9; прерывание `test` — T9; переписанная история — T5. Обрыв ssh — механизм `run` (e2e-stand-a2 T13),
для `test` отдельно не проверяется; OOM воркера и несработавшая чистка — ручные (ниже).

**Безопасность:** T10 — ключ, адреса, id в выводе, итогах и каталоге сессии; T1 — права каталога сессии и
хешированный `known_hosts`; T14 — уборщик не трогает чужие ВМ.

**Ручные проверки (этап 5):**
- R7, предел круга: `test`, когда до конца `ttl` меньше 10 мин, — код `2` без тестов (`up --ttl 20m`, круг через
  ≈ 12 мин); сквозным не проверяется — время подготовки ВМ плавает и тест был бы нестабилен.
- Раздел 4, OOM воркера: таймаут сессии pytest и код набора `2` — по разбору итогов первого прогона, где он случится.
- Раздел 4, чистка не удалила ресурс: код `2` до тестов — просмотр кода на ревью.

**Уточнения контракта, на которые опираются тесты** (спека 0.3 их не фиксирует; на ревью Codex и утверждение
владельцем — внести в спеку 0.4):
1. `up` и `test` принимают `--out <каталог>`, как `run`; без него — `runs/<задача>/<время>/`.
2. Доставка ветки в `stand.log`: `bundle <репо> <старый SHA>..<новый SHA>` или `bundle <репо> full <SHA>`, полные
   SHA; ветка не изменилась — строки с бандлом нет.
3. `status`: строка сессии содержит имя ВМ, `простой <n> мин` и `срок <n> мин` (остатки).
4. Отказы сессии называют причину: «сессия есть», «сессии нет», «круг идёт».
5. Состав регрессии — в заголовке прогона (`… регрессия <проекты>, …`, как сейчас) — по именам проектов (`gw`, хотя
   каталог тестов шлюза — `tests/gateway`: R17 пишет `tests/<проект>` — сопоставление проекта и каталога —
   реализации).
6. **Противоречие в A10.** Спека: «2 модуля × 4 теста по 30 с … < 2 мин» при `loadscope` (R11) невыполнимо — модуль
   идёт на одном воркере, 4 × 30 с = 2 мин. Тест T7 — **4 модуля × 2 теста** (8 тестов, последовательно 4 мин,
   параллельно ≈ 1 мин). Вопрос владельцу — принять в спеку 0.4.

**Допущения.** Модуль `test_session.py` — один `up` (≈ 10 мин) и девять кругов на одной ВМ, тесты опираются на
порядок и итоги предыдущих (как T2–T4 стенда). T15 — четыре полных прогона, ≈ 1,5 ч. Стоимость всего набора — около
4 ч работы ВМ `m1.medium`, ≈ 40 ₽. Красный прогон против `main` стенда: тесты команд `up`/`test`/`down` и
`--workers`/`--idle` падают сразу кодом `2` без ВМ; ВМ создают T14 (≈ 12 мин), T16 (≈ 5 мин), T17 (полный прогон).
