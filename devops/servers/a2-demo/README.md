# Демо-машина A2 Cloud

**Демо-стенд** (решение владельца 2026-10-09): клиентов нет, полная потеря данных не страшна. Поэтому без бэкапов и
снимков, без отдельных дисков данных, тариф не растёт без нужды; при поломке машина пересобирается по этому файлу.

Конкретные значения окружения — адреса, идентификаторы облака, пути к ключам — в `inventory.env` (не в git, шаблон
`inventory.env.example`); ниже — их имена в виде `<ИМЯ>`. Команды предполагают `set -a; . ./inventory.env; set +a`.

## Машина

| Что | Значение |
| --- | --- |
| Вход | `ssh <ADMIN_USER>@<HOST_PUBLIC_IP>` (ключ владельца, `sudo` без пароля; SSH иногда медленный — `ConnectTimeout=30`) |
| ВМ | A2 Cloud, `<A2_SERVER_ID>`, тариф `m1.2small`: 2 vCPU / 4 ГБ, диск 60 ГБ HDD; ≈3 680 ₽/мес |
| ОС | Ubuntu 24.04, часовой пояс Europe/Moscow |
| Сеть | публичный IP — NAT облака; на интерфейсе ВМ только адрес облачной сети `<HOST_PRIVATE_IP>` |
| Облачная группа | `<A2_SECURITY_GROUP_ID>`: входящие 22, 80, 443, ping |
| Docker | 29.9.0, compose 5.6.0, `userland-proxy` включён (по умолчанию; замер 2026-10-09) — на это опирается контракт (`contract.md`): порт на `127.0.0.1` из контейнеров недостижим, источник по адресу облачной сети — достижим |
| `ufw` | включён: 22, 80, 443. Docker обходит `ufw` для опубликованных портов — защищает облачная группа и публикация только на `127.0.0.1` |

## Что настроено (`setup.sh`, под root)

- Docker CE и compose plugin из репозитория Docker; `daemon.json`: зеркала реестра (`mirror.gcr.io`,
  `dockerhub.timeweb.cloud`), логи `local` 20 МБ × 3.
- swap 4 ГБ (`/swapfile`), `vm.swappiness=10`.
- Пользователь `deploy` (группа `docker`) — для выкатки из CI; открытая часть ключа выкатки — в
  `/home/deploy/.ssh/authorized_keys`. `<ADMIN_USER>` — тоже в группе `docker`.
- `/srv/demo`, `/srv/reports`, `/srv/gateway` (владелец `deploy`) — каталоги данных (`DATA_DIR` контракта) на
  системном диске, каждый привязан к себе (`bind` в `/etc/fstab`): отдельной точки монтирования требует
  `check-host.sh` шлюза до его приведения к контракту; reports по контракту её не требует.
- **Класс сохранности `DATA_DIR`:** переживает пересоздание контейнеров и перезагрузку, не переживает пересоздание
  ВМ (демо-стенд, без бэкапов и снимков диска).

Запуск: `ssh <ADMIN_USER>@<HOST_PUBLIC_IP> "sudo ADMIN_USER=<ADMIN_USER> bash -s" < setup.sh`. Проверка:
`ssh deploy@<HOST_PUBLIC_IP> bash -s < deploy/check-host.sh` из репозитория сервиса (2026-10-09 — «машина готова» для
всех трёх каталогов).

## Общий вход `neral-edge` (`edge/`)

Caddy `2.11.7-alpine` (тот же digest, что у шлюза), сеть хоста, данные — `/srv/edge/{data,config}`. Держит 80/443,
получает и продлевает сертификаты Let's Encrypt (HTTP-01), маршрутизирует по домену. Гарантии входа — `contract.md`,
раздел 2; маршруты — по таблице «Договорённости» (`README.md` репозитория):

| Домен | Куда | Наружу |
| --- | --- | --- |
| `demo.neral.tech` | `127.0.0.1:8080` | всё |
| `reports.neral.tech` | `127.0.0.1:8090` | публичные пути из таблицы; прочее, в т. ч. `/metrics`, — 404 |
| `gw.neral.tech` | `127.0.0.1:8100` | `/health`, `/v1/*` (спека `infra-deploy` R5); прочее — 404 |

Применить правку (файлы владельца `deploy` в `/srv/edge`):

```bash
scp edge/Caddyfile "$ADMIN_USER@$HOST_PUBLIC_IP:/tmp/" && ssh "$ADMIN_USER@$HOST_PUBLIC_IP" \
  'sudo install -o deploy -g deploy -m 644 /tmp/Caddyfile /srv/edge/ && cd /srv/edge &&
   sudo -u deploy docker compose exec -T caddy caddy validate --config /etc/caddy/Caddyfile &&
   sudo -u deploy docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile'
```

Правка `compose.yaml` — тем же путём, затем `docker compose up -d --wait`.

## Доступ для выкатки (CI)

Поля контракта (`contract.md`, раздел 1) в GitHub `neral-reports` и `neral-reports-llm` вносит владелец:
`python3 -I set-gh-secrets.py` (читает `inventory.env`, ключи из `KEYS_DIR` и таблицу «Договорённости»; печатает только
имя и статус, при любой неуспешной записи завершается ненулевым кодом). Повторный запуск перезаписывает значения.

