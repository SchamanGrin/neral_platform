# Gitea (org `assignments`) — доступы и клиент API

Source of truth по назначению: `lab/docs/architecture.md` (разделы про Gitea) и
`lab/docs/requirements.md` (FR-02, FR-05, FR-06, NFR-03). Задача — neral_platform#12.

- Gitea self-hosted, управление только через REST API. **Webhooks и Actions отключены**,
  входящих webhook от Gitea нет; lab-ctl опрашивает Gitea раз в 30 с.
- Регистрация отключена, локальные аккаунты кандидатов, org `assignments`.
  Кандидат — write только своего приватного repo `assignments/<assignment_id>`.
- Admin-токен Gitea — только на `lab-ctl`, в защищённом окружении процесса, вне git.
- Отдельная постоянная ВМ `gitea` в A2 (паспорт `devops/servers/gitea/README.md`): установка, backup и restore —
  этот каталог (блок 3: `compose.yaml`, `Caddyfile`, `setup.sh`, `backup.sh`, `restore.sh`); облачное применение —
  следующий блок, до него установка **не проверена вживую**.
- **Закреплённая версия для этого клиента — Gitea v28.4.0** (тег go-gitea/gitea, 2026-11-15, не pre-release).
  Все endpoints и правила auth ниже подтверждены чтением исходников этого тега; при смене версии
  их нужно перепроверить. Наличие образа и запуск не проверялись (живой приёмки не было).

## Состав блока

| Файл | Ответственность |
| --- | --- |
| `lab/scripts/gitea_api.py` | единственный клиент admin API Gitea (stdlib `urllib`), CLI `head` / `status` / `set-status` / `create-assignment` / `prepare-deploy` / `revoke` / `assignment-status` |
| `lab/scripts/test_gitea_api.py` | unittest с подменённым транспортом/opener и stateful `FakeGitea`; `socket.create_connection` и `socket.connect` запрещены в каждом тесте |
| `lab/gitea/compose.yaml`, `Caddyfile` | (блок 3) pinned Gitea 28.4.0-rootless + Caddy 2.10.2-alpine; публично только HTTPS 443 (catch-all `https://:443`), Gitea только `127.0.0.1:3000` |
| `lab/gitea/setup.sh`, `lib.sh` | (блок 3) воспроизводимая установка на пустой ВМ `gitea`: docker, самоподписанный сертификат, `app.ini`, `compose up`, bootstrap администратора с intent; `lib.sh` — путь SQLite из реального `app.ini` + mount |
| `lab/gitea/admin-creds.sh`, `rehost.sh` | (блок 3) адресное удаление временных admin-файлов с ВМ (`forget --yes`); явная перенастройка на новый host после restore |
| `lab/gitea/backup.sh`, `restore.sh` | (блок 3) согласованный snapshot (stop → архив → start с trap, неудачный restart = rc 1) и восстановление только на пустой каталог (fail-closed) |
| `lab/gitea/test_setup_backup_restore.py` | (блок 3) stdlib-тесты конфигов, bootstrap и безопасных отказов на реальном bash с фейковым `docker`; socket запрещён |
| `e2e/stand/a2/a2.py` (`gitea-*`) | (блок 3) команды существующего клиента A2: `gitea-infra` / `gitea-create` / `gitea-wait` / `gitea-delete`; поведение `ctl-*` не меняется |
| `e2e/tests/platform/e2e-stand-a2/test_gitea.py` | (блок 3) pytest на фиктивном API: правила группы, идентичность, отказы |

Сессии: блок 1 — base `31a0a99d31d82021005280a8ca2fc2419777eb6b`; блок 2 (create/revoke) —
base `c6657b538ba68b2ae6e625dd935138911217ba28`; ведущий openai-codex/gpt-6.1-sol,
исполнитель zai/glm-5.4:low.

## Что проверено локально, а что нет

**Проверено (fake evidence):** логика клиента — метод, путь, заголовки и payload запросов;
парсинг ответов; явные ошибки при 401/403/404/5xx/redirect/timeout/transport/malformed JSON/schema;
отклонение небезопасных `assignment_id`/`sha`/`state` до запроса; отсутствие токена в stdout/stderr
и в URL. Транспорт подменён, реального Gitea в тестах нет.

**Проверено (fake evidence, блок 2 + круги 1–2):** доказательство владения — только authenticated `/user`
(публичный профиль не считается), неверный пароль/блокировка/чужой id → отказ; state — отказ на каталоге
`0755`, файле `0644`, symlink файла и каталога без чтения цели и без chmod, новое дерево `0700/0600`;
ready-повтор — отказ при удалённом/заменённом/публичном repo, admin, потерянном collaborator; revoked не
оживает после ручного unblock; `create-assignment` — намерение записано до мутаций,
пароль сохранён в state `0600` и не выводится, server IDs сверяются; повтор после `ready` не обращается
к contents и не трогает кандидатские изменения; изменённый локальный шаблон и изменённый файл при частичной
инициализации → `409` без записи; потерянный ответ create пользователя восстанавливается проверкой
пароля, потерянный ответ create repo → `OwnershipError`; совпадающие имена без state → отказ до мутаций;
`revoke` без state / с другим user_id / для admin → отказ до запроса; блокировка
→ удаление PAT через Basic → удаление SSH-ключей, повтор, пагинация, fail-closed при отсутствии/ошибке
Basic, отказ трогать admin/чужого; secret-и не попадают в URL/stdout/stderr; revoke ставит
`prohibit_login`+`active=false` одним PATCH со строгим read-back, `phase=revoking` предшествует каждой мутации,
`revoked` — только после пустых PAT/key списков, частичный отказ → create `409` без мутаций, повтор завершает;
`cookie` в результате — `unverified`, не «заблокирована».

**Не проверено:** отказ redirect реальным обработчиком urllib (в тестах — только статус 3xx от fake-транспорта); совместимость с реальным Gitea REST API (версия API, точные поля ответов
`/branches/{branch}` и `/statuses/{sha}`), TLS с самоподписанным сертификатом, реальный
clone/push/revoke/restore кандидата, период опроса 30 с; **поведение реального Gitea v28.4.0** для
`create-assignment`/`revoke` (все ответы — из fake, совпадение полей ответов с реальным сервером —
только по исходникам); что старая cookie/токен/ключ реально перестают работать после `revoke` —
живая приёмка. Шаблон B3 не интегрирован (не в main); в тестах — синтетический fixture. Тесты не доказывают ничего про 30 с —
это требование к будущему опрос-демону, а не к этому клиенту.

