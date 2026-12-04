# gitea — постоянная ВМ Gitea BI Lab в проекте A2 `Neral_test`

Отдельная машина Git-сервера кандидатов (neral_platform#12, блок 3). Установка, backup и restore —
`lab/gitea/` (`setup.sh`, `backup.sh`, `restore.sh`, `compose.yaml`, `Caddyfile`); клиент admin API —
`lab/scripts/gitea_api.py` на lab-ctl. **Постоянная на время эпика: без TTL, уборщик стенда её не трогает,
`gitea-delete` — только по решению владельца.**

## Назначение (Trusted)

| Роль | Что делает |
| --- | --- |
| Git-сервер заданий | приватные repo `assignments/<assignment_id>` из шаблона, доступ кандидата — только свой repo (write) |
| REST API для lab-ctl | `head` / `status` / `set-status` / `create-assignment` / `revoke` (`lab/scripts/gitea_api.py`); webhooks/Actions отключены, lab-ctl опрашивает |
| единый вход | только `https://<GITEA_HOST>/` (443) — web и API; Gitea HTTP слушает только `127.0.0.1:3000` на хосте, наружу не публикуется |

Git SSH **выключен** (`DISABLE_SSH`): кандидаты работают через HTTPS; SSH-ключи пользователей используются только
для API-приёмки revoke. Код кандидатов на этой ВМ не исполняется; на ней нет ключей облака.

## Ресурсы

- Облако A2, проект `Neral_test`, сеть `e2e-net` (общая с тестовыми ВМ стенда и lab-ctl), тариф **`m1.2small`**
  (2 vCPU / 4 ГБ), Ubuntu 24.04, **SSD 40 ГБ**, публичный адрес, вход только по ключу. Имя **`gitea`** — без префикса
  `e2e-`: `stand.sh reap` удаляет только `e2e-…` и безымянные. Комментарий ВМ `neral-gitea: постоянная ВМ Gitea, без срока` —
  по нему `gitea-delete` подтверждает принадлежность.
- Группа безопасности **`gitea`** (своя, не `e2e-ssh` и не `lab-ctl`): ingress tcp 22 — только с адреса владельца
  (**ровно /32**, `GITEA_SSH_FROM`), tcp 443 — от всех; больше ничего ingress, лишние правила снимаются повторным
  `gitea-infra`. Egress — всё (образы Docker Hub, обновления).
- ПО: Docker Engine 27.x + compose plugin (как lab-ctl, hold), `gitea/gitea:28.4.0-rootless`, `caddy:2.10.2-alpine`,
  SQLite (`/opt/gitea/data/gitea.db`), самоподписанный сертификат (SAN = `GITEA_HOST`), каталоги
  `/opt/gitea/{data,config,certs,caddy}`, секреты `/etc/gitea-secrets/{admin-password,admin-token}` (root 600),
  backup `/srv/gitea-backup` (700).
- Адрес: `ROOT_URL` и SAN сертификата завязаны на `GITEA_HOST` — при смене адреса ВМ сертификат перевыпускается
  удалением `certs/gitea.*` и повторным `setup.sh`, а в `app.ini` правятся `DOMAIN`/`ROOT_URL` вручную (файл рендерится
  один раз). Адрес постоянный на время эпика — как у lab-ctl.

## Цена (ориентир, НЕ измеренная цена Gitea)

`m1.2small` + SSD 40 + публичный адрес — тот же тариф, что у lab-ctl: по API A2 **129,02 ₽/сутки** работающей,
36,96 ₽/сутки выключенной (паспорт `servers/lab-ctl`, вопрос 10 — значения тарифа, не списания). Для gitea цена
**не измерялась** — будет снята с API после создания (`GET /servers/{id}` поле `billing`). Потолок эпика 1000 ₽ —
см. passport lab-ctl: вторая постоянная ВМ на том же тарифе ≈ удваивает расход (≈ 3,9 суток непрерывной работы двух ВМ).

## Что вносит владелец (вне git, 600)

| Что | Где | Переменная inventory |
| --- | --- | --- |
| Адрес владельца для ssh (ровно IPv4 /32) | `servers/gitea/inventory.env` | `GITEA_SSH_FROM` |
| ssh-ключ ВМ в кабинете A2 | по умолчанию тестовый `neral-e2e-test-vm` | `GITEA_SSH_KEY` (необязательно) |
| `GITEA_HOST` (адрес/имя ВМ), логин администратора | `servers/gitea/inventory.env` | `GITEA_HOST`, `GITEA_ADMIN_USER` |
| Данные тестового проекта A2 | как `servers/a2-test` | `A2_TEST_INVENTORY` |
| Admin-токен Gitea на lab-ctl | на ВМ lab-ctl: `~lab/.secrets/gitea-admin-token` | `LAB_CTL_GITEA_TOKEN_FILE` (паспорт lab-ctl) |

Пароль и токен администратора **генерирует Gitea** при первом `setup.sh` и остаются на ВМ gitea
(`/etc/gitea-secrets`); токен переносится на lab-ctl вручную защищённым способом (scp по ключу, 600) — скрипты
его не копируют и не печатают.

## Создание и установка с нуля

```bash
cd <корень монорепо>/e2e
export A2_TEST_INVENTORY=<путь к servers/a2-test/inventory.env>
export GITEA_SSH_FROM=<адрес владельца /32>              # из servers/gitea/inventory.env
state=$(mktemp -d)                                        # вне git: id, имя, адрес ВМ
python3 -I stand/a2/a2.py gitea-infra                     # группа gitea: найти/создать, правила; повтор безопасен
python3 -I stand/a2/a2.py gitea-create "$state"           # заказать ВМ gitea (с именем и комментарием — reap не тронет)
python3 -I stand/a2/a2.py gitea-wait "$state" 600         # ждать active/on и публичный адрес; адрес — в $state/ip
```

Далее — установка (`lab/gitea/setup.sh`), скрипт и конфиги передаются на ВМ по ssh (тот же приём, что lab-ctl):
`compose.yaml`, `Caddyfile` и `setup.sh` — в `/opt/gitea/` (`sudo install -m 644 … /opt/gitea/`), затем `setup.sh`
аргументом, не `bash -s` (иначе apt-get съедает stdin). Точная последовательность команд — `lab/gitea/README.md`,
«Установка». `GITEA_HOST` — адрес из `$state/ip` (или DNS-имя, если владелец его направит; новых DNS/SA/keys нет).
После установки: перенести токен на lab-ctl, `GITEA_CA_FILE` — `certs/gitea.crt`, проверка `gitea_api.py status`.

Удаление — `python3 -I stand/a2/a2.py gitea-delete "$state"` (с адресом и дисками), только по решению владельца
в конце эпика; команда работает только по `state/id` + имя + комментарий, поиск по имени не делает. Перед удалением —
`backup.sh` и вынос архива.

## Границы постоянных и временных ВМ

- **Постоянные** (`lab-ctl`, `gitea`): без TTL и пульса, `reap` не трогает, удаляет только владелец через `ctl-delete`/
  `gitea-delete`. На них — только платформенные сервисы, без кода кандидатов.
- **Временные ВМ приёмки** (`e2e-…`) — только существующим стендом `stand.sh` (TTL, idle, reaper): таймеры и cleanup
  задаются при `create` и не зависят от ответа модели. Новый timer framework не строится. Если живая приёмка Gitea
  идёт на временной ВМ, а не на постоянной `gitea`, — имя `e2e-gitea-<timestamp>` через `stand.sh`, тот же `setup.sh`
  с `GITEA_HOST` этой ВМ; постоянная `gitea` создаётся отдельно командой выше.
- `gitea-create` отказывает, если ВМ `gitea` уже есть; при потерянном ответе создания — `state/id` либо записан сразу,
  либо нет: повторное создание без сверки с владельцем запрещено (правила #12, блок 2).

## Backup, восстановление, сборка заново

```bash
# на ВМ gitea (root/sudo), вручную или cron владельца; каталог 700, архивы 600, ничего не удаляется
/opt/gitea/backup.sh nightly
# вынос на машину разработки (вне git)
scp -i "$KEYS_DIR/$GITEA_KEY_FILE" -r e2e@<адрес gitea>:/srv/gitea-backup/ "$KEYS_DIR"/gitea-backup/
# восстановление — ТОЛЬКО на пустую машину: compose.yaml/Caddyfile на месте, $GITEA_HOME пуст, --yes
/opt/gitea/restore.sh /srv/gitea-backup/nightly.tar.gz --yes
```

Backup — согласованный: `compose stop` → `quick_check` SQLite → архив `data config certs` → `compose up` (trap).
Restore отказывает на непустом каталоге, запущенных контейнерах, чужом/повреждённом архиве; архив не удаляется.
Admin credentials сохраняются (БД + `app.ini`), токен lab-ctl — перевыпуск оператором (`lab/gitea/README.md`).
Сборка заново с нуля = `gitea-create` → `setup.sh` → `restore.sh`; либо новая установка без данных.

## Проверки

**Проверено (локально, блок 3, 2026-12-04, SHA `b646633`+):** 87 unittest `test_gitea_api.py` OK; 15 stdlib-тестов
`lab/gitea/test_setup_backup_restore.py` (конфиги, безопасные отказы backup/restore на реальном bash с фейковым
docker); 9 fake-тестов `e2e-stand-a2/test_gitea.py` + 6 `test_ctl.py` (регрессия `ctl-*` через общий helper);
`bash -n` всех shell; `git diff --check` чистый.

**Не проверено:** всё облачное — создание ВМ и группы через реальный API A2, `setup.sh` на ВМ (apt/docker/pull/
entrypoint/healthz), реальный stdout `gitea admin user create`, TLS, backup/restore на контейнерах, цена по счёту.
Закрывается следующим блоком #12 после ревью.

## Источники

- Установка/backup/restore и команды A2 — `lab/gitea/README.md`, `e2e/stand/a2/a2.py` (docstring `gitea-*`).
- Образец ВМ/паспорта — `devops/servers/lab-ctl/README.md`; тестовый проект — `devops/servers/a2-test/README.md`.
- Границы доверия — `lab/AGENTS.md`, `lab/docs/sandbox.md`.