| Переменная (`vars`) | Откуда |
| --- | --- |
| `SERVICE_DOMAIN`, `SERVICE_URL`, `SERVICE_PORT`, `DATA_DIR`, `COMPOSE_PROJECT` | таблица «Договорённости», строка сервиса (в скрипте — `SERVICES`) |

| Секрет (`secrets`) | Откуда |
| --- | --- |
| `DEPLOY_HOST` | `HOST_PUBLIC_IP` |
| `DEPLOY_SSH_KEY` | `KEYS_DIR/DEPLOY_KEY_FILE` (ed25519); открытая часть — у `deploy` |
| `DEPLOY_KNOWN_HOSTS` | `HOST_PUBLIC_IP` + `HOST_KEY_ED25519`; ключ хоста сверяется в консоли ВМ (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`): API-ключу портала консоль недоступна |
| `S3_ENDPOINT`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` | `KEYS_DIR/S3_ENV_FILE`; у A2 ключ S3 один на тенант и открывает все бакеты (на демо-стенде принято); секретный ключ — только в кабинете, не через API |
| `S3_REGION` | **`us-east-1`**, не регион из кабинета: с ним rclone сервисов (`provider: Other`) при записи получает `InvalidLocationConstraint` (проверено 2026-10-09) |
| `S3_BUCKET_SNAPSHOT` | `S3_BUCKET_REPORTS` / `S3_BUCKET_GATEWAY` — приватные, 5 ГБ, ≈36 ₽/мес каждый |

Секреты приложений (`PGPASSWORD`, `LLM_API_KEY`, `GATEWAY_BOOTSTRAP_KEY` и т. п.) и конфиг инсталляций
`/srv/reports/config` — забота сервисов, не этого репозитория.

## demo (`neral-demo`)

Выкатка — сборка на месте из GitHub, образы на сервер не возят (решение владельца 2026-10-09). Работает с 2026-10-09:
`https://demo.neral.tech/` — список стендов, `/aurevia/` — Ауревия.

| Что | Как |
| --- | --- |
| Код | `/srv/demo/app` — клон `SchamanGrin/neral-demo` от `deploy`; ключ `~deploy/.ssh/github_neral_demo` — ключ развёртывания GitHub только на чтение этого репозитория; ключ хоста `github.com` сверен с опубликованным отпечатком |
| Настройки | `/srv/demo/app/.env` (0600, пароли сгенерированы на сервере): `WEB_PORT=127.0.0.1:8080` (за `neral-edge`), `PGPORT=<HOST_PRIVATE_IP>:5433` (источник для reports; снаружи закрыт облачной группой) |
| Развёртывание | штатный `./deploy.sh aurevia` проекта: сборка `gen` и `web` на сервере, Postgres, данные Ауревии (≈15 мин на этой машине), права `neral_web`, `web`, дымовая проверка; журнал — `/srv/demo/deploy.log` |
| Данные | тома Docker `neral-demo_pgdata`, `neral-demo_geodata` (системный диск) |

Обновить до свежего `main` (данные не пересобираются, если сценарий уже построен):

```bash
ssh "$ADMIN_USER@$HOST_PUBLIC_IP" 'sudo -u deploy bash -c "cd /srv/demo/app && git fetch -q && git checkout -q --detach origin/main &&
  nohup ./deploy.sh aurevia > /srv/demo/deploy.log 2>&1 &"'
```

Пересобрать данные — `./deploy.sh aurevia --regen`.

## Сервисы между собой на машине

Сервис не входит в сети compose другого проекта. Источник на той же машине — по адресу ВМ в облачной сети
`<HOST_PRIVATE_IP>` и порту, опубликованному его проектом: база demo — `<HOST_PRIVATE_IP>:5433` (DSN в `sources.env`
reports). Из контейнера трафик на опубликованный порт хоста проходит через DNAT Docker (проверено 2026-10-09:
контейнер в сети `b` получил ответ контейнера из сети `a`); снаружи порт закрыт облачной группой.

## DNS

Зона `neral.tech` — Yandex Cloud DNS (`<DNS_ZONE_ID>`); правится `yc --profile "$YC_PROFILE" dns zone …`. В зоне
живой сайт `neral.tech`, `dev.neral.tech` и почта Яндекса — не трогать. Записи демо-машины: `demo.`, `reports.`,
`gw.neral.tech` — `A <HOST_PUBLIC_IP>`, TTL 600.

## Восстановление с нуля

1. ВМ в портале A2 (Ubuntu 24.04), облачная группа с 22, 80, 443, ключ владельца; новые значения — в `inventory.env`.
2. `setup.sh` (см. выше); открытую часть ключа выкатки — в `/home/deploy/.ssh/authorized_keys`.
3. `/srv/edge` с `data/`, `config/` (владелец `deploy`), положить `edge/*`, `docker compose up -d --wait`.
4. Три записи A — на новый IP; ключ хоста сверить и записать в `inventory.env`; `set-gh-secrets.py`.
5. Выкатить проекты (их репозитории).
