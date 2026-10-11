# Развёртывание сервиса отчётов

Схема — та же, что у шлюза (выкатка задачи `infra-deploy` в `neral-gw`, метка `archive/infra-deploy`; спека задачи `reports-service`, R30–R36, с изменениями
задачи `service-contract`): влив PR в ветку `stage` → сборка образа на раннере → `make deploy` → сервис на площадке.
Об инфраструктуре сервис знает только **контракт площадки** — `contract.md` репозитория `neral-devops` (версия
`1.0.0`, принята reports): площадка даёт порт на `127.0.0.1`, каталог данных, домен и вход с TLS, доступ выкатки и
бакет S3; сервис публикует только свой порт и хранит данные только в `DATA_DIR`. Машина, DNS, вход и значения полей —
паспорт площадки (`neral-devops`, `servers/<машина>/README.md`, таблица «Договорённости» в `README.md`).

До шага 6 (`eval`) сервер — стенд для проверок, не для пользователей (решение владельца В1); до резервных копий
документов (бэклог B1) реальные документы пользователям не выдаются.

## 1. Что сервис объявляет площадке

| Что | Значение |
| --- | --- |
| Публичные пути (вход пропускает только их, прочее — `404`) | `/health` `/v1/*` `/widget/*` `/embed/*` `/r/*` `/documents/*` `/static/*` `/author/*` |
| Путь здоровья | `/health` (`200`, в ответе — версия выкаченного тега) |
| Порт источника для других сервисов | нет |
| Принятые поля контракта | все: ядро (вход) и поля выкатки — `DATA_DIR`, `COMPOSE_PROJECT`, `DEPLOY_*`, `S3_*` |

Изменение путей — задача devops до выкатки (контракт, раздел 5).

## 2. Входы выкатки (`make deploy`)

Поля контракта workflow (`.github/workflows/stage-deploy.yml`) отображает на входы `make deploy`; значений площадки по
умолчанию нет — без обязательного входа выкатка останавливается до обращения к машине и называет его.

| Вход | Откуда (поле контракта) | Обязателен |
| --- | --- | --- |
| `REPORTS_URL` | `vars.SERVICE_URL` — внешний адрес, дымовая проверка через вход | да |
| `REPORTS_PORT` | `vars.SERVICE_PORT` — API публикуется на `127.0.0.1:${REPORTS_PORT}` | да |
| `DATA_DIR` | `vars.DATA_DIR` — постоянные данные, конфиг, релизы | да |
| `COMPOSE_PROJECT` | `vars.COMPOSE_PROJECT` — имя проекта compose на машине | да |
| `REPORTS_DOMAIN` | `vars.SERVICE_DOMAIN` — передаётся по контракту, выкатке не нужен (TLS и маршрут — у входа) | нет |
| `DEPLOY_HOST`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS` | `secrets` — доступ выкатки (пользователь `deploy`) | да |
| `S3_ENDPOINT`, `S3_REGION`, `S3_BUCKET_SNAPSHOT`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` | `secrets` — бакет снимков | да |

Секреты самого сервиса (Settings → Secrets → Actions, вносит владелец):

| Секрет | Что |
| --- | --- |
| `PGPASSWORD` | пароль Postgres сервиса; задаётся при первой выкатке, потом не меняется без смены пароля в базе |
| `LLM_API_KEY` | ключ модели — временно напрямую к OpenRouter, пока шлюз отложен (решение владельца В3); у ключа — лимит трат |
| `LLM_BASE_URL`, `LLM_TIMEOUT_S` | необязательные: адрес OpenAI-совместимого входа к моделям (умолчание — OpenRouter) и таймаут вызова; с площадки, где OpenRouter закрыт, — адрес прокси |

Необязательные: `REPORTS_TAG` (в CI — SHA коммита), `DEPLOY_PORT` (22), `DEPLOY_USER` (`deploy`), `MIN_FREE_MB` (1024),
`SNAPSHOT_RETAIN` (10).

## 3. Как идёт выкатка

`deploy/deploy.sh`: `check-host → recover → transfer → migrate → switch → up → smoke → confirm → edge`.

- **check-host** (`deploy/check-host.sh`, на машине): Docker ≥ 29, compose ≥ 5, `DATA_DIR` есть, доступен на запись,
  свободно не меньше `MIN_FREE_MB`. Иначе — «машина не готова» с перечнем, машина не тронута. Отдельного диска, DNS и
  TLS сервис не проверяет — это забота площадки.
