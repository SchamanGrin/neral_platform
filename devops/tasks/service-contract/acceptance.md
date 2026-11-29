# service-contract — каталог приёмки

Спека 0.5 (`spec.md`). Сквозные тесты — `neral-e2e`, ветка `test/service-contract`, каталог
`tests/reports/service-contract/`. Окружение прогона: `REPORTS_REPO` (рабочее дерево `neral-reports`), `REPORTS_TAG`
(собранный образ `neral-reports/service`), `DEVOPS_REPO` (рабочее дерево `neral-devops`).

**Площадка в тестах.** Тестовый сервер `lib/fakehost` (Docker-in-Docker, sshd, пользователь `deploy`) дополнен по
спеке, раздел 5: `DATA_DIR` — обычный каталог (не точка монтирования); общий вход — Caddy с внутренним CA на 443 перед
`127.0.0.1:${SERVICE_PORT}`, только публичные пути reports, прочее — `404`, `X-Forwarded-For` заменяется адресом
клиента — поведение Caddy по умолчанию без `trusted_proxies`, как у настоящего входа (проверено 2026-10-09: присланный
`203.0.113.5` заменён адресом источника), `flush_interval -1` (гарантии 3.2). Значения полей намеренно не совпадают с A2: `DATA_DIR=/srv/e2e-data-<id>`,
`COMPOSE_PROJECT=e2e-reports-<id>`, порт 18000–18999 — зашитое значение площадки в сервисе тест ловит.

## Таблица

