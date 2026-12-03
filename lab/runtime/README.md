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
| dbt (`--profile tools`) | `neral-lab/dbt:1.8.4` (собирается из `images/Dockerfile.dbt`: dbt-core 1.8.4 + dbt-clickhouse 1.8.4, пользователь `dbt`) | технический пример подключения `dbt/profiles.yml`; минимальный проект без моделей `dbt/dbt_project.yml` |
| caddy | `caddy:2.8` | basic-auth: `:8080` — ClickHouse HTTP (`/clickhouse/`), Airflow UI (`/airflow/`), страница задания; `:8081` — тот же Airflow UI |
| загрузчик raw | `neral-lab/loader:1` (`images/Dockerfile.loader`: python 3.12 + clickhouse-driver 0.2.9 + `lab/gen` + `images/loader_entry.py`) | `lab.sh reset-raw` |

Версии сведены в `.env.example` и в defaults `compose.yml` (тест следит за совпадением); digest можно
закрепить в `.env` (state). `clickhouse 24.8` — LTS, на нём загрузчик B1 проверен живьём; остальные
версии — по документации образов, живая сверка — интеграционный прогон на A2.

## Команды

~~~bash
cd lab/runtime
./lab.sh init            # state вне git: .env (0600) со случайными секретами, page-password (0600), датасет seed 42
./lab.sh start           # docker compose up -d; повторный up сохраняет данные (именованные тома)
./lab.sh health          # ждать ClickHouse/Postgres/Airflow webserver+scheduler/Caddy (до 5 мин), состояние без секретов
./lab.sh reset-raw       # только предупреждение (код 2); reset-raw --yes — восстановить исходный raw
./lab.sh dbt -- debug    # dbt -- debug в контейнере платформы (профиль /platform) — технический пример; `--` снимается
./lab.sh sql 'SELECT 1'  # SQL через HTTP от пользователя candidate — технический пример
./lab.sh status | stop | restart
./lab.sh destroy --yes   # контейнеры, тома и state — необратимо
~~~

- `LAB_STATE` — каталог state (по умолчанию `lab/runtime/state/`, в `.gitignore`). Без state (или при
  неполном state — один из двух файлов) любая команда, кроме `init`, завершается кодом 1 с инструкцией;
  `reset-raw`/`destroy` без `--yes` — код 2.
- **Что сбрасывается.** `reset-raw --yes` запускает загрузчик B1 (`lab/gen/loader.py`): полностью
  заменяет только 7 raw-таблиц базы `retail` (`raw_customer, raw_product, raw_order, raw_order_item,
  raw_payment, raw_refund, raw_ad_spend`) фиксированным набором seed 42. Рабочие базы и таблицы
  кандидата не затрагиваются. Замена не атомарна (отказ после TRUNCATE — частичная замена, ошибка
  явная, повтор безопасен) — поведение B1, `lab/docs/dataset.md`.
- **Секреты** генерирует `init` в два файла: `state/base.env` (только теги образов) и `state/secret.env`
  (пароли ClickHouse candidate/lab_loader, Postgres, Airflow, Fernet-ключ, bcrypt-хеш basic-auth Caddy).
  Оба файла передаются compose только как `--env-file` для интерполяции `${…}`; у сервисов **нет**
  `env_file`, каждый получает через `environment` только свои переменные (проверяет тест):
  - код решения (`airflow-scheduler` с LocalExecutor, `airflow-webserver`, `dbt`) — только пароль
    ClickHouse `candidate` (+ собственные DB credentials/ключи Airflow, без которых Airflow не работает:
    это Named limitation — изоляция между процессом Airflow и его DAG невозможна, граница — контейнер
    и учётки ClickHouse; пароль `lab_loader`, basic-auth Caddy и пароль ui-пользователя Airflow код
    решения не видит);
  - `clickhouse` — оба пароля ClickHouse (`users.xml`, `from_env`); `postgres` — свой пароль;
    `caddy` — только basic-auth; `airflow-init` — единственный, кто видит пароль ui-пользователя Airflow.
  `init` пишет файлы атомарно (tmp → rename) с `umask 077` до создания любых файлов state. Значения
  `secret.env` хранятся в **single quotes** — dotenv Compose интерполирует `$VAR` в unquoted и
  double-quoted значениях, single-quoted хранит literal (поэтому bcrypt-хеш с `$` не искажается).
  В argv процессов хоста нет значений секретов (проверяется тестами): DSN загрузчика собирает
  `images/loader_entry.py` внутри контейнера, SQL уходит в контейнер по stdin. Границы **внутри
  контейнеров** (не обещания «нигде в argv»): `airflow-init` передаёт пароль ui-пользователя Airflow
  аргументом `airflow users create -p` (CLI Airflow не принимает иначе; одноразовый платформенный
  контейнер без кода решения); пример `lab.sh sql` пишет конфиг wget с парольным header и тело SQL в
  файлы `/tmp` (0600) платформенного контейнера ClickHouse и вызывает `wget --config/--post-file` —
  в argv `wget` внутри контейнера пароля нет, но env/`/tmp` этого контейнера — его граница.
  Вывод команд и журнала маскируется по **фактическим значениям** из `secret.env`.
  Повторный `init` секреты не меняет; после частичного сбоя — пересоздаёт оба файла.
  Пароль страницы задания — `state/page-password`, передаёт кандидату владелец (ADR-029).