- **smoke** (шаг R10 а, на машине, мимо входа): `http://127.0.0.1:${REPORTS_PORT}` — `/health` с версией тега,
  `POST /v1/runs` без ключа — `401`, `/widget/neral-report.js` — `200`. Сбой (как и сбой `up`, например занятый порт) —
  откат на подтверждённый релиз.
- **edge** (шаг R10 б, с раннера, после `confirm`): через `REPORTS_URL` — `/health` с версией тега, `/metrics` — `404`.
  Сбой — выкатка завершается ошибкой «сервис исправен, вход не пропускает» **без отката**: релиз подтверждён, править
  нужно вход (devops).

## 4. Конфиг инсталляций (на сервере, вручную)

Выкатка создаёт каталоги и пустые файлы секретов, но не пишет в них:

```
${DATA_DIR}/config/
  installations/<id>.yaml   конфиг инсталляции (формат — спека reports-service, раздел 3; пример — deploy/config.example)
  packages/<id>/<отчёт>/    пакеты отчётов инсталляции; в конфиге packages_dir: /config/packages/<id>
  sources.env    (0600)     DSN источников: <dsn_env>=postgresql://… — только у worker
  keys.env       (0600)     SHA-256 серверных ключей: <sha256_env>=<hex> — только у API
```

Каталог монтируется в контейнеры только на чтение (`/config`). Источник — по адресу и порту из DSN; источник на той
же машине — по адресу машины в облачной сети и порту, который публикует его проект (контракт, «Сервисы между собой»;
в сети compose других проектов сервис не входит). После правки `sources.env` или `keys.env` —
`dc up -d worker reports` (переменные читаются при старте); конфиги и пакеты читаются на лету. Публикация пакетов
после правки каталога — `make publish` с рабочей машины (`REPORTS_URL=<SERVICE_URL> REPORTS_KEY=<серверный ключ>
make publish`).

## 5. Как устроено на сервере

```
${DATA_DIR}/                  postgres/, prometheus/, alertmanager/, config/
${DATA_DIR}/deploy/
  releases/<тег>/             compose-файлы, конфиги мониторинга, .env (0600) — после записи не меняются
  current -> releases/<тег>   работающий релиз (переключается атомарно)
  confirmed                   тег последнего релиза, прошедшего дымовую проверку на хосте
```

Проект compose — `COMPOSE_PROJECT` из `.env` релиза. Команды руками — из `current`:

```bash
cd "$DATA_DIR/deploy/current"
dc() { docker compose -p "$(sed -n 's/^COMPOSE_PROJECT=//p' .env)" -f compose.yaml -f compose.prod.yaml --env-file .env "$@"; }
dc ps; dc logs --tail=100 reports worker
```

Мониторинг сервиса — Prometheus и Alertmanager проекта: `ReportsDown`, `PostgresDown`, `RunsFailingHigh`,
`RunQueueStuck`. Диск хоста и срок сертификата сервис не мониторит — забота площадки.

## 6. Откат и восстановление

- **Откат на прошлый релиз вручную** (обычно не нужен — выкатка откатывает сама):
  `cd "$DATA_DIR/deploy" && ln -sfn releases/<тег> current.tmp && mv -T current.tmp current && echo <тег> >confirmed`,
  затем `cd current && dc up -d`. Схема базы не откатывается: миграции совместимы с прошлой версией.
- **Восстановление снимка базы** (снимки — `s3://<бакет>/snapshots/<время>-<тег>.dump`, 10 последних; делаются
  только перед миграциями — это не резервная копия документов, см. бэклог B1):
  ```bash
  cd "$DATA_DIR/deploy/current"
  dc run --rm --no-deps -T --user "$(id -u):$(id -g)" -v /tmp:/work rclone copyto "s3:<бакет>/snapshots/<ключ>" /work/s.dump
  dc exec -T postgres pg_restore -U reports -d reports --clean --if-exists --no-owner </tmp/s.dump && rm /tmp/s.dump
  ```
  Локально то же — `make restore SNAPSHOT=snapshots/<ключ>`.
- **Пересоздание машины.** Сохранность `DATA_DIR` — класс из паспорта площадки (на демо-машине данные при
  пересоздании ВМ теряются). Новая машина готовится площадкой; при новом адресе владелец обновляет поля контракта в CI
  (`set-gh-secrets.py` devops), затем — перезапуск последней выкатки `stage`; конфиг инсталляций — по разделу 4.
