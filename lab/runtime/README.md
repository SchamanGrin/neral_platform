# Платформенный runtime ВМ задания (B2)

Инфраструктура платформы для задания BI Lab: compose, закреплённые версии, конфиги и команды
`init / start / health / reset-raw / stop / restart / destroy`. Это **не** решение кейса: здесь нет
витрин, формул, DAG решения и дашборда с ответами ([neral_platform#9](https://github.com/SchamanGrin/neral_platform/issues/9),
ADR-026, ADR-030, ADR-040). Кандидат не видит этот каталог, Docker и compose — только сервисы через
Caddy по реквизитам со страницы задания. Словарь данных и кейс — `lab/docs/case.md` (кандидатский),
восстановление набора — `lab/docs/dataset.md` (платформенный).

## Состав

| Сервис | Образ (закреплён) | Роль |
| --- | --- | --- |
| clickhouse | `clickhouse/clickhouse-server:24.8` | данные raw + рабочие базы кандидата; HTTP 8123 внутри сети |
| postgres | `postgres:16` | метаданные Airflow |
| airflow-webserver, airflow-scheduler, airflow-init | `apache/airflow:2.9.3-python3.11` | LocalExecutor; предлагается, обязательного DAG нет |
| dbt (`--profile tools`) | `neral-lab/dbt:1.8.4` (собирается из `images/Dockerfile.dbt`: dbt-core 1.8.4 + dbt-clickhouse 1.8.4) | технический пример подключения `dbt/profiles.yml` |
| caddy | `caddy:2.8` | basic-auth: `:8080` — ClickHouse HTTP (`/clickhouse/`) и страница задания, `:8081` — Airflow |
| загрузчик raw | `neral-lab/loader:1` (`images/Dockerfile.loader`: python 3.12 + clickhouse-driver 0.2.9 + `lab/gen`) | `lab.sh reset-raw` |

Версии сведены в `.env.example` и в defaults `compose.yml` (тест следит за совпадением); digest можно
закрепить в `.env` (state). `clickhouse 24.8` — LTS, на нём загрузчик B1 проверен живьём; остальные
версии — по документации образов, живая сверка — интеграционный прогон на A2.

## Команды

~~~bash
cd lab/runtime
./lab.sh init            # state вне git: .env (0600) со случайными секретами, page-password (0600), датасет seed 42
./lab.sh start           # docker compose up -d; повторный up сохраняет данные (именованные тома)
./lab.sh health          # ждать ClickHouse/Postgres/Airflow (до 5 мин), показать состояние без секретов
./lab.sh reset-raw       # только предупреждение (код 2); reset-raw --yes — восстановить исходный raw
./lab.sh dbt -- debug    # dbt в контейнере платформы (профиль /platform) — технический пример
./lab.sh sql 'SELECT 1'  # SQL через HTTP от пользователя candidate — технический пример
./lab.sh status | stop | restart
./lab.sh destroy --yes   # контейнеры, тома и state — необратимо
~~~

- `LAB_STATE` — каталог state (по умолчанию `lab/runtime/state/`, в `.gitignore`). Без state любая
  команда, кроме `init`, завершается кодом 1 с инструкцией; `reset-raw`/`destroy` без `--yes` — код 2.
- **Что сбрасывается.** `reset-raw --yes` запускает загрузчик B1 (`lab/gen/loader.py`): полностью
  заменяет только 7 raw-таблиц базы `retail` (`raw_customer, raw_product, raw_order, raw_order_item,
  raw_payment, raw_refund, raw_ad_spend`) фиксированным набором seed 42. Рабочие базы и таблицы
  кандидата не затрагиваются. Замена не атомарна (отказ после TRUNCATE — частичная замена, ошибка
  явная, повтор безопасен) — поведение B1, `lab/docs/dataset.md`.
- **Секреты** генерирует `init` (`secrets`): пароли ClickHouse (candidate, lab_loader), Postgres,
  Airflow, Fernet-ключ, bcrypt-хеш basic-auth Caddy. Они передаются только через `--env-file` и env
  контейнеров — в argv процессов хоста только имена переменных; вывод `docker` маскируется, журнал
  `state/lab.log` секретов не содержит (проверяется тестами). Повторный `init` секреты не меняет.
  Пароль страницы задания — `state/page-password`, передаёт кандидату владелец (ADR-029).
- Пользователь ClickHouse `candidate` — полный доступ к данным своей ВМ, без управления пользователями
  (`access_management=0`); `lab_loader` — отдельный платформенный, чтобы реквизиты страницы задания
  не подходили к `reset-raw`; `default` закрыт. Профили ограничивают память/время/потоки на запрос.

## Границы и изоляция

- Ни у одного контейнера нет `privileged`, docker socket, `host network`, `cap_add`; `no-new-privileges`,
  `mem_limit` 1g / `pids_limit` 256 на сервис; наружу опубликован только Caddy и только на `127.0.0.1`
  (прокси `lab-ctl` — C1). Проверяется `test_runtime.py`.
- Код решения исполняется в контейнерах платформы от их непривилегированных пользователей; пакетов при
  деплое нет — все зависимости внутри образов (`Dockerfile.dbt`, `Dockerfile.loader`), `dbt deps` в
  рантайме не выполняется.
- Данные, state, build outputs — вне git (`state/`); повторный `start`, `restart` и рестарт ВМ данные
  сохраняют (тома `ch-data`, `pg-data`).
- Размер ВМ — 2 vCPU / 8 ГБ (ADR-039): сумма `mem_limit` ≈ 7 ГБ при 7 сервисах, потолок — по замерам
  интеграционного прогона (шаг `vm` стенда пишет пик памяти в итоги).

## Решение по BI (обратимое техническое, ведущий)

Из согласованных вариантов ни один не пригоден как есть для этого блока: `demo/web` (FastAPI/React)
сильно связан со сценариями демо и копирует его ответы; Evidence требует npm-сборки дашборда
кандидата при деплое — это загрузки/установка зависимостей на деплое (запрещено ADR-026). Поэтому в B2
BI как отдельный сервис **не поднимается**: техническая доступность данных для визуализации —
ClickHouse HTTP (`/clickhouse/play`, встроенный интерфейс запросов) и SQL-выгрузка;BI-слой — отдельный
вопрос B3/владельца (готовый дашборд с ответами в среде быть не должно в любом случае). Ограничение
зафиксировано, чтобы не выдавать отсутствие BI за проверенное наличие.

## Проверки

- Локально (stdlib, без Docker/сети): `cd lab/runtime && python3 -m unittest -v test_runtime` —
  конфигурация compose и ClickHouse, команды `lab.sh` с подменным `docker` (отказ без state,
  предупреждение перед разрушением, секреты вне argv и вывода).
- Интеграция на временной ВМ A2 (маркер `cloud`, Docker на ВМ стенда, не у владельца):
  `e2e/tests/lab/b2-runtime/test_b2_runtime.py` — один сценарий: init → start → health → raw по
  manifest → произвольный SQL → рабочая таблица → restart/повторный up → порча raw → `reset-raw`
  без `--yes` (предупреждение) и с `--yes` (raw восстановлен, рабочая таблица сохранена) → dbt debug,
  Airflow за basic-auth → секреты вне вывода → destroy. Запуск:
  `cd e2e && stand/a2/stand.sh run --task b2-runtime --repo lab=feature/b2-runtime` (рецепт
  `recipes/lab.sh` собирает платформенные образы и гоняет unittest в `check`).

## Статус проверок (честно)

- Проверено локально: 19 тестов `test_runtime` (конфиги, команды, секреты), `lab/gen` — 23 теста без
  регрессии; `images.py` стенда находит все сторонние образы.
- **Не проверено**: живой запуск compose на ВМ (версии Airflow/dbt/Caddy, `users.xml` ClickHouse с
  `from_env`, Caddyfile, healthcheck Airflow), интеграционный сценарий целиком, замеры ресурсов.
  Всё это — отдельный запуск ведущего на временной A2 после ревью (блок 2).
