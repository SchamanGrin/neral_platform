# Платформенный runtime ВМ задания (B2)

Инфраструктура платформы для задания BI Lab: compose, закреплённые версии, конфиги и команды
`init / start / health / reset-raw / stop / restart / destroy`. Это **не** решение кейса: здесь нет
витрин, формул, DAG решения и дашборда с ответами ([neral_platform#9](https://github.com/SchamanGrin/neral_platform/issues/9),
ADR-026, ADR-030, ADR-040). BI — платформенный сервис визуализации (ADR-014, FastAPI + React/TypeScript)
с одним нейтральным техническим примером; Evidence отклонён. Кандидат не видит этот каталог, Docker и compose — только сервисы через
Caddy по реквизитам со страницы задания. Словарь данных и кейс — `lab/docs/case.md` (кандидатский),
восстановление набора — `lab/docs/dataset.md` (платформенный).

## Состав

| Сервис | Образ (закреплён) | Роль |
| --- | --- | --- |
| clickhouse | `clickhouse/clickhouse-server:24.8` | данные raw + рабочие базы кандидата; HTTP 8123 внутри сети |
| postgres | `postgres:16` | метаданные Airflow |
| airflow-webserver, airflow-scheduler, airflow-init | `apache/airflow:2.9.3-python3.11` | LocalExecutor; предлагается, обязательного DAG нет |
| dbt (`--profile tools`) | `neral-lab/dbt:1.8.4` (собирается из `images/Dockerfile.dbt`: python 3.12-slim + dbt-core 1.8.4 + dbt-clickhouse 1.8.4, обе версии ставятся при сборке образа, пользователь `dbt`) | технический пример подключения `dbt/profiles.yml`; минимальный проект без моделей `dbt/dbt_project.yml` |
| caddy | `caddy:2.8` | basic-auth: `:8080` — ClickHouse HTTP (`/clickhouse/`), Airflow UI (`/airflow/`), BI (`/bi/`), страница задания; `:8081` — тот же Airflow UI |
| загрузчик raw / sql-клиент | `neral-lab/loader:1` (`images/Dockerfile.loader`: python 3.12 + clickhouse-driver 0.2.9 + `lab/gen` + `images/loader_entry.py`) | `lab.sh reset-raw` (режим загрузки); `lab.sh sql` (режим `sql`, stdlib) |
| bi | `neral-lab/bi:1` (target `runtime` образа `bi/Dockerfile`: FastAPI 0.118 + uvicorn 0.37; пользователь `bi` uid 10001) | платформенный BI (ADR-014): нейтральный технический пример `SELECT 1` к ClickHouse, без витрин/дашборда; после `bi-deploy` — API+frontend решения из тома `bi-solution:ro`; Caddy → `/bi/` |
| (bi-builder) | `neral-lab/bi-builder:1` (target `builder`: node 22 + React 19.3/TypeScript 5.9/Vite 7.3 по lockfile) | не сервис compose: одноразовый контейнер `lab.sh bi-deploy` (`--network none`), offline-сборка frontend решения |

Версии сведены в `.env.example` и в defaults `compose.yml` (тест следит за совпадением); digest можно
закрепить в `.env` (state). `clickhouse 24.8` — LTS, на нём загрузчик B1 проверен живьём; остальные
версии — по документации образов, живая сверка — интеграционный прогон на A2.

## Команды

~~~bash
cd lab/runtime
./lab.sh init            # state вне git: .env (0600) со случайными секретами, page-password (0600), датасет seed 42
./lab.sh start           # docker compose up -d; повторный up сохраняет данные (именованные тома)
./lab.sh health          # ждать ClickHouse/Postgres/Airflow webserver+scheduler/BI/Caddy (до 5 мин), состояние без секретов
./lab.sh reset-raw       # только предупреждение (код 2); reset-raw --yes — восстановить исходный raw
./lab.sh reset-raw --yes --case larch_valley   # raw demo-сценария Larch Valley (база larch_valley,
                                               # набор state/dataset-larch-valley, lab/docs/larch-dataset.md)
./lab.sh dbt -- debug    # dbt -- debug в контейнере платформы (профиль /platform) — технический пример; `--` снимается
./lab.sh sql 'SELECT 1'  # SQL через HTTP от пользователя candidate — технический пример (одноразовый контейнер, SQL по stdin)
./lab.sh bi-deploy <dir> # деплой решения BI из подготовленного каталога: allowlist → offline builder (--network none,
                         #   uid 10001) → атомарное переключение API+frontend → только bi перезапущен; ошибка — прежний результат
./lab.sh render-page --task <README.md> --gitea-state <state.json> --gitea-url https://<gitea>
                         # собрать state/page/index.html: только реквизиты кандидата (allowlist), Caddy отдаёт корень :8080
./lab.sh status | stop | restart
./lab.sh destroy --yes   # контейнеры, тома и state — необратимо
~~~

- `LAB_STATE` — каталог state (по умолчанию `lab/runtime/state/`, в `.gitignore`). Без state (или при
  неполном state — один из двух файлов) любая команда, кроме `init`, завершается кодом 1 с инструкцией;
  `reset-raw`/`destroy` без `--yes` — код 2.
- `LAB_COMPOSE_PROJECT` — имя compose project (по умолчанию `neral-lab`); `LAB_HTTP_PORT` /
  `LAB_AIRFLOW_RESERVE_PORT` — опубликованные loopback-порты Caddy (по умолчанию `8080`/`8081`).
  Для локального прогона рядом с другими сервисами они задаются явно — [`local-run.md`](local-run.md).
- **Что сбрасывается.** `reset-raw --yes` запускает загрузчик B1 (`lab/gen/loader.py`): полностью
  заменяет только 7 raw-таблиц базы `retail` (`raw_customer, raw_product, raw_order, raw_order_item,
  raw_payment, raw_refund, raw_ad_spend`) фиксированным набором seed 42. Рабочие базы и таблицы
  кандидата не затрагиваются. Замена не атомарна (отказ после TRUNCATE — частичная замена, ошибка
  явная, повтор безопасен) — поведение B1, `lab/docs/dataset.md`. Сам набор (`state/dataset`) читается
  непривилегированным загрузчиком: каталоги набора — 0755, файлы — 0644 (`lab.sh init` и перед каждой
  загрузкой в `reset-raw`, идемпотентно). Родитель `state` остаётся 0700, секреты и `page-password` —
  0600: в контейнер монтируется только `state/dataset` (`:ro`), остальное не публикуется.
- **Секреты** генерирует `init` в два файла: `state/base.env` (только теги образов) и `state/secret.env`
  (пароли ClickHouse candidate/lab_loader, Postgres, Airflow, Fernet-ключ, bcrypt-хеш basic-auth Caddy).
  Оба файла передаются compose только как `--env-file` для интерполяции `${…}`; у сервисов **нет**
  `env_file`, каждый получает через `environment` только свои переменные (проверяет тест):
  - код решения (`airflow-scheduler` с LocalExecutor, `airflow-webserver`, `dbt`) — пароль ClickHouse
    `candidate`; контейнеры Airflow — плюс их **собственные** реквизиты Airflow (пароль Postgres, Fernet-ключ,
    secret key webserver), без которых Airflow не работает: это Named limitation — DAG исполняется внутри
    процесса scheduler и видит их; граница — контейнер и учётки ClickHouse (пароль `lab_loader`, basic-auth
    Caddy и пароль ui-пользователя Airflow код решения не видит); `dbt` — только пароль `candidate`;
  - `bi` — платформенный сервис визуализации (не код решения), та же граница, что `dbt`: ТОЛЬКО пароль
    `candidate` (пароль — в env контейнера, в HTTP-запросе к ClickHouse — в заголовке, не в URL; ответ API
    при отказе базы содержит только тип ошибки без текста исключения — в нём может быть адрес/реквизиты);
  - `clickhouse` — оба пароля ClickHouse (`users.xml`, `from_env`); `postgres` — свой пароль;
    `caddy` — только basic-auth; `airflow-init` — единственный, кто видит пароль ui-пользователя Airflow.
  `init` пишет файлы атомарно (tmp → rename) с `umask 077` до создания любых файлов state. Значения
  `secret.env` хранятся в **single quotes** — dotenv Compose интерполирует `$VAR` в unquoted и
  double-quoted значениях, single-quoted хранит literal (поэтому bcrypt-хеш с `$` не искажается).
  В argv процессов хоста нет значений секретов (проверяется тестами): DSN загрузчика собирает
  `images/loader_entry.py` внутри контейнера; `lab.sh sql` — отдельный одноразовый контейнер того же
  образа загрузчика (режим `sql`, stdlib `urllib`): SQL уходит по stdin, пароль `candidate` — только из env
  контейнера, запрос — POST к HTTP-интерфейсу ClickHouse, ничего не пишется на диск (в контейнере
  ClickHouse файлов не остаётся, параллельные вызовы не смешиваются). Граница **внутри контейнеров**
  (не обещание «нигде в argv»): `airflow-init` передаёт пароль ui-пользователя Airflow аргументом
  `airflow users create -p` (CLI Airflow не принимает иначе; одноразовый платформенный контейнер без кода
  решения).
  Вывод команд и журнала маскируется по **фактическим значениям** из `secret.env`.
  Повторный `init` секреты не меняет; после частичного сбоя — пересоздаёт оба файлов. Значение с
  апострофом (single-quoted dotenv его не экранирует) — `init` отказывает кодом 1, не подставляя
  случайную замену: bcrypt вернуло caddy, подмена дала бы неверный хеш.
  Пароль страницы задания — `state/page-password`, передаёт кандидату владелец (ADR-029). Саму страницу
  (`state/page/index.html`) собирает `lab.sh render-page` — см. «Страница задания».
- **Код решения.** DAG — том `solution-dags` (`/opt/airflow/dags`, `airflow-scheduler` rw, webserver ro),
  проект dbt — отдельный том `solution-dbt` (`/solution` в контейнере dbt), логи Airflow — общий том
  `airflow-logs`. Вместо именованных томов можно подключить каталоги ВМ: `LAB_SOLUTION_DAGS=<путь>`,
  `LAB_SOLUTION_DBT=<путь>` в `state/base.env` (владелец bind-каталога: `50000:50000` для DAG — uid
  Airflow, `10001:10001` для dbt; именованный том `solution-dbt` при первом монтировании наследует
  владельца каталога образа `dbt`, поэтому запись `target/` работает без chmod 777; `logs/` dbt пишет в
  `/home/dbt` образа — `DBT_TARGET_PATH`/`DBT_LOG_PATH` в compose). DAG **не может** запустить dbt: у контейнеров DAG нет
  Docker socket, dbt живёт в отдельном контейнере — dbt запускается только `lab.sh dbt -- <args>`.
  Пользователь Airflow `candidate` создаётся с ролью `User` (`AIRFLOW_ROLE` в `secret.env`): видит и
  запускает свои DAG, не управляет пользователями/конфигурацией Airflow. `airflow-init`: `airflow db migrate`
  (таблицы FAB, но НЕ роли) → `airflow sync-perm` (стандартные роли Viewer/User/Op — без него `users create
  -r User` падает: `User is not a valid role. Valid roles are: [Admin, Public]`, подтверждено живым прогоном
  run3) → `users create`. Идемпотентен: при повторном `up` пользователь уже есть — `users create` не
  вызывается; прочие ошибки миграции/синхронизации/создания не подавляются. Роль кандидата НЕ повышается
  до Admin (default `User` в compose/lab.sh/.env.example — закреплено тестом).
- Пользователь ClickHouse `candidate` — полный доступ к данным своей ВМ, без управления пользователями
  (`access_management=0`); `lab_loader` — отдельный платформенный, чтобы реквизиты страницы задания
  не подходили к `reset-raw`; `default` закрыт. Профили ограничивают память/время/потоки на запрос.

## Страница задания (FR-12, ADR-029; #37 блок 2a)

Статическая страница — один файл `state/page/index.html`, никакого портала, базы и запросов к
сервисам. Caddy отдаёт её по корню `:8080` под тем же basic-auth (директива `root * /srv/page` +
`file_server`); каталог монтируется в контейнер read-only (`LAB_PAGE_DIR` — `lab.sh` экспортирует
`$LAB_STATE/page`; default в compose `./state/page` верен только для штатного state relative project
directory). `init` создаёт каталог страницы 0700 (Caddy в образе работает от root и читает его).
До первой сборки файла нет — корень отвечает 404; это явное состояние «страницы ещё нет», а не
заглушка и не забытая маршрутизация.

Сборка — `lab.sh render-page` (`lab/scripts/render_page.py`, stdlib, без сети и Docker):

~~~bash
./lab.sh render-page --task lab/template/larch_valley/README.md \
  --gitea-state <GITEA_STATE_DIR>/<assignment>.json \
  --gitea-url https://<gitea-host> [--deploy-status <deploy.json>]
~~~

- **Источники — только явные пути.** Из `state/secret.env` рендерер берёт **только allowlist**: пароль
  ClickHouse candidate, логин и пароль Airflow. State задания Gitea (`gitea_api create-assignment`:
  `assignment`, `user`, `password`, `phase`) даёт логин/пароль кандидата и `assignments/<id>`.
  Admin-, облачные и loader-пароли, ключи Airflow, bcrypt-хеш и пароль самой страницы на страницу не
  попадают (проверяется тестом по фактическим значениям).
- **Содержимое:** текст задания (README кандидатского комплекта, экранируется), что уже готово,
  ссылки на сервисы (относительные `/clickhouse/play`, `/airflow/`, `/bi/` — реквизиты не попадают в
  URL), логины/пароли кандидата, инструкция входа в ClickHouse (пользователь `candidate` в Play и
  проверочный `SELECT count() FROM larch_valley.fact_sale`), клон/пуш и правила, база `larch_valley` с
  составом raw, `attempted_sha`/`deployed_sha` и статус деплоя из state активации (`activate_solution`
  пишет `<state-dir>/<assignment>/deploy.json`: `attempted_sha`, `deployed_sha`, `status`, `step`,
  `attempted_at`, `deployed_at`; свободного текста/сырого stderr на странице нет). Файла статуса нет —
  страница честно пишет, что деплой ещё не выполнялся; после первого автодеплоя файл пишет
  `lab_dispatch.py` (entrypoint ВМ, `lab/deploy/README.md`).
- **Права и вывод:** файл 0600, атомарная замена; `stdout` — только путь и статус, значения секретов
  не печатаются; кандидатский код не импортируется и не исполняется.

## Доступ к ClickHouse через прокси

Наружу опубликован только Caddy (`127.0.0.1:8080`), поэтому ClickHouse доступен только через
`/clickhouse/*`: `handle_path` снимает префикс, а basic-auth страницы задания до ClickHouse НЕ доходит
(`header_up -Authorization`) — ClickHouse требует собственные `X-ClickHouse-User`/`X-ClickHouse-Key`.
Клик по `/clickhouse/` в браузере поэтому не проверяет доступ: там нет ни формы, ни страницы, только
HTTP-интерфейс. Смотреть так:

- **Кандидат** работает во встроенном интерфейсе запросов ClickHouse `/clickhouse/play` (ClickHouse
  отдаёт его по `/play` за тем же прокси): открывает страницу задания → Play, вводит пользователя
  `candidate` и пароль со страницы, проверяет доступ запросом
  `SELECT count() FROM larch_valley.fact_sale`. Из кода — HTTP POST на `/clickhouse/`: SQL телом,
  реквизиты в заголовках (пример в `docs/raw.md` кандидатского комплекта).
- **Проверка платформы** (на ВМ задания, без пароля в URL и argv): скрипт сам читает `state/secret.env`
  и `state/page-password` и передаёт значения только в заголовки, SQL — телом POST, поэтому ни пароль,
  ни SQL не видны в `ps`:

~~~bash
# из каталога lab/runtime ВМ задания; при нештатном state путь `state` заменить на LAB_STATE
python3 - <<'PY'
import base64, pathlib, urllib.request

state = pathlib.Path("state")
values = dict(line.split("=", 1) for line in (state / "secret.env").read_text().splitlines() if "=" in line)
plain = lambda value: value[1:-1] if len(value) > 1 and value[0] == value[-1] == "'" else value
basic = plain(values["LAB_BASIC_AUTH_USER"]) + ":" + (state / "page-password").read_text().strip()
request = urllib.request.Request(
    "http://127.0.0.1:8080/clickhouse/?default_format=TSVRaw",
    data=b"SELECT count() FROM larch_valley.fact_sale", method="POST",
    headers={"Authorization": "Basic " + base64.b64encode(basic.encode()).decode(),
             "X-ClickHouse-User": "candidate",
             "X-ClickHouse-Key": plain(values["CLICKHOUSE_CANDIDATE_PASSWORD"])})
print(urllib.request.urlopen(request, timeout=60).read().decode().strip())
PY
~~~

Живьём `/clickhouse/play` через прокси и этот запрос ещё не проверялись (локально проверяется только
конфигурация Caddy и рендер страницы); живая проверка — на стенде A2.

## Границы и изоляция

- Ни у одного контейнера нет `privileged`, docker socket, `host network`, `cap_add`; `no-new-privileges`,
  `mem_limit` 1g / `pids_limit` 256 на сервис; наружу опубликован только Caddy и только на `127.0.0.1`
  (прокси `lab-ctl` — C1). Проверяется `test_runtime.py`.
- `pids_limit` 256 — это и граница, и ограничение потоков сервера: ClickHouse нужно ~670 потоков при
  дефолтном пуле фоновых задач 512, и на живом прогоне A2 старт падал (`BackgroundSchedulePool:
  Couldn't get 512 threads from global thread pool: Not enough threads` → сигнал 6, контейнер `restarting`).
  Поэтому `clickhouse/config.xml` задаёт `background_schedule_pool_size` 64 (на той же ВМ при том же
  `pids_limit` 256 сервер поднимается и отвечает, потоков 222); контракт стережёт
  `test_runtime.py::…pool_fits_container_pids_limit`.
- Код решения исполняется в контейнерах платформы от их непривилегированных пользователей; пакетов при
  деплое нет — все зависимости внутри образов (`Dockerfile.dbt`, `Dockerfile.loader`, `bi/Dockerfile`),
  `dbt deps`/`npm install` в рантайме не выполняются.
- Данные, state, build outputs — вне git (`state/`); повторный `start`, `restart` и рестарт ВМ данные
  сохраняют (тома `ch-data`, `pg-data`).
- Размер ВМ — 2 vCPU / 8 ГБ (ADR-039): сумма `mem_limit` ≈ 8 ГБ при 8 сервисах (BI — +1g; это лимит,
  не фактическое потребление), потолок — по замерам интеграционного прогона (шаг `vm` стенда пишет пик
  памяти в итоги).

## BI — платформенный сервис визуализации (ADR-014)

BI реализован как **FastAPI + React + TypeScript** в платформенном образе `neral-lab/bi:1`
(`bi/Dockerfile`): подход `demo/web` адаптирован к ClickHouse, но без его PostgreSQL-ядра, карт
(MapLibre), сценариев, витрин и ROMI — ничего предметного из demo не перенесено. Evidence отклонён
как решение владельца о стеке (ADR-014); техническая проверка его пригодности не проводилась —
совместимость с деплоем без установок (ADR-026) не доказана и не опровергнута.

- **Что делает.** Один нейтральный технический пример: страница фронтенда вызывает `GET /api/ping`,
  API выполняет `SELECT 1` к HTTP-интерфейсу ClickHouse от `candidate` и отвечает `200 {"ok": true,
  "value": 1}` либо `503 {"ok": false, "error": "<тип>"}` (база недоступна/отказ — сервис не роняется,
  секретов в ответе нет). `GET /healthz` — готовность процесса для healthcheck. Это **не** решение кейса:
  дашборда, формул и витрин здесь нет и быть не должно (ADR-040).
- **Контракт сборки.** Все зависимости фиксированы: `bi/requirements.txt` (fastapi 0.118.0,
  uvicorn 0.37.0), `bi/frontend/package.json` + `package-lock.json` (React 19.3.0, TypeScript 5.9.3,
  Vite 7.3.6, `@vitejs/plugin-react` 5.2.0). Lockfile — **копия** `demo/web/frontend/package-lock.json`
  (v3, integrity у всех пакетов): сократить его без сети нельзя, integrity выдумывать нельзя, поэтому
  `npm ci` поставит и `maplibre-gl`/`supercluster` — фронтенд BI их не импортирует, в сборку (`dist/`)
  они не попадают. Сборка — `npm ci` + `vite build` (stage `node:22-alpine`) и `pip install` (stage
  `python:3.12-slim`) **только** при сборке образа на ВМ стенда (`recipes/lab.sh`, шаг `build`); при
  деплое и в рантайме установок и сети нет. Контейнер — от `bi` (non-root), `no-new-privileges`,
  лимиты как у остальных сервисов.
- **Публикация.** Только через Caddy по префиксу `/bi/` (`handle_path` снимает префикс; фронтенд
  собран с `base: "/bi/"` и ходит в `/bi/api/…` тем же origin). `Authorization` страницы задания
  (basic-auth) до BI **не передаётся** (`header_up -Authorization`): реквизит доступа кандидата не
  утекает в недоверенный контур. На `:8081` BI нет.
- **Origin.** Внутри одной ВМ задания страница задания и BI живут на одном origin (`:8080`): отдельного
  origin для BI внутри задания не требуется — BI не получает basic-auth страницы и работает только с
  паролем ClickHouse candidate. Граница между заданиями — отдельная ВМ на задание и отдельный порт
  `lab-ctl` на задание (`lab/docs/sandbox.md`, «Сети»), а не разделение путей внутри гостя; этот
  локальный прокси `/bi/` не смешивается с интерфейсами других заданий.
- **Структура `bi/` и поддержка решения (`lab.sh bi-deploy`).** Образ `runtime/bi/Dockerfile` имеет два
  target: `builder` (node 22 + `node_modules` по lockfile, uid 10001, ENTRYPOINT — платформенный
  `build.sh`: `tsc --noEmit` + `vite build` с платформенным конфигом `build/tsconfig.json` +
  `build/vite.config.mjs`, БЕЗ npm; tsconfig копируется в `/work/tsconfig.json` и вызывается
  `tsc -p /work/tsconfig.json` — `include: ["src"]` резолвится относительно каталога tsconfig, а не cwd)
  и `runtime` (python, FastAPI-загрузчик `api.main:app`). Layout тома `bi-solution`: `current/{api,static}` —
  работающий снимок, `previous/` — прошлый, `failed/` — неудачный (диагностика); нет `current/` → нейтральный
  пример. Пока решение не задеплоено — нейтральный пример из образа (статика собрана тем же `build.sh` при сборке образа).
  **Контракт решения** — только разрешённые исходники, платформа выбирает всё остальное:
  - `api/main.py` (+ соседние `*.py`) — ASGI-приложение с атрибутом `app` (FastAPI из `requirements.txt`
    платформы; других зависимостей нет и установить их нельзя). Загрузчик импортирует `/solution/current/api/main.py`
    как модуль `solution_main` (путь по умолчанию `/solution/current/api/main.py` — layout тома ниже);
    `/healthz` (200 без базы) обязан быть — если роута нет, платформа добавляет
    свой. Решение, упавшее на импорте или без `app`, **не подменяется** нейтральной страницей: `/healthz`
    отвечает 503 `{"error": "Solution<Тип>"}` (без текста), контейнер unhealthy → откат.
  - `frontend/index.html`, `frontend/src/**` (`.ts .tsx .css .json .svg .png .jpg .webp .woff .woff2 .txt
    .md`), `frontend/public/**` — собирается offline в `neral-lab/bi-builder:1` (`--network none`,
    `--user 10001:10001`, `--cap-drop ALL`, `no-new-privileges`, 1g/128 pids/1 cpu). Исходники уходят в
    контейнер **tar-потоком через stdin** (хост читает свою копию 0700, uid 10001 распаковывает в
    `/work/src-ro`; bind из state недоступен непривилегированному контейнера); результат —
    `/solution/current/static`, решение отдаёт его само (`BI_STATIC_DIR`, StaticFiles + index).
  - **Не допускаются** (отказ ДО любого docker, прежний результат не тронут): `package.json`, `vite.config.*`,
    `tsconfig*`, `Dockerfile`, `.npmrc`, `.gitignore`, `.env*`, `node_modules`, `__pycache__`, `.git`,
    symlink/fifo/socket, любые файлы вне `api/` и `frontend/`, файлы в `src/` других расширений (в т.ч. `.js`).
  - Команда: `./lab.sh bi-deploy <каталог решения>` (каталог готовит lab-ctl из репозитория задания —
    C1/C3; здесь только путь). Порядок: `flock` на `state/bi/.lock` (одновременные деплои не смешиваются,
    второй ждёт до 60 с) → allowlist-проверка всего дерева (symlink, в т.ч. на каталог и корень, отклоняется
    до ветки каталогов) → копия в `state/bi/releases/<секунды>.<pid>` (0700, одной процедурой с проверкой
    regular/no-symlink до и после `cp`) → подготовка томов → builder → снимок `next/` в томе `bi-solution` (api + static) → `previous←current,
    current←next` (rename в одном томе) → `compose up -d --no-deps --force-recreate bi` → ожидание healthy
    (2 мин). Ошибка builder'а/снимка/переключения — прежний `current` не тронут (код и вывод в журнале);
    новая версия не healthy — откат: есть `previous` → `previous→current` (неудачный → `failed/`), нет
    (первый деплой) → неудачный `current→failed/`, том без `current` → нейтральный пример; затем restart и
    ожидание healthy. В выводе — точный код/статус отката (0 выполнен и healthy / 2 после отката не healthy /
    1 не выполнен), без обещания «восстановлен». Хост ничего из решения не исполняет; секретов в argv нет.
  - Права: фиксированный uid/gid **10001** в обоих образах. Свежие именованные тома `bi-solution` (runtime
    читает `:ro`) и `bi-outputs` (staging builder'а) принадлежат root:root — `bi-deploy` перед сборкой
    выполняет **единственный** root-контейнер деплоя: образ builder'а с `--user 0:0`, `--cap-drop ALL`,
    `no-new-privileges`, БЕЗ решения в монтированиях, только `sh mkdir/chown 10001:10001` корней томов
    (код решения root не исполняет). Источники томов берутся из `docker compose config` (именованные или
    bind `LAB_BI_SOLUTION`/`LAB_BI_OUTPUTS` — те же, что смонтирует runtime). Повторный деплой безопасен;
    `restart`/`up` задеплоенное решение сохраняют.
  - Ограничения: candidate получает среду только fastapi/uvicorn (без драйверов БД, кроме stdlib urllib к
    HTTP ClickHouse); shrink lockfile — только на A2 (не делался); реальная сборка/деплой/браузер проверены
    вживую на A2 в run12 (06.12).
- **Ограничения.** Lockfile несёт лишние пакеты demo (см. выше) — осознанная цена запрета скачиваний;
  на A2 при первом прогоне можно решить, сократить ли его там (с сетью стенда). BI не даёт кандидату
  готовых инструментов визуализации (графиков/конструктора) — это следующий шаг после живой приёмки.

## Локальный прогон (частичная приёмка, #37 блок L1)

Локальный рецепт — [`local-run.md`](local-run.md): уникальный `LAB_COMPOSE_PROJECT`, свободные
loopback-порты `LAB_HTTP_PORT`/`LAB_AIRFLOW_RESERVE_PORT`, state вне git (`LAB_STATE`), уборка
только своего compose project. Он проверяет страницу, ClickHouse `larch_valley`, интерактивный вход
Airflow, BI `SELECT 1` и смену маркера через прямой `bi-deploy`; полный путь Gitea/poller/SSH/VM
локально не воспроизводится и остаётся следующим блоком. Браузер — `local_acceptance.py` в
ограниченном одноразовом контейнере (обычный basic-auth challenge, без пароля в URL).

Роли `local_acceptance.py` разделены по доверию: `prepare-input` (хост) собирает отдельный каталог
browser-input только с кандидатскими реквизитами — его и монтируют в браузерный контейнер, а не
`$LAB_STATE` с платформенными секретами; `check-page` (хост) проверяет 200 под basic-auth, текст
задания и отсутствие платформенных секретов на странице, не исполняя её; `browser` (контейнер) ходит
по странице, ClickHouse, форме входа Airflow и BI, печатая только счётчики/статусы и URL без
query/userinfo/пути: из пути остаётся только известный префикс маршрута, остальное — «иной маршрут».
Образ браузерной приёмки — [`images/Dockerfile.browser`](images/Dockerfile.browser)
(пакет playwright и Chromium ставятся на стадии сборки, в рантайме pip не запускается).
Тесты локальной части — в `test_runtime.py` (`LocalAcceptanceTest`: browser-input без платформенных
секретов, безопасные сообщения, вход Airflow на двойнике страницы — без Playwright; браузерный
прогон — L2).

## Проверки

- Локально (stdlib, без Docker/сети): `cd lab/runtime && python3 -m unittest -v test_runtime` —
  конфигурация compose и ClickHouse, команды `lab.sh` с подменным `docker` (отказ без state,
  предупреждение перед разрушением, секреты вне argv и вывода), BI (образ/lockfile/frontend, API
  с fake HTTP; FastAPI локально не установлен — роутинг проверяется stub-заглушкой, не фреймворком),
  страница задания (корень Caddy отдаёт файл из state, монтирование `LAB_PAGE_DIR:ro`, `init` создаёт
  каталог, `render-page` пишет страницу из синтетического state без платформенных секретов).
- Интеграция на временной ВМ A2 (маркер `cloud`, Docker на ВМ стенда, не у владельца):
  `e2e/tests/lab/b2-runtime/test_b2_runtime.py` — один сценарий: init → start → health → raw по
  manifest → произвольный SQL → рабочая таблица → restart/повторный up → порча raw → `reset-raw`
  без `--yes` (предупреждение) и с `--yes` (raw восстановлен, рабочая таблица сохранена) → dbt debug,
  Airflow за basic-auth (`:8080/airflow/` и `:8081`) → разделение секретов (env контейнера scheduler) →
  секреты вне вывода → destroy. Нет Docker — ошибка, не skip. При любом исходе ДО destroy собирается
  диагностика сервисов (`compose ps -a` с exit-кодами, хвост логов) и дополнительно для ClickHouse —
  состояние контейнера и его файловый error log: `compose ps --all -q clickhouse` в том же project/env
  (`--all` обязателен: без него compose ps не показывает остановленный exited/OOM-контейнер) → `docker
  inspect --format` только по нужным полям: `.State` Status/ExitCode/OOMKilled/Error и RestartCount корня
  ContainerJSON (`{{.RestartCount}}`; поля `.State.RestartCount` не существует, такой шаблон inspect падает)
  — без env и полного inspect → `docker cp <id>:/var/log/clickhouse-server/clickhouse-server.err.log` во временный
  каталог 0700 (работает и для остановленного/restarting контейнера, без exec). Файл читается только как
  недоверенный текст ограниченным хвостом (20 000 байт), не исполняется и не распаковывается, маскируется по
  фактическим секретам state и удаляется после чтения; отказ inspect/cp или отсутствие контейнера видны явно
  и не мешают destroy. Замаскированный текст идёт в журнал теста и в stdout теста: stdout набора pytest стенд
  пишет в собираемый `out/<набор>.log` (журнал и `B2_KEEP_DIR` остаются на удаляемой ВМ), raw state и сырой
  файловый лог не собираются никогда. Затем state и журнал сохраняются в `B2_KEEP_DIR`; отказ cleanup не маскирует
  ошибку теста.
  Порядок cleanup и сбор error log (`e2e/tests/lab/b2-runtime/test_cleanup_local.py`, без Docker, 10 OK;
  fake docker проверяет фактический контракт: `ps --all` для остановленного контейнера и реальный `--format`
  inspect, красные контроли на прежних `ps -q` и `{{.State.RestartCount}}` — на них файловый лог/состояние
  не собираются)
  проверены локально. BI: `/bi/api/ping` и `/bi/` за
  Caddy, env контейнера `bi` без платформенных секретов, BI после restart; `bi-deploy` собственного
  технического решения (не кандидатский код): самостоятельный API с реальным SELECT 1 и маркером 7c — не
  копия загрузчика; отказ package.json без повреждения, offline-сборка,
  API+JS решения видны после deploy и restart (маркер образа из бандла ушёл, имена бандлов изменились — не
  fallback на нейтральный пример); **обязательная** браузерная проверка (chrome-headless-shell закреплённой
  сборки через `e2e/lib/chrome.py`, CDP) — шаг сценария до teardown, не skip и не подмена HTTP. Браузер на ВМ
  стенда готовит рецепт `e2e/stand/a2/recipes/lab.sh` (`build`: `reports/scripts/chrome.sh`, версия + sha256,
  ~110 МБ из сети A2 — на машине владельца запрещено; копия в `runtime/build/`, `KEEP` между кругами;
  `REPORTS_CHROME` отдаётся в `test_env_vars`). Нет браузера — ошибка сценария.
  Запуск (каталог тестов есть
  только в ветке neral-e2e — `--tests` обязателен):
  `cd e2e && stand/a2/stand.sh run --task b2-runtime --repo lab=feature/b2-runtime --tests feature/b2-runtime --regression lab`

## Статус проверок (честно)

- Проверено локально: 109 тестов `test_runtime` (конфиги, команды, секреты, sql-клиент с fake HTTP,
  страница задания `init`/`render-page`;
  права набора `state/dataset` для непривилегированного загрузчика; `bi-deploy`
  с fake docker — allowlist/offline/лимиты/откат; загрузчик решения с fastapi-заглушкой, в том числе на
  фикстуре шага 7c сценария — самостоятельный API, не копия загрузчика; контракт
  `Dockerfile.dbt` — база python:3.12-slim, закреплённые dbt-core/dbt-clickhouse, пользователь без
  двусмысленных `||`/`&&`; порядок bootstrap Airflow migrate→sync-perm→users create и отказ sync-perm
  на fake CLI),
  `lab/gen` — 23 теста без регрессии; `images.py` стенда находит все сторонние образа.
- **Первый живой прогон A2 (neral_platform#9, 04.12)**: стенд создал ВМ, доставил код, поставил Docker — и
  остановился на первом же образе: `FROM ghcr.io/dbt-labs/dbt-core:1.8.4` не существует upstream
  (`not found` в `build.log`). Остальные образы (loader, BI builder/runtime, chrome), pull и все тесты не
  запускались; ВМ удалена самим стендом. Исправление — база `python:3.12-slim` + явные версии — проверено
  только локально (контракт Dockerfile).
- **Второй живой прогон A2 (04.12, `16446b1`)**: `build` (loader, dbt из `python:3.12-slim`, оба target
  BI, chrome-headless-shell 151.0.7922.34), `pull` (6 сторонних образов) и `check` (23 gen + 81 runtime)
  — зелёные. Сценарий упал на первом же `lab.sh start`: compose не дождался `airflow-init`
  (`exit 1`, webserver/scheduler не запущены) — то есть ClickHouse/Postgres/BI/Caddy поднялись и были
  healthy, Airflow — нет. **Причина `exit 1` не установлена**: лог контейнера `airflow-init` в артефакты
  не попал (тест сохранял только вывод `up`), по нему не угадываем. Дефект cleanup подтверждён
  (`shutil.move` до `destroy` → `FileNotFoundError`, destroy не выполнен) — исправлен: диагностика
  (`ps -a` + логи с маскировкой секретов) и destroy идут до переноса state, диагностика печатается
  в stdout теста → собираемый `out/task.log` (в run2 единственный лог остался на ВМ). Регрессия `--regression lab`
  дала код 4: каталога `tests/lab` нет в `main`, следующий запуск — без регрессии.
- **Третий живой прогон A2 (04.12, `9814948`, диагностический)**: build/pull/check снова зелёные, `init` дошёл
  до state, `start` дошёл до `compose up`: bi/caddy/postgres healthy, clickhouse running, `airflow-init`
  — **exit 1**. Диагностика (`compose ps -a` + логи с маскировкой секретов) попала в собираемый `task.log`,
  **причина установлена достоверно по логу контейнера**: `DB: postgresql+psycopg2://airflow:***@postgres/airflow`
  → `Performing upgrade` → `Database migrating done!` → `No user yet created, use flask fab command to do it.`
  → **`User is not a valid role. Valid roles are: [Admin, Public]`**. То есть миграция проходит, а падает
  `airflow users create -r "$AIRFLOW_ROLE"` (`User`): `airflow db migrate` создаёт таблицы FAB, но не роли
  (`create_db` — только Admin/Public), роли Viewer/User/Op в 2.9.3 создаёт `airflow sync-perm`. Тот же дефект
  был причиной exit 1 в run2. Исправление — `airflow sync-perm` между migrate и users create (роль `User`
  сохранена, до Admin не повышается) — **проверено только локально** (порядок и отказ sync-perm на fake CLI,
  по первоисточникам тега 2.9.3); вживую не запускалось.
- **Четвёртый живой прогон A2 (04.12, `86096ef`)**: build/pull/check (23 gen + 84 runtime на ВМ) зелёные;
  `airflow-init` → `exited 0`, роль `User` создана (`sync-perm` работает вживую), webserver/scheduler/caddy/
  bi/postgres healthy, `start` завершён. Сценарий остановился на `health`: **`clickhouse` — `restarting` все
  5 минут**, остальные сервисы в норме. `compose logs` дали только цикл entrypoint (`Skipping initialization`
  → `Merging configuration file` → `Logging errors to /var/log/clickhouse-server/clickhouse-server.err.log`)
  — сервер стартует и падает, а причина пишется в файловый error log **внутри контейнера**, которого прежняя
  диагностика (`ps -a` + `logs`) не читала. **Причина падения ClickHouse не установлена**; гипотезы
  (конфликт `listen_host`/`users.d`/`query_masking_rules`, `from_env`, `mem_limit` 1g) не подтверждены и не
  отброшены. Конфигурация и лимиты памяти ClickHouse по гипотезе **не менялись**. Расширенный сбор
  диагностики (файловый error log + `.State` ExitCode/OOMKilled и RestartCount корня контейнера) проверен только локально
  (fake docker в `test_cleanup_local.py`); вживую он ещё не запускался.
- **Пятый живой прогон A2 (05.12, `05f6e22`, диагностический)**: причина падения ClickHouse из run4
  установлена: дефолтный `background_schedule_pool_size=512` не влезал в `pids_limit: 256`, сервер падал
  при старте с `Couldn't get 512 threads`. Явный пул 64 в `config.xml` **проверен вживую**: сервер
  стартовал в исходном `pids_limit: 256`, шесть сервисов healthy, `start`/`health` прошли. По логам
  подтверждены и устранены ещё два отказа: HTTP 516 (Caddy передавал `Authorization` страницы задания в
  ClickHouse — теперь снимает) и 404 `retail` (запрос метаданных шёл с заголовком базы — теперь без него).
  Сценарий остановился на `reset-raw --yes`: **`PermissionError: /dataset/manifest.json`** — набор создавался
  под `umask 077` (0700/0600), а загрузчик работает от другого непривилегированного uid (`USER loader`
  в `Dockerfile.loader`). Исправление (нормализация прав набора: каталоги 0755, файлы 0644, родитель
  `state` 0700) **проверено только локально** — два адресных теста в `test_runtime.py` (красные на `05f6e22`)
  и полная локальная регрессия; вживую чтение набора другим uid ещё не проверено. Очистка run5 сверилась:
  ВМ удалена, известный ID отдаёт 404, живых ВМ 0. Ограничение процесса: часть диагностических проб шла
  без `pids_limit` — это не проверка штатной изоляции, дальнейшие такие пробы требуют отдельного допуска.
- **Шестой живой прогон A2 (06.12, `35607f5`, единственная B2 ВМ, 27,5 мин)**: `init`/`start`/`health`
  зелёные (6 сервисов healthy), `reset-raw --yes` загрузил raw (seed 42, 49 476 строк) — права набора,
  исправленные в `be54696`, подтверждены живым чтением непривилегированным загрузчиком. Шаги сценария 2–5
  подтверждены вживую: счётчики raw по manifest через Caddy реквизитами `candidate`, `SELECT 1+1`, рабочая
  таблица `work.tech_check` (5 строк), `restart` и повторный `start` её сохраняют, порча raw, `reset-raw`
  без `--yes` (код 2, предупреждение, данные не тронуты) и с `--yes` (raw восстановлен, работа сохранена).
  `dbt debug` — код 0, `Required dependencies: - git [OK found]`, `Connection test: [OK connection ok]`,
  `All checks passed!` (после трёх принятых правок run6: база `default` у загрузчика, строковый JSON UInt64
  в сверке, `git` в образе dbt). Ручные HTTP-проверки той же ВМ: корень Caddy без basic-auth 401, BI
  `/bi/api/ping` 200 `{"ok":true,"value":1}`, страница `/bi/` 200 с `<div id="root">`, JS-ассет 200
  (`text/javascript`), BI на `:8081` не публикуется (404), ping 200 после `restart`/`health`.
  **Не подтверждено и остаётся открытым:** `dbt debug` в сценарии падал на сверке текста (ANSI-цвета и
  `[OK connection ok]` вместо `[OK]`) — сверка исправлена локально (адресный тест
  в `test_cleanup_local.py`, на прежней версии красный), вживую переигран только ручной `dbt debug`;
  **Airflow через Caddy недоступен: `/airflow/login` с basic-auth отдал 404 и на `:8080`, и на `:8081`**
  (без basic-auth — 401, страница защищена). Контракт путей проверен статически: `AIRFLOW_BASE_URL` не
  задаётся ни в `.env.example`, ни в `lab.sh`, поэтому `AIRFLOW__WEBSERVER__BASE_URL` = `http://127.0.0.1:8080`
  без пути; Airflow 2.9.3 при пустом пути держит маршруты в корне (`/login`, `/health`) и на чужих путях
  отдаёт `404 «Apache Airflow is not at this location»`. Значит для `:8081` адрес `/airflow/login` не может
  быть рабочим, а 404 на `:8080` (где Caddy снимает префикс и upstream получает `/login`) этим контрактом не
  объясняется — **причина не установлена**, конфиг по гипотезе не менялся. Точная следующая проба (в
  живом блоке, до любой правки): на ВМ `curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n'` без `-L`
  по `http://127.0.0.1:8080/airflow/login` и `:8081/airflow/login` с basic-auth (виден код и редирект,
  например `/login/`), затем внутри контейнера `docker compose exec -T airflow-webserver airflow config
  get-value webserver base_url` и `curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/login
  http://127.0.0.1:8080/login/ http://127.0.0.1:8080/health`; по ним различаются три варианта:
  рабочий путь — `/login/` с редиректом, Airflow отвечает 404 на всё (тогда 404 не про URL), или запрос до
  Airflow не доходит. Непроверенное автотестом вживую: `bi-deploy`/повторный deploy и **обязательная**
  браузерная проверка (chrome-headless-shell); HTTP-проверка BI браузер не заменяет. Очистка run6
  сверилась независимо: ВМ, диски и адрес удалены, живых ВМ проекта 0 (кроме трёх прежних чужих),
  известный ID — 404; точный биллинг не проверен.
- **Седьмой живой прогон A2 (06.12, `6aac0cc`, блокер BI)**: `init`/`start`/`health` и шаги до BI
  зелёные, **Airflow через Caddy подтверждён**: `/airflow/health` с basic-auth отвечает 200 на `:8080`
  (редирект-причина 404 run6 не перепроверялась отдельной пробой, но прокси работает); `reset-raw`,
  счётчики raw, `sql`, рабочая таблица, `restart`, `dbt debug` — шаги до BI прошли. `bi-deploy`:
  allowlist, offline builder (Vite `built in 2.42s`), переключение снимка — ок, но **новая версия BI не
  стала healthy за 120 с** (контейнер пересоздан, откат сообщил прежний результат healthy). Логи
  неудачной версии потеряны: откат пересоздаёт `bi`, поэтому в артефактах остались только записи
  прежней версии. **Причина установлена по коду и воспроизведена локально, но дефект был в ФИКСТУРЕ
  сценария:** шаг 7c копировал в решение сам платформенный загрузчик с доп. роутом, его `api/main.py`
  на импорте снова зовёт `build_app()` → бесконечный рекурсивный импорт, `RecursionError`,
  приложение-заглушка отдаёт `/healthz` 503 (fake-заглушка: `SolutionRecursionError` → healthcheck не
  проходит). Правка `acaa31e` (маркер импорта в `sys.modules` / реентерабельность `load_solution`)
  ревью НЕ принята и удалена: это лишнее поведение продукта и маскировка рекурсивного загрузчика
  нейтральным приложением ради ошибочного fixture. Вместо неё шаг 7c деплоит самостоятельный минимальный
  API решения (`e2e/tests/lab/b2-runtime/solution_7c_api.py`: реальный SELECT 1 к ClickHouse, маркер
  `/api/deployed` 7c; не копия загрузчика и не бизнес-решение), а адресный тест загрузчика берёт ту же
  фикстуру через общий helper. Поэтому **живое подтверждение bi-deploy ещё предстоит** — успешным он не
  заявляется; вживую исправленная фикстура не деплоилась. **Не проверено:**
  браузерная проверка, финальная проверка секретов после deploy, ресурсы/стоимость (биллинг не
  сверялся). Ограничение процесса: исполнитель превысил лимит сессии и не выполнил обязательные
  cleanup/отчёт; очистку выполнил ведущий штатным down (`delete 0`, ВМ удалена, живых ВМ сессии 0).
- **Девятый живой прогон A2 (06.12, `e20596d`, исправленная фикстура)**: `up` 650 с, `check` 0, набор
  `task=1` (`1 failed, 12 passed in 193 s`), ВМ удалена после круга, API-сверка: ВМ/диски/адреса задачи 0.
  Вживую прошли: `init`/`start`/`health`, raw кандидатскими реквизитами, нейтральный SQL и рабочая
  таблица, `restart`/повторный `up`, `reset-raw` с/без `--yes`, `dbt debug`, **Airflow login UI** через
  Caddy на `:8080`/`:8081` (401 без basic-auth, форма входа и `/airflow/static/*` с ним), разделение
  секретов scheduler/bi, нейтральный BI `/bi/api/ping` + страница + JS assets + restart, allowlist-отказ
  `bi-deploy` без изменения работающего BI. **Новый дефект фикстуры найден вживую:** успешный
  `bi-deploy` (allowlist ok, offline builder, переключение, `bi` healthy) дал **HTTP 404 на `/bi/`**;
  причина в логе `bi-1` (`GET / 404`): самостоятельный API решения отдавал `/api/*` и `/healthz`, но не
  собранный frontend, а загрузчик по контракту не подменяет страницу решения. Фикстура исправлена:
  `solution_7c_api.py` монтирует `/assets` и отдаёт `index.html` из `BI_STATIC_DIR` (`/solution/current/static`),
  адресный тест загрузчика проверяет эти роуты; в сценарий добавлен повторный успешный `bi-deploy` после
  restart (7e). Локально 96 `test_runtime` + 12 `test_cleanup_local` зелёные. **Живое подтверждение
  исправленной страницы/повторного deploy/браузера/секретов после deploy ещё предстоит** (один `create`
  израсходован, ВМ удалена). Браузер и повторный deploy успешными не заявляются.
- **Десятый живой прогон A2 (06.12, run10, вход `19ce9a9`, итог `a58284d`)**: `up` 1083 с (build +
  скачивание chrome 6,5 мин, pull 6 образов 2 мин), круг 1 `task=1` (193 с), круг 2 на той же ВМ `task=1`
  (308 с), `check` 0 в обоих; явный `down` код 0, read-only API-сверка: ВМ/диски/адреса задачи 0. Вживую
  прошли **вся цепочка до входа в браузерный шаг**: raw/SQL/рабочая таблица, `restart`/повторный `up`,
  `reset-raw` с/без `--yes`, `dbt debug`, Airflow UI, нейтральный BI, allowlist-отказ, **успешный
  `bi-deploy` со страницей и JS-assets решения** (404 из run9 не повторился — фикстура работает),
  **`restart` с задеплоенным решением**, **повторный `bi-deploy` (7e)**. Живьём найдены два дефекта
  оснастки проверки (не продукта): шаг 7c искал JS-assets в ответе `/bi/api/ping` вместо HTML страницы
  (переменная `body` перезаписывалась), и браузерный шаг вызывал `chrome.open("about:blank")`, который
  ждёт `dataset.reportReady` страниц отчётов. Исправлено: повторный запрос страницы перед разбором assets
  (5bf6cf6); `chrome.open(..., wait_ready=None)` — без ожидания отчётового контракта, готовность
  React-рендера проверяет сам тест (a58284d). Локально 96 `test_runtime` + 12 `test_cleanup_local`
  зелёные. **Браузерная проверка, шаг 8 (секреты после deploy), замеры пиков в этом круге не
  подтверждены**: круг 2 упал на входе в браузерный шаг, третий круг не разрешён, ВМ удалена по дедлайну.
  B2 по-прежнему не принят: нужен один живой круг с исправлениями `5bf6cf6`+`a58284d` (не менее 20 мин
  до браузерного шага + ~1 мин), где `up` укладывается в 8–10 мин.
- **Одиннадцатый живой прогон A2 (06.12, run11, вход `59debef`)**: один `create` (m1.medium 4/8, TTL 1h,
  простой 20m), `up` дошёл до шага `pull`: `prepare` 81 с, `build` 690 с (собраны `loader`, `dbt`,
  `bi-builder`, `bi`; chrome-headless-shell 151.0.7922.34 скачан), затем `pull` официальных образов
  упёрся в пропускную способность сети A2 (≈0,4 МБ/с: airflow 2 ГБ, затем caddy) и был прерван по
  допуску на 1500 с (код управляющего скрипта 124, стенда 143). ВМ удалена штатным `delete` (код 0),
  независимая read-only API-сверка: ВМ/диски/адреса задачи 0, `floating_used` 0. Круг теста и
  браузерная проверка **не начинались** (по допуску при `up` > 25 мин тест не начинается), критерии #9
  не расширены, B2 не принят. Оценка стоимости (тариф API 9,22 ₽/ч, не биллинг): ВМ жила 24,95 мин
  ≈ 3,9 ₽. Причина — сеть этапа, не конфигурация runtime; для повтора нужен новый согласованный `create`.
- **Двенадцатый живой прогон A2 (06.12, run12, вход `e551d63`)**: одна ВМ `m1.medium` 4/8 (TTL 1h,
  простой 20m), `up` 1660 с: `prepare` 89 с, `build` 555 с (собраны `loader`, `dbt`, `bi-builder`, `bi`;
  chrome-headless-shell 151.0.7922.34), `pull` 936 с (11 сторонних образов; пропускная способность Docker
  Hub проседала до ≈0,5 МБ/с, тогда как общий egress ВМ в той же пробе 46 МБ/с — ограничение отдачи
  Docker Hub, не сети стенда). Единственный круг: `check=0`, `task=0`, **`13 passed in 261.92 s`**
  (сценарий `test_runtime_scenario_on_vm` 261,58 с + 12 локальных cleanup-тестов). Вживую пройден
  **весь сценарий целиком**, включая ранее не подтверждённое: успешный `bi-deploy` со страницей и
  JS-assets решения, `restart` с задеплоенным решением, повторный `bi-deploy` (7e), **обязательная
  браузерная проверка** chrome-headless-shell через CDP (React отрендерил «Подключение работает,
  результат: 1» и «BI Lab — deployed 7c», консоль без ошибок, секретов в URL запросов нет) и шаг 8 —
  секретов в выводе команд нет. До этого прошли raw/SQL/рабочая таблица, `restart`/повторный `up`,
  `reset-raw` с/без `--yes`, `dbt debug`, Airflow UI за basic-auth, разделение секретов, allowlist-отказ.
  Явный `down` код 0; read-only API-сверка: ВМ/диски/адреса задачи 0, `floating_used` 0. Пики ВМ:
  память 2005 МБ из 7943, load1 peak 2,3 / avg 0,5, Docker 29.8.2, compose 5.8.1. Оценка стоимости по
  тарифу API 9,22 ₽/ч за 32,3 мин ≈ 4,9 ₽ (не биллинг провайдера).
- **Остаток после run12 — не проверено/не сделано**: сокращение lockfile demo (разрешено только на A2,
  не делалось); содержимое платформенных образов вживую (пользователь dbt, `dbt --help`) не вызывалось,
  хотя их сборка (шаг `build` = 0) подтверждена; кандидатский offline-frontend — отдельный
  нереализованный блок; биллинг провайдера не сверялся, стоимость — оценка по тарифу. `bi-deploy` на
  реальном Docker (права uid 10001 в именованных томах, `--network none` builder'а, переключение и
  откат) подтверждён в run7, healthy новой версии — в run9, страница/повторный deploy/браузер — в run12.