- **Код решения.** DAG — том `solution-dags` (`/opt/airflow/dags`, `airflow-scheduler` rw, webserver ro),
  проект dbt — отдельный том `solution-dbt` (`/solution` в контейнере dbt), логи Airflow — общий том
  `airflow-logs`. Вместо именованных томов можно подключить каталоги ВМ: `LAB_SOLUTION_DAGS=<путь>`,
  `LAB_SOLUTION_DBT=<путь>` в `state/base.env` (владелец bind-каталога: `50000:50000` для DAG — uid
  Airflow, `10001:10001` для dbt; именованный том `solution-dbt` при первом монтировании наследует
  владельца каталога образа `dbt`, поэтому запись `target/` работает без chmod 777; `logs/` dbt пишет в
  `/home/dbt` образа — `DBT_TARGET_PATH`/`DBT_LOG_PATH` в compose). DAG **не может** запустить dbt: у контейнеров DAG нет
  Docker socket, dbt живёт в отдельном контейнере — dbt запускается только `lab.sh dbt -- <args>`.
  Пользователь Airflow `candidate` создаётся с ролью `User` (`AIRFLOW_ROLE` в `secret.env`): видит и
  запускает свои DAG, не управляет пользователями/конфигурацией Airflow. `airflow-init` идемпотентен:
  при повторном `up` пользователь уже есть — `users create` не вызывается, прочие ошибки не подавляются.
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

## BI — неразрешённый блокер (решение владельца)

BI как отдельный сервис в B2 **не реализован**. Исполнитель не уполномочен отменять критерий «BI
доступен» — это открытый блокер, без него B2 не готова. Состояние вариантов (без скачиваний):

- `demo/web` (FastAPI/React) — сильно связан со сценариями демо и копирует его ответы; непригоден как есть.
- Evidence — требует npm-сборки дашборда; при деплое решения загрузки запрещены (ADR-026). Возможный
  путь: платформенный образ Evidence с **предустановленными** зависимостями, дашборд решения собирается
  из template'ов внутри образа без сети — требует точного анализа (что именно Evidence тянет при build
  дашборда) до решения; в кругах 1–2 не исследовался (запрещены скачивания). В круге 2 не реализован.
- Третий BI не создаётся. Эталонных дашбордов с ответами в среде быть не должно.

Что доступно сейчас технически: ClickHouse HTTP (`/clickhouse/play`) и SQL-выгрузка — это не BI.
Проблема не переносится в B3: без BI среда неполна, вопрос — владельцу после анализа Evidence.
ClickHouse/Airflow/dbt-часть можно проверять промежуточной интеграцией на A2, но B2 не закрывается
без BI или явного решения владельца.

## Проверки

- Локально (stdlib, без Docker/сети): `cd lab/runtime && python3 -m unittest -v test_runtime` —
  конфигурация compose и ClickHouse, команды `lab.sh` с подменным `docker` (отказ без state,
  предупреждение перед разрушением, секреты вне argv и вывода).
- Интеграция на временной ВМ A2 (маркер `cloud`, Docker на ВМ стенда, не у владельца):
  `e2e/tests/lab/b2-runtime/test_b2_runtime.py` — один сценарий: init → start → health → raw по
  manifest → произвольный SQL → рабочая таблица → restart/повторный up → порча raw → `reset-raw`
  без `--yes` (предупреждение) и с `--yes` (raw восстановлен, рабочая таблица сохранена) → dbt debug,
  Airflow за basic-auth (`:8080/airflow/` и `:8081`) → разделение секретов (env контейнера scheduler) →
  секреты вне вывода → destroy. Нет Docker — ошибка, не skip. State и журнал сохраняются в
  `B2_KEEP_DIR` для разбора; отказ cleanup не маскирует ошибку теста. Запуск (каталог тестов есть
  только в ветке neral-e2e — `--tests` обязателен):
  `cd e2e && stand/a2/stand.sh run --task b2-runtime --repo lab=feature/b2-runtime --tests feature/b2-runtime --regression lab`

## Статус проверок (честно)

- Проверено локально: 19 тестов `test_runtime` (конфиги, команды, секреты), `lab/gen` — 23 теста без
  регрессии; `images.py` стенда находит все сторонние образы.
- **Не проверено**: живой запуск compose на ВМ (версии Airflow/dbt/Caddy, `users.xml` ClickHouse с
  `from_env`, Caddyfile, healthcheck Airflow), интеграционный сценарий целиком, замеры ресурсов.
  Всё это — отдельный запуск ведущего на временной A2 после ревью (блок 2).
