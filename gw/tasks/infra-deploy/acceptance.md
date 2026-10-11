# infra-deploy — каталог приёмки

Этап 2 (2026-10-07), правки ревью Codex it1–it2. Критерии — спека 0.12, раздел 5; контракт проверки — раздел 3. Сквозные тесты — репозиторий
`neral-e2e`, ветка `test/infra-deploy`, каталог `tests/gateway/infra-deploy/`. Окружение прогона: `GATEWAY_REPO` — рабочее
дерево шлюза; для боевых — `GATEWAY_URL=https://gw.neral.ru`.

Где: **стенд** — локальный стенд `make up` под своим именем проекта; **тест. сервер** — контейнер `neral-e2e` с Docker и
SSH, на него `make deploy`; **бой** — `gw.neral.ru`, только чтение; **репо** — проверка в репозитории шлюза
(`make check`, этап 4).

| T | A | R | Условие | Действие | Ожидаемый результат | Где | Маркеры | Тест |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| T1 | A1 | R4, R7, R10 | чистый стенд | `make up` | все сервисы `healthy` (у `migrate` — завершён с 0); `GET /health` по HTTPS с доверием к CA стенда — 200, `version` непустая | стенд | local | `test_local_stand.py::test_t1_up_all_healthy` |
| T2 | A2 | R7 | стенд поднят | `GET /v1/models` без ключа / с неверным / с верным | 401 `unauthorized` / 401 / 200 `{"object":"list","data":[]}` | стенд | local | `test_local_stand.py::test_t2_models_key_check` |
| T3 | A3 | R5 | стенд поднят | опубликованные порты контейнеров проекта | порты на хосте только у `caddy` (HTTP и HTTPS); у Postgres, Prometheus, Alertmanager, шлюза — нет | стенд | local | `test_local_stand.py::test_t3_only_caddy_published` |
| T4 | A4 | R8 | стенд с `GATEWAY_UPSTREAM` = заглушка SSE (90 с, событие в секунду) | `POST` поток через Caddy | первое событие < 3 с; все 90 событий и `[DONE]`; соединение не оборвано на 60 с | стенд | local | `test_sse.py::test_t4_sse_90s_through_caddy` |
| T5 | A5 | R7 | стенд поднят | `docker compose stop gateway` | контейнер завершился с кодом 0 быстрее `stop_grace_period` | стенд | local, destructive | `test_local_stand.py::test_t5_graceful_stop` |
| T6 | A6 | R16 | стенд поднят | повторный `make up` | id всех контейнеров прежние | стенд | local | `test_local_stand.py::test_t6_up_idempotent` |
| T7 | A7 | R3 | в базе своя таблица и строка | `make down` → `make up` | строка на месте | стенд | local, destructive | `test_local_stand.py::test_t7_data_survives_down_up` |
| T8 | — | R6 | образ собран | осмотр образа шлюза | нет shell, пользователь не root, тег = `GATEWAY_TAG` | стенд | local | `test_local_stand.py::test_t8_image_distroless_nonroot` |
| T9 | — | R9 | стенд поднят | запрос к Postgres | версия 18.x, `default_toast_compression = lz4` | стенд | local | `test_local_stand.py::test_t9_postgres_18_lz4` |
| T10 | A10a | R5 | — | `docker compose -f compose.yaml -f compose.prod.yaml config` | `ports` только у `caddy` | репо через Docker | local | `test_repo_contract.py::test_t10_prod_ports_only_caddy` |
| T11 | A10b | R20, R21 | чистый стенд | `make up` | `migrate` завершился 0 раньше старта `gateway`; число строк `schema_migrations` = числу миграций | стенд | local | `test_migrations.py::test_t11_migrate_before_gateway` |
| T12 | A10b | R20 | стенд поднят, вариант образа с новой миграцией | два `make migrate` одновременно | оба завершились; новая миграция в `schema_migrations` ровно один раз | стенд | local | `test_migrations.py::test_t12_parallel_migrate_once` |
| T13 | A10c | R20, R17 | стенд с рабочей версией, вариант с ошибочной миграцией | `make migrate` варианта | код ≠ 0; `gateway` прежнего тега работает, `/health` 200; миграции нет в `schema_migrations`, изменений схемы нет | стенд | local, destructive | `test_migrations.py::test_t13_failed_migration_keeps_old` |
| T14 | A10d | R22 | в базе применена миграция из варианта | `make up` с прежним тегом | `gateway` стартует, `/health` 200 | стенд | local, destructive | `test_migrations.py::test_t14_old_image_on_newer_schema` |
| T15 | A10d | R22 | вариант с неприменённой миграцией | старт только `gateway` варианта без `migrate` | контейнер завершается ≠ 0, в логе — про неприменённые миграции | стенд | local, destructive | `test_migrations.py::test_t15_refuse_start_unapplied` |
| T16 | A10e | R23 | своя таблица; другой сеанс держит на ней долгую транзакцию | `make migrate` варианта с `ALTER TABLE`; параллельно `SELECT` третьим сеансом | `SELECT` выполнен за ≤ `lock_timeout` + 2 с; миграция после повторов завершилась ≠ 0 за ≤ 60 с | стенд | local, destructive | `test_migrations.py::test_t16_lock_timeout_no_queue` |
| T17 | A10f | R24 | вариант с новой миграцией, S3 — `versity` стенда | `make migrate` | в `snapshots/` новый объект; sha256 скачанного = метаданным `sha256`; создан до записи миграции | стенд | local | `test_migrations.py::test_t17_snapshot_before_migrate` |
| T18 | A10f | R24 | `SNAPSHOT_RETAIN=2`, три варианта с новыми миграциями подряд | три `make migrate` | в `snapshots/` ровно 2 объекта — последние | стенд | local | `test_migrations.py::test_t18_snapshot_retention` |
| T19 | A10f | R24 | снимок есть; новая база стенда | `make restore SNAPSHOT=<ключ>` | своя таблица и строка на месте | стенд | local, destructive | `test_migrations.py::test_t19_restore_from_s3` |
| T20 | A10f | R24 | `versity` остановлен, вариант с новой миграцией | `make migrate` | код ≠ 0; миграция не применена | стенд | local, destructive | `test_migrations.py::test_t20_s3_down_stops_before_migrate` |
| T21 | A10i | R24 | новых миграций нет | `make migrate` | число объектов в `snapshots/` не изменилось | стенд | local | `test_migrations.py::test_t21_no_snapshot_without_migrations` |
| T22 | A10g | R25 | копия репозитория с изменённой `0001`-миграцией / с изменённым `schema.sql` | `make check` | на нетронутой копии — 0; на испорченных — оба раза ≠ 0 | репо через make | local | `test_repo_contract.py::test_t22_check_catches_migration_drift` |
| T23 | A10h | R27 | — | `make help`; осмотр `run:` в `.github/workflows/*.yml` | цели `help up down logs test check migrate build deploy` перечислены; каждый `run:` — вызов `make` | репо | local | `test_repo_contract.py::test_t23_make_entrypoint` |
| T24 | A8 | R2 | тест. сервер без `/srv/gateway` / с `/srv/gateway` 10 МБ / исправный | `make deploy` | отказ с перечнем расхождений, на сервере нет образа шлюза / то же / успех | тест. сервер | local, destructive | `test_deploy.py::test_t24_check_host` |
| T25 | A12a | R1, R15 | исправный тест. сервер | `make deploy` | код 0; `/health` по его HTTPS — 200, `version` = `GATEWAY_TAG`; все контейнеры — проект `neral-gw`; `confirmed` = тег | тест. сервер | local, destructive | `test_deploy.py::test_t25_deploy_ok` |
| T26 | A13 | R16 | выкатка T25 выполнена | `make deploy` того же тега | id контейнеров на сервере прежние | тест. сервер | local, destructive | `test_deploy.py::test_t26_redeploy_same_tag_noop` |
| T27 | A14 | R17 | рабочая версия на тест. сервере | `make deploy` нового тега с неверным `PGPASSWORD` | код ≠ 0; `/health` — прежняя версия, 200; `/v1/models` с ключом — 200 | тест. сервер | local, destructive | `test_deploy.py::test_t27_rollback_on_failed_smoke` |
| T28 | A15 | R19 | тест. сервер | `make deploy` с чужим `known_hosts` | код ≠ 0; на сервере набор образов и контейнеров не изменился | тест. сервер | local, destructive | `test_deploy.py::test_t28_wrong_host_key_stops` |
| T29 | A17a | R19 | выкатка T25 | вывод `make deploy`; `stat .env` на сервере | ни ключа, ни пароля в выводе; права `current/.env` — 600 | тест. сервер | local, destructive | `test_deploy.py::test_t29_no_secrets_env_0600` |
| T30 | A16 | R12, R13 | стенд поднят | остановить `gateway`, затем `postgres` | каждое ≤ 3 мин: в API Alertmanager активны `GatewayDown`, затем `PostgresDown`, с `severity` | стенд | local, destructive | `test_alerts.py::test_t30_gateway_down_alert` |
| T31 | A11 | R14 | влитый PR, давший голову `stage` | его проверки | все зелёные | бой | server | `test_server.py::test_t31_last_stage_pr_green` |
| T32 | A12 | R1, R15 | выкатка `stage` завершена | `GET https://gw.neral.ru/health` с системным доверием | 200, `version` = SHA головы `stage` | бой | server | `test_server.py::test_t32_prod_health_version` |
| T33 | A17 | R19 | прогон `stage-deploy` для головы `stage`, успешный | `gh run view --log` | значения секретов из `E2E_SECRET_VALUES` не встречаются | бой | server | `test_server.py::test_t33_ci_logs_no_secrets` |
| T34 | A10j | R5 | стенд поднят | `GET /metrics` и неизвестный путь по HTTPS; цели Prometheus | 404 / 404; цель шлюза у Prometheus — `/metrics`, `up`; есть ряд `gateway_build_info` | стенд | local | `test_local_stand.py::test_t34_metrics_not_public` |
| T35 | A10k | R20 | вариант с `CREATE INDEX CONCURRENTLY` | `make migrate` | ≠ 0 до применения, сообщение мигратора «нетранзакционная миграция»; индекса нет | стенд | local, destructive | `test_migrations.py::test_t35_non_transactional_rejected` |
| T36 | A14a | R17 | рабочая версия на тест. сервере | `make deploy` нового тега прерван SIGTERM на метке `transfer`; затем на метке `switch`; затем `make deploy` | после `transfer` — прежняя версия, 200; после `switch` следующая выкатка начинает с `recover`, код 0, новая версия, проект `neral-gw` | тест. сервер | local, destructive | `test_deploy.py::test_t36_interrupted_deploy` |
| — | A9 | R11, R12 | — | `promtool test rules` | каждое правило срабатывает на своём ряду и молчит ниже порога | репо | — | `make check` (этап 4) |
| — | A10 | R14, R18 | — | проверки PR | actions по SHA, нет `pull_request_target` и `${{ secrets.* }}` в `run`, пути существуют | репо | — | `make check` (этап 4) |

## Покрытие

- Критерии: A1–A8, A10a–A10k, A14a, A11–A17, A12a, A13–A15, A17a — сквозные; A9, A10 — проверки репозитория.
- Требования: R1–R17, R19–R25, R27 — через критерии выше; R18 — A10 (репо); R26 (разделы по дням) — вне задачи, шаг 2.
- Сбои раздела 4 спеки: SSH и ключ хоста — T28; машина не по описанию — T24; дымовая проверка — T27; миграция —
  T13; блокировка — T16; S3 недоступен — T20.
- Безопасность: неверный ключ — T2; утечка секретов — T29, T33; порты — T3, T10; ключ хоста — T28.

## Ручное и допущения

- Боевые T31–T33 нужны `gh` с доступом к `SchamanGrin/neral-reports-llm`; T33 — значения секретов в окружении
  `E2E_SECRET_VALUES` (через `:`), задаёт владелец при прогоне.
- Время от влива до зелёной выкатки (A12) — замер, не тест: берётся из прогона `stage-deploy`.
- Тестовый сервер — привилегированный контейнер Docker-in-Docker; сторонние образы в него подгружаются с хоста,
  чтобы не зависеть от сети.