Эти пункты закрываются живой приёмкой в A2 (отдельные блоки #12): Gitea VM + compose,
create-assignment (аккаунт, приватный repo из шаблона), revoke/restore, опрос-демон.
До этой приёмки C2 и ISO-05 не считаются принятыми.

## Блок 3: установка, backup/restore, команды A2 (без облачного применения)

### Установка (`setup.sh`) — круг ревью 1

Запуск — по паспорту `devops/servers/gitea/README.md` (ssh с машины разработки, скрипт аргументом `bash -c "$(cat)"`;
в `/opt/gitea/` заранее лежат `compose.yaml`, `Caddyfile`, `lib.sh`). Вход — только окружение `GITEA_HOST`,
`GITEA_ADMIN_USER`; секретов в argv нет. Порядок:

1. Пакеты ВМ и Docker Engine 27.x из официального репозитория (как на lab-ctl, `apt-mark hold`).
2. Каталоги `/opt/gitea/{data,config,certs,caddy}`; `data`/`config` принадлежат uid 1000 (rootless-образ).
3. Самоподписанный сертификат ECDSA P-256, 10 лет, **SAN = `GITEA_HOST`** (IPv4 → `IP:`, иначе `DNS:`);
   `certs/gitea.key` 600. Тестовый этап: клиенты доверяют через `GITEA_CA_FILE`.
4. `config/app.ini` рендерится **один раз** (600): SQLite `PATH = /var/lib/gitea/data/gitea.db`, `ROOT_URL = https://$GITEA_HOST/`,
   отключены регистрация, Actions, packages, webhooks, git hooks, SSH-сервер, LFS; `REQUIRE_SIGNIN_VIEW`, `INSTALL_LOCK`,
   случайные `SECRET_KEY`/`INTERNAL_TOKEN`, `ENABLE_BASIC_AUTHENTICATION = true` (нужен `revoke` PAT). Повторный
   запуск файл не трогает — потеря ключей = потеря сессий/2FA.
5. `docker compose pull && up -d`, ожидание `/api/healthz` на `127.0.0.1:3000`.
6. **Bootstrap администратора** (см. ниже) — один раз, с намерением до вызова.

**Схема путей (важно для backup/restore).** compose монтирует `./data:/var/lib/gitea` и `./config:/etc/gitea`,
поэтому SQLite на хосте — **`/opt/gitea/data/data/gitea.db`** (`[database] PATH` + mount), repositories —
`data/data/gitea/repositories`, сессии — `data/data/sessions`, `app.ini` — `config/app.ini`. Скрипты не хардкодят
этот путь: `lib.sh::gitea_db_host_path` читает `[database] PATH` из реального `app.ini` и подставляет mount из
реального `compose.yaml`; при изменении mount backup/restore следуют за ним, а не за фиктивной схемой.

**Маршрут Caddy.** `Caddyfile` — site `https://:443` (пустой host = catch-all, подтверждено по `caddyconfig/httpcaddyfile/addresses.go`
Caddy 2.10.2: `https` + порт 443, пустой host), `tls` из `certs/`, `reverse_proxy gitea:3000`. Любой `Host`/IP —
`GITEA_HOST` — попадает на маршрут; фиксированного `gitea.internal` больше нет, нового DNS нет.

### Bootstrap администратора и его границы

```
docker exec gitea gitea --config /etc/gitea/app.ini admin user create --username "$GITEA_ADMIN_USER" \
  --email gitea-admin@localhost --admin --random-password --random-password-length 32 --must-change-password=false \
  --access-token --access-token-name lab-ctl --access-token-scopes all
```

- `--config` — глобальный флаг CLI (`cmd/main.go` v28.4.0: `PrepareSubcommandWithConfig` → `prepareWorkPathAndCustomConf`
  читает `--config`), поэтому `GITEA_APP_INI`/entrypoint не предполагаются.
- Флаги — `cmd/admin_user_create.go` тега v28.4.0 (`--raw` и `--visibility` у команды **нет**). Пароль генерирует Gitea
  (`--random-password`), в argv его нет. stdout (по исходнику `cprintf` → `c.Writer`): `generated random password is '…'`
  и `Access token was successfully created... <token>` — **формат подтверждён чтением исходника, не живым запуском**;
  если реальный вывод отличается, bootstrap даёт STOP (ниже), ничего не ломая.
- **Намерение до вызова:** `/etc/gitea-secrets/.admin-create.intent` пишется до `docker exec`. Успех → `admin-password`,
  `admin-token` (root 600), **постоянный несекретный маркер `bootstrap.done` (`user=<login>`)** и intent снят; CLI-ошибка
  или неожиданный stdout → intent сохранён, файлов нет.
- **Состояния при повторном `setup.sh`** (все — без второго `admin user create`):
  - маркер есть → **только read-only сверка** `gitea admin user list --admin` (таблица, выровненная пробелами, — реальный
    формат v28.4.0, снят на живой ВМ в блоке 9; прежнее «tab-separated» по исходнику было ошибкой):
    admin есть — OK (напоминает, если временные секреты ещё на ВМ); маркер другого пользователя / админа нет в БД
    (восстановлена чужая БД) / list не удался → STOP, операторский adopt — не create;
  - intent есть → STOP (сверка вручную, intent снимает оператор);
  - секреты есть, маркера нет (прерван между записью секретов и маркером) → STOP «неполное состояние»;
  - маркера и intent нет, а admin в БД уже есть (восстановленная БД / ручное) → STOP «adopt», без create;
  - list не удался без маркера → STOP (нельзя доказать отсутствие администратора).
  `admin-creds.sh forget --yes` удаляет **только** `admin-password`/`admin-token`; маркер и intent не трогает — поэтому
  последовательность bootstrap → forget → setup никогда не создаёт второго администратора (тест). Автоповтора нет.
- **Секреты на ВМ — временные.** `setup.sh` их не печатает. Перенос на lab-ctl — защищённым способом (scp по ключу, 600,
  `LAB_CTL_GITEA_TOKEN_FILE`), затем владелец удаляет временную копию: `admin-creds.sh status` / `admin-creds.sh forget --yes`.
- `GITEA_CA_FILE` на lab-ctl — открытая часть `certs/gitea.crt`.

### Backup и restore

```sh
# на ВМ gitea (root/sudo)
lab/gitea/backup.sh [имя]                 # -> /srv/gitea-backup/<имя>.tar.gz (600; каталог 700); stdout — путь ТОЛЬКО при успехе
lab/gitea/restore.sh /srv/gitea-backup/<имя>.tar.gz --yes    # только на пустой /opt/gitea
lab/gitea/rehost.sh <новый host> --yes                       # после restore на ВМ с другим адресом
```

Backup: `docker compose ps` (**ошибка ps — fail-closed: отказ до stop и tar**, состояние контейнеров неизвестно) →
если gitea работала, потребность восстановления фиксируется **до** stop → `compose stop gitea caddy` (ошибка stop,
включая частичный stop → tar не создаётся, `compose up -d` обязателен, rc 1) → подтверждение ps, что оба сервиса не
running (иначе отказ без tar) → `PRAGMA quick_check` SQLite по пути из `app.ini`+compose (readonly) → `tar data config certs`
→ `compose up` в `trap`. При ошибке после stop контейнеры поднимаются обратно; **неудачный restart или healthz → rc 1 и
отчёт, путь к архиву в stdout не публикуется**; неполный tmp-архив (только известный `$tmp`) удаляется, готовый архив
сохраняется. Неудачный backup не оставляет архива/«теневого» успеха — повтор создаёт новый независимый архив.
Существующий архив не перезаписывается (имя `[A-Za-z0-9._-]`, без пути, без `..`), архивы не удаляются, содержимое не логируется.

Restore — только на пустой `$GITEA_HOME` (нет `data`/`config`/`certs`/`caddy`; `$GITEA_HOME` и его путь — не symlink;
`compose.yaml`, `Caddyfile`, `lib.sh` на месте) и с явным `--yes`. Отказ до действий: архив не regular file / symlink в его
пути; `docker ps` недоступен или ошибся (**fail-closed**: нельзя доказать, что контейнеры не запущены) либо контейнеры
`gitea`/`gitea-caddy` запущены; tar не смог перечислить архив (ошибка `tzf`/`tzvf` — отказ, а не «запрещённых типов нет»);
в архиве есть что-либо кроме regular files/directories (symlink, hardlink, спецфайл),
путь с `..`/absolute, посторонние записи верхнего уровня; нет `config/app.ini`, `certs/gitea.*`, SQLite по пути из `app.ini`
архива + mount целевого `compose.yaml`; `quick_check` ≠ ok. Состав проверяется **по файлам перечисления** (`list` — пути,
`vlist` — типы), без `… | grep -q` в pipe под `pipefail`: при многих запрещённых/посторонних записях ранний выход grep давал
SIGPIPE upstream и проверка молча пропускалась — дефект блока 10, регрессия `test_refuses_bad_type_in_large_archive_before_extract`.
Распаковка во временный каталог → проверка → перенос → `compose up`
→ healthz. **Архив не удаляется.** `caddy_data` в backup не входит — не нужно.

**Что восстанавливается, а что нет.** БД (hashes паролей, PAT, в т.ч. токен lab-ctl), repositories, сессии, `app.ini`
(ключи шифрования), сертификат. **Plaintext admin-пароля не восстанавливается и не хранится в архиве/`app.ini** — его там
нет; он есть только на lab-ctl (вне git) и хранится отдельно от backup. `admin-password`/`admin-token` — временные
файлы bootstrap, в архив не входят.

**Restore на ВМ с другим адресом.** `ROOT_URL`/`DOMAIN`/SAN в архиве — старый host. Явная перенастройка:
`rehost.sh <новый host> --yes` (gitea должна работать; иначе отказ до изменений). Порядок: новые cert/key — во временных
файлах `certs/.rehost-*` (600) с проверкой `openssl x509`/`pkey`; новый `app.ini` — во временном с правкой ровно `DOMAIN`
и `ROOT_URL` и сверкой (`SECRET_KEY` и остальное не меняются); только после успеха — `compose stop gitea`, замена файлов
(rename), **явный `compose up -d --force-recreate gitea`** (`up -d` без recreate не перезапускает работающий контейнер —
он продолжил бы со старым `DOMAIN`/`ROOT_URL`), ожидание `healthz`, `compose restart caddy` (новые cert/key bind-mount),
проверка `https://<host>/api/healthz` с новым CA. При любой неудаче до замены **старые cert/key/app.ini сохранены, gitea
не тронута**; после замены при неудачном старте — данные целы, требуется `docker compose up -d`. Проверка HTTPS с самой ВМ
к своему публичному адресу может не сработать (hairpin NAT) — даёт rc 1 с предупреждением после применения конфигурации.
Затем на lab-ctl обновить `GITEA_URL`/`GITEA_CA_FILE`. Ничего из секретов не печатается. Операторская процедура, не auto deploy.

### Команды A2 (`e2e/stand/a2/a2.py gitea-*`)

По образцу `ctl-*`, тот же API, без нового оркестратора; поведение `ctl-*` и `lab-ctl` не меняется (общая `ensure_group`,
`test_ctl.py` зелёный). Подробности — паспорт `devops/servers/gitea/README.md`.

| Команда | Что делает |
| --- | --- |
| `gitea-infra` | группа `gitea`: найти/создать; ingress ровно `tcp 22 <GITEA_SSH_FROM>` (**только IPv4 /32**, иначе отказ до API) и `tcp 443 0.0.0.0/0`; лишние входящие снимаются. **Принадлежность — только по описанию-маркеру `neral-gitea: …`:** группа `gitea` без маркера — чужая (STOP до мутаций, не правится); несколько таких групп — STOP (неоднозначно) |
| `gitea-create <state>` | заказать ВМ `gitea` (имя фиксировано, без `e2e-`): `m1.2small`, SSD 40, сеть `e2e-net`, группа `gitea`, ключ `GITEA_SSH_KEY` (по умолчанию тестовый `neral-e2e-test-vm`), комментарий `neral-gitea: постоянная ВМ Gitea, без срока`. **Намерение `<state>/gitea-create.intent` пишется до `POST`, `state/id` — сразу после ответа, intent снимается после `PATCH`.** Повтор с тем же state без id (потерянный ответ/неизвестный результат) — отказ без единого запроса; intent снимает только оператор после сверки через `status`. Существующая ВМ `gitea` или `state/id` — отказ до создания |
| `gitea-wait <state> <timeout_s>` | как `ctl-wait`: active/on + публичный адрес в `state/ip` |
| `gitea-delete <state>` | только по `state/id` + имя `gitea` + комментарий принадлежности; без state / чужая / не найдена — отказ, ничего не удаляется |

`stand.sh reap` удаляет только `e2e-…` и безымянные — `gitea` (как `lab-ctl`) не трогает.

### Что проверено в блоке 3, а что нет

**Проверено (fake evidence, круги 1–2):** на реальном bash с фейковым `docker`/`curl`/`sqlite3`/`openssl`: compose/Caddy — pinned
образы, Gitea только `127.0.0.1:3000`, публично только 443, маршрут — site `https://:443` без host (парсинг site blocks);
`lib.sh` выводит `data/data/gitea.db` из **реального** `app.ini` + **реального** `compose.yaml`, следует за mount, чужой путь → rc 1;
`app.ini` — hardening, случайные секреты, 600; **bootstrap** — `--config` в argv, intent до `docker exec`, секреты 600 и не в
выводе, intent снят, постоянный маркер `bootstrap.done`; CLI-ошибка/неожиданный stdout → intent сохранён, повтор → STOP без
вызова; **последовательность bootstrap → forget → setup: ни одного второго `admin user create`, только read-only list**; маркер
без админа в БД / другой пользователь / list не удался / секреты без маркера / admin без маркера (restored DB) → STOP/adopt без
create; `admin-creds.sh forget` — только с --yes, ровно два файла, маркер и intent не трогает; **backup** — ошибка `ps` →
отказ до stop/tar; **частичный stop → нет tar, `up -d` обязателен, rc 1, stdout пуст**; stop «ok», но сервис running → нет tar,
восстановление; неудачный restart → rc 1, архив сохранён; неудачный backup не оставляет архива, повтор — новый архив; **rehost**
— требует работающую gitea и --yes; gitea остановлена **после** успешной подготовки, **явный `up -d --force-recreate gitea`**,
ожидание health, `restart caddy`, HTTPS-проверка после readiness; **неудача выпуска сертификата / сверки app.ini → старые
cert/key/app.ini сохранены, gitea не тронута**; правится только `DOMAIN`/`ROOT_URL` (остальное побайтно равено), временные
файлы убраны; restore — отказ без `--yes`, на непустой/symlink home, **`docker ps` ошибка → fail-closed**, запущенные
контейнеры, чужой архив, SQLite не по пути из `app.ini`, symlink/hardlink/посторонний верхний уровень; успешный restore сохраняет
архив, ключ 600, data 700. A2 fake: группа `gitea` — ровно 22/32 + 443, CIDR ≠ /32 — отказ до API, повтор только чтение,
широкие/лишние правила снимаются, `e2e-ssh`/`lab-ctl` не трогаются, `ctl-*` через общий helper — правила прежние; чужая
одноимённая группа без маркера и дубликаты → STOP до мутаций; `gitea-create` — тело запроса, intent до `POST`, `state/id` до
`PATCH`, потерянный ответ → intent сохранён, второй вызов — ни одного обращения к API; `gitea-delete` — идентичность; `reap`
не трогает `gitea`.

**Смоделировано по официальным исходникам (read-only, без запуска):** `gitea admin user create` — флаги и stdout
(`cmd/admin_user_create.go`, `cmd/helper.go` `cprintf` → `c.Writer`, v28.4.0; stdout и пароль/токен подтверждены на живой ВМ — блок 9);
`admin user list --admin` — **по исходнику предполагался tab-separated, живая ВМ (блок 9) дала таблицу с пробелами** — парсер
исправлен; глобальный `--config` (`cmd/main.go`);
ключи `app.ini` (`app.example.ini`, `modules/setting/*.go`); rootless `Dockerfile.rootless` (`USER 1000`,
`GITEA_APP_INI=/etc/gitea/app.ini`); Caddy 2.10.2 — `:443`/`https://:443` catch-all (`caddyconfig/httpcaddyfile/addresses.go`,
`modules/caddyhttp/autohttps.go`); наличие тегов `gitea/gitea:28.4.0-rootless`, `caddy:2.10.2-alpine` на Docker Hub.

**Проверено на живой ВМ (блок 9, `acceptance.md`):** `setup.sh` с нуля (apt/docker 27.x, `compose pull`, rootless, healthz),
stdout `admin user create`/`admin user list`, `docker exec gitea gitea --config …`, повторный `setup.sh` без второго admin,
маршрутизация Caddy `https://:443`, TLS `--cacert` + SAN. **Проверено на постоянной ВМ (блок 11–17, `acceptance.md`):** установка с
закреплённой версией 28.4.0, внешний HTTPS по CA, кандидаты (clone/push/deny/head/status/revoke), **реальный `backup.sh`** (блок 17:
согласованная остановка → архив → подтверждённый restart, исходные данные не изменены).
**Не проверено:** **restore/rehost на отдельной пустой ВМ живьём** (блок 17: оба create временной ВМ завершились `failed` на стороне
платформы A2, критерий NFR-07 остаётся открытым); отзыв web-cookie (блоки 14–16). pytest
локально не установлен — `test_gitea.py`/`test_ctl.py` прогнаны одноразовым mini-раннером (monkeypatch/tmp_path/raises).

Всё это закрывается облачной приёмкой в A2 (следующий блок #12). До этой приёмки C2 и ISO-05 не считаются принятыми.

### Блок 4: живая проверка на временной A2 VM — остановлена до create

**Статус: blocked до решения владельца, ВМ не создавалась, расходы 0.** Внутри ВМ стенд назначает только `shutdown -P +N`
(выключение — диск и адрес продолжают тариф); `a2.py delete` выполняется лишь из `cleanup()` живого процесса `stand.sh`;
`a2.py reap` удаляет `e2e-*` по TTL/пульсу, но вызывается только в начале следующего `stand.sh run/up` — внешнего таймера,
удаляющего ВМ без участия модели/человека, в стенде нет (`lab-reaper.timer` на lab-ctl — пустая заготовка для YC Sandbox).
По правилу «shutdown ≠ deletion» create временной VM не выполнялся. Read-only сверка через `a2.py status` на момент блока:
ВМ `gitea` и любых `e2e-*` задачи c2 в проекте нет. pytest `test_gitea.py`/`test_ctl.py` на A2 в блоке не выполнялся.

До create исправлен дефект `rehost.sh`: trap cleanup ссылался на `new_ini` до его присвоения — при неудаче `openssl req`
скрипт завершался rc 1 с `unbound variable` (set -u) и **оставлял временные `certs/.rehost-*.crt/.key`**. Теперь `new_ini`
инициализирован пустым до trap, в trap — `${new_ini:+…}`; регрессия `test_rehost_cert_failure_keeps_old_cert_key_and_ini`
дополнена проверкой отсутствия `unbound variable` и временных файлов (красная на старом коде).

Следующий шаг — отдельный узкий блок: адресный одноразовый guardian для конкретной временной VM (не общий `reap`, без переноса
ключа A2 на lab-ctl) либо явно принятое владельцем исключение. До этого живая проверка не начинается.

#### Блок 4, продолжение (исключение владельца принято) — failed на `ready`, установка не начата

Владелец принял риск остатка без внешнего guardian. Две попытки `stand.sh up --task c2-gitea --repo lab=feature/c2-gitea
--tests main --task-tests tests/platform/e2e-stand-a2 --ttl 30m --idle 30m --flavor m1.2small` (run `20261204-111626`, `20261204-112700`):
обе завершились `ready end 2` — **`ssh к ВМ не открылся за 600 с`** после `active/on`. До кода/pytest/setup дело не дошло. Обе VM удалены
штатным cleanup стенда (`внешний адрес освобождён`, `удалена`, `delete end 0`). Независимая API-сверка после: `e2e-*` — 0, тома проекта —
ровно по числу постоянных ВМ (`in-use`), `floating_ips used 0`; остатков 0. Стоимость по тарифу API (5,38 ₽/ч, две ВМ по ≈10,1 мин):
**≈1,8 ₽** (оценка, не списания). Причина SSH timeout **не установлена**: правило `e2e-ssh` ingress tcp 22 от всех на месте, но это
не доказывает доступность сети/образа; расширять SG/третьим create не разрешено. Read-only диагностика SSH/guest readiness —
отдельным заданием; живая проверка setup/bootstrap/TLS/backup/restore остаётся **не проверенной**.

#### Блок 5: read-only диагностика — причина не доказана, остатки 0

Без create: сеть e2e-net/роутер/floating IP, образ, пользователь и ssh-ключ стенда совпадают с работающей `lab-ctl`
(та же сеть) — ошибок выбора параметров не найдено, но поведение сети/образа на неудачных VM этим не проверено; гипотеза «у `e2e-ssh` нет egress» снята (группа `default` ставится всегда и несёт
egress any). Тип SSH-отказа не зафиксирован (stderr ssh в `/dev/null`); IDs удалённых ВМ локально не сохранены, истории в
API нет — остатки подтверждены косвенно (нет ВМ по именам, нет detached томов, floating used 0). Отчёт и следующий
минимальный эксперимент (один create с `ssh -vvv`/`firewall`/`console-log`) — `acceptance.md`. Расходы блока 0 ₽.

#### Блок 6: одна диагностическая временная VM — SSH не открылся, отказ до SSH-banner

Один create штатным `a2.py` (m1.2small, ttl 20 мин) с bounded-сценарием вне git: `firewall`/`interfaces`/`external-ips`,
16 `ssh -vvv`-probe за 600 с, console-log через 60/180 с, `finally` — штатное удаление и API-сверка по ID (остатки 0).
Подтверждено: на порту `default` (egress any) + `e2e-ssh`, floating привязан, в госте DHCP/маршрут, `ssh.service` started,
cloud-init завершён, `authorized_keys` — тот же ключ, egress работает; все 16 probe — **TCP-соединение установлено,
remote banner не получен** (1 closed, 15 banner-timeout), до auth не дошло. Причина **не доказана**: отказ локализован
между TCP-connect на публичный адрес:22 и SSH-banner гостя; гипотеза (г) floating/DNAT остаётся гипотезой. Четвёртый
create не выполнять — пересмотр подхода с владельцем. Оценка ≈1,0 ₽ (сумма ≈2,8 ₽). Подробности — `acceptance.md`.

#### Блок 7: SSH к временной VM открыт — исправление IP подтверждено, прогон не начат (дефект оснастки)

Один create после сообщения владельца: `active/on` за 21 с, **ssh-ok через ~25 с** (в блоках 4/6 banner не получен за 600 с). bounded-сценарий
упал на первом шаге: в защищённом сценарии было удалено определение `stage()`, затем `apt update failed` (причина не диагностирована; вероятная —
`apt-get` запущен до конца cloud-init, который `stand.sh ready` обычно ждёт; в сценарий добавлен bounded wait cloud-init/locks). VM удалена штатно,
API-сверка: остатки 0, оценка ≈0,1 ₽ (сумма ≈2,9 ₽). Второй create не выполнялся (решение supervisor). pytest/setup/TLS/API/backup/restore —
не проверены. Подробности — `acceptance.md`.

## Запуск

Переменные окружения (значения — только в защищённом окружении lab-ctl, не в командной строке
и не в git):

| Переменная | Назначение |
| --- | --- |
| `GITEA_URL` | только `https://<host>[:<port>]` (порт 1–65535); path (кроме `/`), userinfo, query, fragment и malformed URL отклоняются до запроса |
| `GITEA_ADMIN_TOKEN` | admin-токен; уходит только в header `Authorization: token …` |
| `GITEA_CA_FILE` | необязательно: PEM-файл CA для самоподписанного TLS тестового этапа |
| `GITEA_STATE_DIR` | абсолютный путь каталога защищённого state назначений, вне git. Файлы `<assignment_id>.json` `0600`, атомарная замена. Хранит реквизиты кандидата и доказательство владения; значения не печатаются. Существующий каталог должен быть `0700`, принадлежать текущему пользователю и не быть symlink — иначе отказ, права чужого каталога **не меняются**; недостающие уровни создаются с `0700` (как `secure_state_dir` в `e2e/stand/yc`) |
| `GITEA_ADMIN_USERNAME` / `GITEA_ADMIN_PASSWORD` | логин/пароль **существующего** администратора Gitea; нужны только `revoke` для удаления personal access tokens (`/users/{u}/tokens` принимает только Basic auth). Задаются вместе, только из защищённого окружения lab-ctl. Без них `revoke` блокирует аккаунт и завершается с ошибкой «revoke is incomplete» (rc 1), полный успех не сообщается |

Тесты (без сети — socket.connect/create_connection замоканы на падение, артефактов и секретов):

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -W error::ResourceWarning -m unittest discover -s lab/scripts -p 'test_gitea_api.py' -v
PYTHONDONTWRITEBYTECODE=1 python3 -W error::ResourceWarning -m unittest discover -s lab/gitea -p 'test_*.py' -v   # блок 3
python3 -B lab/scripts/gitea_api.py --help
```

CLI (из корня репозитория; переменные уже заданы окружением):

```sh
python3 -B lab/scripts/gitea_api.py head <assignment_id>                 # SHA main
python3 -B lab/scripts/gitea_api.py status <assignment_id>               # доступность repo
python3 -B lab/scripts/gitea_api.py set-status <assignment_id> <sha> <state> <text>
python3 -B lab/scripts/gitea_api.py create-assignment <assignment_id> --template-dir <dir> --entry-url https://<assignment-host>:<port>
python3 -B lab/scripts/gitea_api.py revoke <assignment_id>
python3 -B lab/scripts/gitea_api.py assignment-status <assignment_id>
```

`--template-dir` — доверенный локальный каталог (в будущем — распакованный на точном ref шаблон B3,
в тестах — синтетический fixture). Каталог только читается в память: `.git` и symlink пропускаются,
ничего не исполняется и не импортируется; лимиты — 1 МиБ на файл, 20 МиБ и 2000 файлов на шаблон.

`--entry-url` — явный HTTPS origin существующего входа задания, без credentials, path, query и
fragment. Он не выводится из IP/inventory. До записи template intention клиент формирует
несекретный `assignment-context.json` с URL задания и `/candidate-credentials.json`; его digest
фиксируется вместе с шаблоном. При повторе нужны тот же шаблон и URL. Изменение URL/шаблона
отклоняется, готовые репозитории и сохранённые digests не мигрируют. Без параметра доставка
остаётся прежней: контекст шаблона пуст, bootstrap требует явный `--entry-url`. Эта команда не
создаёт HTTPS-вход и не разворачивает ВМ: runtime должен быть установлен и страница отдельно
собрана штатным `lab.sh render-page` (или dispatcher после deploy).

### Защищённый state назначения и реквизиты кандидата

Реквизиты кандидата (login `cand-<id>` и пароль) **сохраняются** в `GITEA_STATE_DIR/<assignment_id>.json`
и выдаются кандидату штатной защищённой выдачей lab-ctl — CLI их не печатает, в argv и выводе их нет.
Файл содержит: `phase` (`planned` → `ready` → `revoking` → `revoked`; `revoking` — начатый, но не завершённый отзыв), `password`, `template` (sha256 каждого файла
исходного шаблона), `user_id`, `repo_id`.

Порядок `create-assignment`:
1. **До любых мутаций** — запись `planned`: запланированный случайный пароль и sha256 исходного шаблона.
2. Сверка существующих объектов ДО мутаций. Совпадение имени `cand-*`/`assignments/*` **не доказывает владение**:
   - пользователь существует, а `user_id` в state нет (типично после потерянного ответа `POST /admin/users`) —
     единственная проверка: **authenticated** `GET /api/v1/user` (`reqToken`, v28.4.0) с Basic login/password
     кандидата возвращает этого же пользователя (`login` и `id` совпадают с профилем). Публичный профиль
     `/users/{u}` читается анонимно и доказательством **не является**. Принял — сохраняем его `id` и продолжаем;
     иначе (чужой аккаунт, неверный пароль, блокировка, 2FA, любая ошибка) — `OwnershipError`, STOP без мутаций;
   - repo существует, а `repo_id` в state нет — `OwnershipError` (неоднозначный create после потерянного
     ответа `POST /orgs/.../repos`): STOP для ручного разбора, без присвоения и удаления;
   - admin-аккаунт или публичный/чужой пользователь — отказ.
3. Создание (org → пользователь → приватный repo с `auto_init:false` — первый коммит contents API создаёт `main`).
   Server `id` сохраняются в state сразу после ответа; повторно они сверяются с ответом.
4. Доставка шаблона — только пока `phase != ready`. Уже существующий файл возобновляется только при точном
   совпадении с исходным шаблоном (по sha256 из state); изменён кем-то — `409`, STOP без записи.
5. Write-доступ, `phase = ready`.

**Повтор завершённого (`ready`) create — read-only:** сверяются пользователь (тот же `id`, не admin,
не blocked), repo (тот же `id`, owner `assignments`, private) и collaborator write; любое несовпадение
(repo удалён/заменён/стал публичным, аккаунт стал admin, доступ потерян) — STOP без единого запроса на
мутацию. Шаблон не доставляется заново — ни GET, ни PUT/POST contents, кандидатская работа не затрагивается.
**`phase = revoked` необратим этим клиентом**: даже если администратор вручную снял `prohibit_login`,
create возвращает `409` без запросов; `planned`-назначение с обнаруженным `prohibit_login` помечается `revoked`. Изменённый локальный
шаблон после планирования — `409` без записи (намерение не переписывается). Пароль существующего
кандидата повторным create **не меняется**. `create-assignment` для revoked — `409`.

`revoke` требует доказательства владения: state есть, `user_id` совпадает с сервером, пользователь не admin.
Иначе `OwnershipError` до единого запроса — чужой `cand-*` не блокируется и его PAT/ключи не удаляются.

## Контракт операций

Все команды печатают JSON в stdout. При любой ошибке — код выхода 1, одна строка `error: …` в stderr.

| Операция | REST | stdout | ошибки |
| --- | --- | --- | --- |
| `head` | `GET /api/v1/repos/assignments/<id>/branches/main` | `{"assignment","branch","sha"}` | 404 — repo или ветка нет; schema — нет `commit.id` |
| `status` | `GET /api/v1/repos/assignments/<id>` | `{"available","full_name","private"}` | repo нет → `{"available": false, "full_name": null, "private": null}` с кодом 0; 401/403 — ошибка |
| `set-status` | `POST /api/v1/repos/assignments/<id>/statuses/<sha>` | `{"id","state"}` | 404 — repo или commit нет; schema — нет `id` |

`status` наружу отдаёт только признак доступности и имя repo; остальные поля ответа Gitea
(clone URL, внутренние ссылки) не печатает.

`set-status` payload: `{"state", "target_url", "description", "context": "lab/deploy"}`.
`state` ∈ `pending | success | error | failure` (статусы деплоя lab-ctl), `description` ≤ 255 символов.
Gitea хранит **историю** статусов коммита: каждый `set-status` добавляет новую запись,
итоговый статус коммита — последний по `context`. Поэтому повтор с тем же state безопасен
и не меняет видимый результат; более ранний статус после позднего (например, `pending` после
`success`) откатит видимый статус — вызывающий код обязан посылать статусы по порядку.
Клиент не ретраит запросы: при таймауте `POST` состояние на стороне Gitea неизвестно,
вызывающий повторяет вызов только по своему решению.

## Контракт create-assignment / revoke (Gitea v28.4.0)

Подтверждено по исходникам тега `v28.4.0` (raw.githubusercontent.com/go-gitea/gitea/v28.4.0/…):

| Шаг | Endpoint | Источник |
| --- | --- | --- |
| org | `GET/POST /api/v1/orgs[/{org}]`, visibility `private` | `routers/api/v1/api.go` (`/orgs`), `routers/api/v1/org/org.go` `Create` |
| кандидат | `POST /api/v1/admin/users` (`username`, `email`, `password`, `admin:false`, `visibility:private`, `must_change_password:false`) | `routers/api/v1/admin/user.go` `CreateUser` |
| приватный repo | `POST /api/v1/orgs/assignments/repos` (`private:true`, `auto_init:false`, `default_branch:main`; пустой repo — `services/repository/files/update.go` разрешает отсутствующую ветку при `repo.IsEmpty`) | `routers/api/v1/org/org.go`, `modules/structs/repo.go` `CreateRepoOption` |
| шаблон → main | `GET/POST/PUT /api/v1/repos/assignments/<id>/contents/<path>` (base64, `sha` при update) | `routers/api/v1/repo/file.go` `CreateFile`/`UpdateFile` |
| write только свой repo | `PUT /repos/assignments/<id>/collaborators/<user>` (`{"permission":"write"}`) + подтверждение `GET …/permission` | `routers/api/v1/repo/collaborators.go` `AddOrUpdateCollaborator` |
| дезактивация | `PATCH /api/v1/admin/users/<u>` `{"prohibit_login": true, "active": false}` (одним запросом) + подтверждение `GET /api/v1/users/<u>`: оба флага строгими bool | `modules/structs/admin_user.go` `EditUserOption` (`Active *bool json:"active"`, `ProhibitLogin`), `admin/user.go` `EditUser` (`IsActive: optional.FromPtr(form.Active)`), `modules/structs/user.go` `User.IsActive json:"active"`, `routers/common/auth.go` `CheckSignedInUser` |
| PAT | `GET /api/v1/users/<u>/tokens?page=&limit=` → `DELETE /api/v1/users/<u>/tokens/{id}` — **только Basic admin** | `api.go` (`reqSelfOrAdmin(), reqBasicOrRevProxyAuth()`), `user/app.go` `DeleteAccessToken` |
| read-only deploy PAT | `POST /api/v1/users/<u>/tokens` (Basic admin, `{"name","scopes":["read:repository"]}`; значение — `sha1` только в ответе создания) | тот же маршрут `reqSelfOrAdmin` + Basic, что у списка/удаления PAT; создание с `scopes` — живой вызов C2 с `write:repository` (блок 10), `read:repository` — тот же контракт (`lab/gitea/acceptance.md`) |
| SSH-ключи | `GET /api/v1/users/<u>/keys` → `DELETE /api/v1/admin/users/<u>/keys/{id}` (admin token) | `admin/user.go` `DeleteUserPublicKey` |

Имена устойчивые: пользователь `cand-<assignment_id>` (при длине > 40 — `cand-<sha256[:35]>`),
repo `assignments/<assignment_id>`. Но имя — **не доказательство владения**: доказательство —
запись в защищённом state (см. ниже). Списки токенов/ключей пагинируются (`page`/`limit=50`).

### Что такое «revoke» и чем он не является

- **Отзыв web cookie-сессии пока НЕ доказан (критерий C2 не выполнен, #12 блоки 14–15).** Живая проверка
  блока 14 (Gitea v28.4.0): после `prohibit_login` по старой cookie web открывает `/user/settings`,
  `/notifications`, **приватный repo назначения и raw-файлы в нём** (HTTP 200), стабильно как минимум
  45 с после revoke и после повторного revoke. API-запросы (пароль, PAT) и git clone/push при этом
  запрещаются. Прежнее утверждение («`prohibit_login` отвергает каждый запрос, старая cookie перестаёт
  работать») было выведено только по исходникам, **отвергнуто живьём и удалено**.
- **Блок 15 — кандидат исправления (реализован, живьём не проверен): `active=false` штатным admin edit.**
  По исходникам v28.4.0 (`routers/common/auth.go:69`, `CheckSignedInUser`):
  `LoginIsProhibited = !doer.IsActive || doer.ProhibitLogin` — применяется в web (`routers/web/web.go:189`)
  и API (`routers/api/v1/api.go:953`). `PATCH /admin/users/{u}` принимает `active` (`EditUserOption.Active`,
  точное имя поля — `active`, `is_active` в API нет), ответ `User.active`. **Важное ограничение:** оба флага
  стоят в одном выражении через `||` — по исходникам `active=false` ведёт себя **не иначе**, чем уже
  опровергнутый живьём `prohibit_login`; код не объясняет наблюдение блока 14 (вероятные причины не
  проверены: маршрутные middleware не применяются к этим запросам, кэш пользователя, различие сборки).
  Поэтому клиент ставит оба флага, но **сообщает `cookie: "unverified (live check pending)"`** —
  ложного «cookie заблокирована» больше нет. Полным отзывом C2 это не считается, пока один живой
  эксперимент не покажет, что старая cookie после revoke получает отказ (а не страницу с содержимым).
  Не путать с SSH-транспортом: SSH-сервер Gitea выключен (`DISABLE_SSH`), ключ кандидата отзывается
  как запись API (список ключей пуст), живого входа по SSH нет по построению.
- **Cookie-сессия физически не удаляется** из session store (провайдер `file`) — записи остаются, пока
  Gitea сам их не приберёт; в CLI v28.4.0 нет команды удаления сессий пользователя. После административного
  снятия блокировки старая cookie может снова стать действительной — снятие блокировки и «restore»
  вне этого контракта.
- Personal access tokens и SSH-ключи **удаляются реально** (списки после удаления перепроверяются
  пустыми). Пароль кандидата не меняется.
- **Порядок и fail-closed:** `phase=revoking` (необратимый маркер начала отзыва — **до** первой мутации)
  → `PATCH {prohibit_login: true, active: false}` → read-back `GET`: оба флага строгими bool, иначе
  `PartialRevokeError` без удаления PAT/ключей → PAT → SSH-ключи → подтверждение пустых списков →
  только теперь `phase=revoked`. При любом незавершённом шаге — `PartialRevokeError`: в stdout
  печатается фактически достигнутое (`blocked`, `active`, счётчики), в stderr — ошибка, rc 1; поле
  `cookie` в частичном результате отсутствует. **Полный успех не сообщается**, пока все серверные шаги
  не подтверждены. Повторный `revoke` безопасен и завершает начатый отзыв. `create-assignment` для
  `revoking`/`revoked` — `409` без запросов на мутацию, в том числе после ручного снятия обеих
  блокировок администратором.
- Клиент не ретраит запросы сам.

## Границы TLS и секретов

- Разрешён только `https://`; `http://`, userinfo в URL, query/fragment отклоняются.
- `--timeout` — конечное положительное число; `nan`, `±inf`, `0` и отрицательные отклоняются до транспорта.
- Проверка сертификата всегда включена. Для самоподписанного сертификата тестового этапа —
  `GITEA_CA_FILE`; `verify=false` не предусмотрен.
- Redirect не выполняется: ответ 3xx — ошибка, токен не уйдёт на другой origin.
- Токен читается только из окружения, уходит только в header, не попадает в URL, argv и вывод.
- Basic-заголовок строится только для `/users/<u>/tokens` (список, создание и DELETE); на остальных запросах —
  admin token, кроме read-back `prepare-deploy`: он одноразово вызывает repo-маршруты токеном
  deploy-пользователя (значение только в памяти/state 0600, не печатается).
  Заголовки `Authorization` не смешиваются; Basic-пары в URL, argv и выводе нет.
- Пароль кандидата генерируется случайно (`secrets.token_urlsafe(32)`), сохраняется только в state-файле
(`0600`) и не печатается. Basic-заголовок строится: для `/users/<u>/tokens` — администратора (revoke,
создание deploy PAT), для `/users/<u>` — один раз кандидата/deploy-пользователя с запланированным
паролем (только проверка владения).
  Сообщения об ошибках не включают тело ответа, URL с userinfo и текст transport-исключений;
  `__cause__` подавлен, traceback не печатается.
- Один запрос — ограниченный timeout (по умолчанию 10 с, `--timeout`), без retry.
- Сетевых вызовов на import нет.

## Исправления после ревью (круг 1)

- `head`: ответ с `commit: null`/списком/строкой или другими неверными формами даёт `GiteaError`
  «schema error» и rc 1 вместо AttributeError.
- `GITEA_URL`: malformed URL (`https://[invalid`), порт вне 1–65535 или не числовой, path, userinfo,
  query, fragment — контролируемый `ConfigError` без вывода значения. `--timeout nan/±inf/<=0` — rc 1 до транспорта.
- Тест реального соединения к `127.0.0.1:9` удалён (нарушал запрет сети): настоящий `_urllib_transport`
  проверяется с подменённым opener; все тесты блока блокируют socket.

## Блок 2: известные ограничения

- Basic auth на сервере должен быть включён (`ENABLE_BASIC_AUTHENTICATION`, по умолчанию `true`).
  Если он выключен, `revoke` сообщает partial.
- Совпадение fake с реальным Gitea проверено только по исходникам; живая приёмка (блок 14) подтвердила
  create/clone/push/PAT/ключи, но **опровергла** отзыв cookie через `prohibit_login`; `active=false`
  (блок 15) — кандидат, живьём не проверен.
- Compose, provisioning и облако в блоке 2 не затрагивались; блок 3 (установка/backup/restore/`gitea-*`) —
  выше, «Блок 3».

## Круг ревью 1: дефект старого теста

`test_repeat_is_idempotent` разрешал повторный create обновлять изменённый локальный шаблон (ожидал `PUT`).
Это был дефект теста: он закреплял разрушительное поведение — повторный create перезаписывал бы и
кандидатские изменения. Ожидаемое поведение изменено по ревью (повтор не доставляет шаблон), тест заменён на
`test_repeat_after_ready_does_not_touch_template` и `test_repeat_with_changed_local_template_is_refused`.
