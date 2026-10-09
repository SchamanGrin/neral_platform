# Развёртывание сервиса отчётов

Схема — та же, что у шлюза (`reports-llm/deploy/README.md`; спека задачи `reports-service`, R30–R36): машину
владелец готовит вручную, один раз; дальше всё делает CI: влив PR в ветку `stage` → сборка образа на раннере →
`make deploy` → сервис на `https://reports.neral.tech`. Перед каждой выкаткой машина проверяется
(`deploy/check-host.sh`); не соответствует описанию ниже — выкатка останавливается и печатает, что не так.

До шага 6 (`eval`) сервер — стенд для проверок, не для пользователей (решение владельца В1); до резервных копий
документов (бэклог B1) реальные документы пользователям не выдаются.

## 1. Машина

Машина A2, где уже работают другие сервисы (решение владельца В2). Нужно:

| Что | Значение |
| --- | --- |
| Диск данных | отдельный, смонтирован в `/srv/reports`, владелец — `deploy`; переживает пересоздание ВМ |
| Порты | входящие 80 и 443 — **свободны для Caddy сервиса** (наружу публикует только он) |
| Docker | Engine ≥ 24 и плагин Compose v2; пользователь `deploy` в группе `docker`, оболочка bash, вход по ключу |
| Бакет S3 | приватный, для снимков базы перед миграциями |

Docker, пользователь `deploy`, SSH и зеркала реестра — как у шлюза (его README, раздел 2). Диск данных:

```bash
mkfs.ext4 -L reportsdata /dev/<диск данных>       # только для нового диска!
mkdir -p /srv/reports
echo "UUID=$(blkid -s UUID -o value /dev/<диск данных>) /srv/reports ext4 defaults,nofail 0 2" >>/etc/fstab
mount /srv/reports && chown deploy:deploy /srv/reports
```

Проверка с рабочей машины: `ssh deploy@<IP> bash -s < deploy/check-host.sh` — «машина готова».

## 2. DNS

Запись `A reports.neral.tech → <публичный IP>` — владелец. Сертификат Let's Encrypt Caddy получает сам (HTTP-01),
когда запись указывает на сервер и порт 80 открыт.

## 3. Конфиг инсталляций (на сервере, вручную)

Выкатка создаёт каталоги и пустые файлы секретов, но не пишет в них:

```
/srv/reports/config/
  installations/<id>.yaml   конфиг инсталляции (формат — спека reports-service, раздел 3; пример — deploy/config.example)
  packages/<id>/<отчёт>/    пакеты отчётов инсталляции; в конфиге packages_dir: /config/packages/<id>
  sources.env    (0600)     DSN источников: <dsn_env>=postgresql://… — только у worker
  keys.env       (0600)     SHA-256 серверных ключей: <sha256_env>=<hex> — только у API
```

Каталог монтируется в контейнеры только на чтение (`/config`). Источник — по адресу и порту из DSN, в том числе на
той же машине (адрес машины, не имя контейнера: в сети compose других проектов сервис не входит). После правки
`sources.env` или `keys.env` — `dc up -d worker reports` (переменные читаются при старте); конфиги и пакеты
читаются на лету. Публикация пакетов после правки каталога — `make publish` с рабочей машины
(`REPORTS_URL=https://reports.neral.tech REPORTS_KEY=<серверный ключ> make publish`).

## 4. Секреты GitHub (Settings → Secrets → Actions)

| Секрет | Что |
| --- | --- |
| `DEPLOY_HOST`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS` | как у шлюза: адрес, закрытый ключ выкатки, ключ хоста (сверить с консолью ВМ) |
| `PGPASSWORD` | пароль Postgres сервиса; задаётся при первой выкатке, потом не меняется без смены пароля в базе |
| `LLM_API_KEY` | ключ модели — временно напрямую к OpenRouter, пока шлюз отложен (решение владельца В3); у ключа — лимит трат |
| `ACME_EMAIL` | почта для Let's Encrypt |
| `S3_ENDPOINT`, `S3_REGION`, `S3_BUCKET_SNAPSHOT`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` | бакет снимков и ключи |

## 5. Как устроено на сервере

```
/srv/reports/                 диск данных: postgres/, caddy/, caddy-config/, prometheus/, alertmanager/, config/
/srv/reports/deploy/
  releases/<тег>/             compose-файлы, конфиги, .env (0600) — после записи не меняются
  current -> releases/<тег>   работающий релиз (переключается атомарно)
  confirmed                   тег последнего релиза, прошедшего дымовую проверку
```

Проект compose — всегда `neral-reports`. Команды руками — из `current`:

```bash
cd /srv/reports/deploy/current
dc() { docker compose -p neral-reports -f compose.yaml -f compose.prod.yaml --env-file .env "$@"; }
dc ps; dc logs --tail=100 reports worker
```

## 6. Откат и восстановление

- **Откат на прошлый релиз вручную** (обычно не нужен — выкатка откатывает сама):
  `cd /srv/reports/deploy && ln -sfn releases/<тег> current.tmp && mv -T current.tmp current && echo <тег> >confirmed`,
  затем `cd current && dc up -d`. Схема базы не откатывается: миграции совместимы с прошлой версией.
- **Восстановление снимка базы** (снимки — `s3://<бакет>/snapshots/<время>-<тег>.dump`, 10 последних; делаются
  только перед миграциями — это не резервная копия документов, см. бэклог B1):
  ```bash
  cd /srv/reports/deploy/current
  dc run --rm --no-deps -T --user "$(id -u):$(id -g)" -v /tmp:/work rclone copyto "s3:<бакет>/snapshots/<ключ>" /work/s.dump
  dc exec -T postgres pg_restore -U reports -d reports --clean --if-exists --no-owner </tmp/s.dump && rm /tmp/s.dump
  ```
  Локально то же — `make restore SNAPSHOT=snapshots/<ключ>`.
- **Пересоздание ВМ.** Новая ВМ по разделу 1, тот же диск данных подключить в `/srv/reports` (без `mkfs`!); при новом
  IP — запись A и секреты `DEPLOY_HOST`, `DEPLOY_KNOWN_HOSTS`, затем перезапустить последнюю выкатку `stage`.