| T | A | R | Условие | Действие | Ожидаемый результат | Где | Маркеры | Тест |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| T1 | A1 | R6, R8, 3.3 | площадка с входом, поля 3.1 (отображение 3.4), без `TLS_MODE`/`ACME_EMAIL` | `make deploy` базового тега | успех; у всех контейнеров compose на сервере опубликован ровно `127.0.0.1:${SERVICE_PORT}`; нет `caddy`, `node-exporter`, `blackbox-exporter` и образа Caddy в проекте; проект — `COMPOSE_PROJECT`; монтирования хоста только из `DATA_DIR` и каталога релиза; сети — только своего проекта; в выводе выкатки нет значений секретов | тестовый сервер (DinD) | `local`, `destructive` | `test_deploy.py::test_T1_only_service_port_no_infra` |
| T2 | A2 | R8, «сбои» | площадка без входа | `make deploy` без одного из `REPORTS_URL`, `REPORTS_PORT`, `DATA_DIR`, `COMPOSE_PROJECT` (по очереди) | ошибка; в сообщении имя отсутствующего входа (отображение 3.4); входов по SSH на сервер не прибавилось | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T2_missing_contract_field_stops_before_ssh` |
| T3 | A3 | R8 | рабочее дерево reports | `git grep` отслеживаемых файлов вне `tasks/`, `docs/` | нет `reports.neral.tech`, `/srv/reports`, `ACME_EMAIL`, `TLS_MODE` | проверка репозитория | `local` | `test_repo.py::test_T3_no_platform_values_in_service` |
| T4 | A4 | R9, R5 | `DATA_DIR` — обычный каталог (проверено `mountpoint`) | та же выкатка, что T1 | успех; `PG_VERSION` лежит в `DATA_DIR`; все тома проекта привязаны к каталогам внутри `DATA_DIR` | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T4_data_dir_plain_dir_holds_data` |
| T5 | — | R9, «сбои» | `DATA_DIR` нет / принадлежит root / tmpfs 10 МБ (< `MIN_FREE_MB`) | `make deploy` | ошибка «машина не готова» с путём `DATA_DIR`; на сервере нет контейнеров и образа сервиса | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T5_host_not_ready[none\|readonly\|small]` |
| T6 | A5 | R10, R3 | выкатка T1 | запросы через вход и на `127.0.0.1:${SERVICE_PORT}` | через вход: `/health` — версия тега, `POST /v1/runs` без ключа — `401`, `/widget/neral-report.js` — `200`, `/metrics` — `404`; на хосте `/health` — версия тега | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T6_smoke_through_edge` |
| T7 | A6 | R10 (а) | выкачен базовый тег | `make deploy` образа, падающего при старте | ошибка; на хосте и через вход — базовый тег (откат) | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T7_broken_image_rolls_back` |
| T8 | A7 | R10 (б), «сбои» | выкачен базовый тег; маршрут сервиса снят во входе | `make deploy` тега `-next`; маршрут вернуть; затем сломанный образ | первая выкатка — ошибка, на хосте `-next` (без отката); после возврата маршрута через вход `-next`; сломанный образ откатывается на `-next` — новый тег подтверждён | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T8_edge_failure_no_rollback` |
| T9 | — | R10 (а), «сбои» | выкачен базовый тег; другой процесс слушает `127.0.0.1:<порт+1>` | `make deploy` тега `-next` с `SERVICE_PORT=<порт+1>` | ошибка; откат — на хосте и через вход базовый тег | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T9_busy_port_rolls_back` |
| T10 | A8 | R11, 3.2 | выкатка T1, инсталляция `public` с `public_runs_per_ip_hour: 3`, пакет опубликован (`packages:sync`) | 4 запуска через вход с машины прогона, каждый с новым публичным токеном и своим поддельным `X-Forwarded-For`; затем запуск через вход с самого сервера (источник `127.0.0.1`) | `202, 202, 202, 429` — лимит как для одного клиента; второй клиент — `202` (адреса различаются; сервис, не читающий `X-Forwarded-For`, видит у обоих адрес сети Docker и отказывает) | тестовый сервер | `local`, `destructive` | `test_deploy.py::test_T10_forged_xff_does_not_split_limit` |
| T11 | A10 | R12 | рабочее дерево reports | `git grep 'alert:'` вне `tasks/`, `docs/` | есть `ReportsDown`, `PostgresDown`, `RunsFailingHigh`, `RunQueueStuck`; нет `DiskUsage*`, `CertExpiringSoon` | проверка репозитория | `local` | `test_repo.py::test_T11_alerts_service_only` |
| T12 | A10 | R12 | — | `make check` (в т. ч. `promtool test rules`) | проходит | проверка репозитория | — | `make check` в `reports` (как T53 `reports-service`) |
| T13 | A11 | R1–R5, R3 | рабочее дерево devops | чтение документов | `contract.md` с версией `1.0.0` и полями 3.1; в `README.md` строка reports: порт, `/srv/reports`, `neral-reports`, все публичные пути, версия `1.0.0`; в паспорте A2 `29.9.0`, `5.6.0`, `userland-proxy`; настоящий `edge/Caddyfile`, разобранный `caddy adapt` образа входа: домен reports → `127.0.0.1:<порт строки>` ровно по публичным путям, прокси — первым маршрутом, прочее — `404`, без `trusted_proxies` и переопределения `X-Forwarded-*` (образ входа — локальный, без скачивания); `set-gh-secrets.py` вносит `SERVICE_URL`, `SERVICE_PORT`, `DATA_DIR`, `COMPOSE_PROJECT` | проверка репозитория | `local` | `test_repo.py::test_T13_contract_documents` |
| T16 | A11 | R4 | копия `set-gh-secrets.py`, `inventory.env` по шаблону `inventory.env.example` с выдуманными значениями, подменённый `gh` | запуск без ошибок; запуск, где `gh` отказывает на `S3_SECRET_KEY` и печатает значение в ошибке | `SERVICE_URL`, `SERVICE_PORT`, `DATA_DIR`, `COMPOSE_PROJECT` — `gh variable set`; при отказе — ненулевой код; ни в одном выводе нет выдуманных ключей, адресов, секрета | проверка репозитория | `local` | `test_repo.py::test_T16_set_gh_secrets_fails_loud_without_values` |
| T14 | A9 | R7 | локальный стенд reports | T49–T51 `reports-service` без правки | зелёные | локальный стенд | `local`, `destructive` | `reports-service/test_stand.py::test_T49…T51` (регрессия) |
| T15 | A11 | R1, R4, R11, R13, R14 | — | ревью Codex и владельца | `contract.md` разделы 3.1–3.4 и правило версий; `set-gh-secrets.py` не печатает значений; комментарий-ссылка на контракт у `FORWARDED_ALLOW_IPS`; `deploy/README.md` reports без разделов «Машина», «DNS»; пометки в спеке `reports-service` R31, R33, R35, R36 | документы | — | ручной — содержательная проверка текста, автоматом проверяется только наличие (T13) |

## Покрытие

| A | Тесты | | R | Через |
| --- | --- | --- | --- | --- |
| A1 | T1 | | R1 | T13, T15 |
| A2 | T2 | | R2 | T13 |
| A3 | T3 | | R3 | T6 (вход-имитация), T13 (настоящий `Caddyfile`, `caddy adapt`) |
| A4 | T4 | | R4 | T13, T15, T16 |
| A5 | T6 | | R5 | T13, T4 (класс сохранности — каталог, не диск) |
| A6 | T7 | | R6 | T1 |
| A7 | T8 | | R7 | T14 |
| A8 | T10 | | R8 | T1, T2, T3 |
| A9 | T14 | | R9 | T4, T5 |
| A10 | T11, T12 | | R10 | T6, T7, T8, T9 |
| A11 | T13, T15, T16 | | R11 | T10, T15 |
| | | | R12 | T11, T12 |
| | | | R13, R14 | T15 |

«Поведение при сбоях»: нет поля — T2; `DATA_DIR` нет / без записи / мало места — T5; порт занят — T9; сервис не
здоров — T7; вход не пропускает — T8; путь не внесён во вход — T6 (через вход проверяются `/v1/*` и `/widget/*`);
пересоздание ВМ — не проверяется (класс сохранности записан в паспорте, T13). Безопасность: подделка
`X-Forwarded-For` — T10; секреты в выводе выкатки — T1; `/metrics` снаружи — T6. Требований качества с порогом в
спеке нет.

## Краснота против `main`

Прогон 2026-10-09: `neral-e2e` `test/service-contract` `0ff9a5d5b738738239707c2ff34f17dd342ce248`, `neral-reports` `main` `308ecbd8060881daa9572621f044d56cd0993bf4`, образ `neral-reports/service:869e5113c697`, `neral-devops` `main`.
Новых тестов 14 (T1–T11, T13; T5 — три случая) — все красные по ожидаемой причине (после ревью добавлен T16 — красный: скрипт вносит только `secret set`, переменных `SERVICE_*` нет):
- T1, T4, T6–T10 — `make deploy` по полям контракта не проходит: `deploy.sh` требует `ACME_EMAIL` (`TLS_MODE=acme`);
- T2 — сообщение об отказе называет `ACME_EMAIL`, а не недостающее поле;
- T5 — отказ до проверки машины, без «машина не готова» и пути `DATA_DIR`;
- T3 — `reports.neral.tech`, `/srv/reports`, `ACME_EMAIL`, `TLS_MODE` в workflow, compose, `deploy/`;
- T11 — `DiskUsageWarning`, `DiskUsageCritical`, `CertExpiringSoon` в правилах;
- T13 — нет `contract.md`.
Обвязка проверена отдельно на тестовом сервере (не тестами задачи): вход проксирует на `127.0.0.1:${SERVICE_PORT}`,
заменяет присланный `X-Forwarded-For` адресом клиента, отвечает `404` на `/metrics` и после снятия маршрута;
`DATA_DIR` — не точка монтирования; конфиг инсталляции и источник доступны внутри сервера. T12, T14 — существующие
тесты `reports-service`, на `main` зелёные (прогон 2 задачи `reports-service`).

## Допущения

- **Имена входов `make deploy`** — отображение 3.4 (`REPORTS_URL`, `REPORTS_PORT`, `DATA_DIR`, `COMPOSE_PROJECT`);
  T2 требует в сообщении имя отсутствующего входа (спека 0.3, A2; ревью W8).
- **Дымовая проверка (б) — с машины прогона,** корень CA входа передаётся стандартными `CURL_CA_BUNDLE` и
  `SSL_CERT_FILE` (на A2 сертификат публичный). Если реализация перенесёт шаг (б) на машину (спека, раздел 7), обвязке
  понадобится доверие к CA входа внутри тестового сервера.
- **Раскладка конфига в `DATA_DIR`** — `config/{installations,packages}`, `sources.env`, `keys.env` (как в
  `deploy/README.md` reports): T10 кладёт конфиг инсталляции до выкатки, как владелец. Это раскладка сервиса, не
  контракта.
- **Скачивание образов.** Docker внутри тестового сервера сам скачивает сторонние образы compose (~0,4 ГБ на каждый
  сервер, как T52 `reports-service`): перенос с хоста (`docker save | load`) теряет digest, по которому их закрепляет
  compose (проверено 2026-10-09). Образ входа Caddy переносится с хоста по тегу, без скачивания. Тесты T1, T4, T6, T10
  делят одну выкатку; T7–T9 — по своему серверу: полный прогон — 4 сервера, ~1,6 ГБ скачивания и 2–3 сборки
  образов-наследников (`-broken`, `-next`, без скачивания). Запуск — по команде владельца.
- **T52 `reports-service`** заменяется T1, T6, T7 (спека, раздел 5; изменение требования R31/R35 через R14): в ветке
  `test/service-contract` помечен `skip` со ссылкой на замену (ревью W7) — утверждается вместе с тестами задачи.
- **Порядок смены порта и путей (3.5)** — процедура devops, автоматом не проверяется; несогласованную смену порта
  ловит шаг R10 (б) — тот же механизм, что T8.
