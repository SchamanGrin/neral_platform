# infra-deploy — актуальная практика

Собрано 2026-10-07 (веб-поиск и чтение страниц, GitHub API, OpenAPI A2 Cloud, прямые запросы `curl` к эндпоинтам
с машины вне РФ и через ВМ в РФ — скилл `ru-proxy`; три параллельных субагента по группам вопросов). Для спеки
`tasks/infra-deploy/spec.md`. Прежний ресерч `docs/research/02-openrouter-print-gateways.md` (корень) инфраструктуры не
касается — переиспользовано только решение «Go stdlib + `pgx`, образ без ОС».

Оговорка о замерах доступности: «из РФ» — с ВМ другого провайдера через SSH-туннель (абсолютная скорость ограничена
туннелем); «снаружи» — с локальной машины вне РФ. Сеть самого A2 Cloud не замерялась.

## Вопросы

- Q1. A2 Cloud: на чём построено, что даёт API, модель авторизации, есть ли провайдер Terraform/OpenTofu.
- Q2. OpenTofu или Terraform; реестры провайдеров из РФ; state в S3 с блокировкой; шифрование state.
- Q3. Первичная настройка docker-хоста: cloud-init, Ansible или скрипт.
- Q4. Выкатка compose на один сервер из CI, доставка образов в РФ, откат.
- Q5. GitHub Actions: триггеры для `stage`, environments на private-репо, раннер (hosted или свой в РФ), цены.
- Q6. TLS и домен: прокси, Let's Encrypt для `.ru`, SSE без буферизации.
- Q7. Образ Go: версия, база образа, healthcheck без shell, воспроизводимость.
- Q8. Postgres: версия, `lz4`, бэкап малой бессрочной части.
- Q9. Мониторинг на одном сервере: стек, ресурсы, правила как код, канал оповещений.
- Q10. Секреты как код и гигиена CI.
- Q11. Локальный паритет: тот же compose, локальный S3, локальный TLS.
- Q12. Тестирование IaC и дымовые проверки.
- Q13 (добавлен). Чем ограничены российские условия: блокировки реестров и GitHub, санкционные риски сервисов.

## Ответы

### Q1. A2 Cloud

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Публичное облако «на базе OpenStack»; Horizon — `console.a2-cloud.ru` (форма входа OpenStack Dashboard: домен, регион `default`) | [a2-cloud.ru: публичное облако](https://a2-cloud.ru/solutions/publichnoe-oblako/); `curl` 2026-10-07 | стандартное облако — годятся стандартные инструменты OpenStack |
| Два уровня API. **Портал** `https://my-api.a2-cloud.ru/api/v1` — OpenAPI 3.1 (`my-api.a2-cloud.ru/openapi.json`, 59 операций): ключ `Authorization: Bearer`, привязан к тенанту, сужается правами (`servers:*`, `volumes:*`, `networks:*`, `security-groups:*`, `s3:*`, `orders:create`…), списком проектов, IP и сроком; 60 запросов/с на пользователя. **OpenStack API** напрямую: Keystone v3.14 `https://api.a2-cloud.ru:5000/v3`; Nova `:8774` (микроверсия до 2.95), Neutron `:9696`, Cinder `:8776`, Glance `:9292`, Heat `:8004` на `api-ru-moscow-vol5.a2-cloud.ru` | [my.a2-cloud.ru/docs/api](https://my.a2-cloud.ru/docs/api) (OpenAPI v1, прочитано 2026-10-07); ответы эндпоинтов 2026-10-07 | IaC — через OpenStack API; портал — заказ, баланс, S3-бакеты |
| Портал умеет: ВМ (`POST /servers`: тариф, образ, диски — первый загрузочный ≥ 10 ГБ, `network_ids`, `security_group_ids`, `ssh_key_ids`, `assign_public_ip`), диски до 2000 ГБ и `attach`, сети и роутеры, security groups, S3-бакеты (`POST /orders`, квота в ГБ, оплата почасово), проекты, снимки и бэкапы ВМ, расчёт цены `POST /orders/calculate`. **Не умеет**: `user_data`/cloud-init, DNS, сертификаты, реестр образов, плавающие IP отдельным ресурсом, загрузку SSH-ключа (только список); секретный ключ S3 через API не отдаётся | OpenAPI v1, 2026-10-07 | через портал первичная настройка — только по SSH; DNS, TLS, реестр — вне облака |
| OpenStack (Horizon): cloud-init во вкладке «Конфигурация» (`#cloud-config`), ключевые пары, плавающие IP (квота проекта), сети, маршрутизатор, security groups, диски `ssd`/`hdd`, зона `nova`, снимки, Heat (`OS::Heat::CloudConfig`), Swift | вики A2: [создание ВМ](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/sozdanie-virtualnoi-masiny), [сеть](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/setevaia-infrastruktura), [диски](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/diski-i-snimki), [Heat](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/orkestraciia-heat) — 2026-10-07; вики открывается только из РФ | всё нужное задаче есть, включая `user_data` |
| CLI/API OpenStack при включённой 2FA недоступен — нужна **сервисная учётная запись без 2FA** | [вики: 2FA](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/avtorizaciia-v-openstack-s-ispolzovaniem-2fa) | для CI — сервисный пользователь проекта или application credential Keystone (разрешено ли — уточнить у A2) |
| Провайдера Terraform/OpenTofu от A2 нет (реестр, GitHub — 0). Подходит официальный `terraform-provider-openstack/openstack` v3.4.0 (2025-11-11, MPL-2.0, репозиторий активен — push 2026-10-05). Запасной путь к порталу — `Mastercard/restapi` v3.0.0 (2026-02-27, Apache-2.0) или скрипт | GitHub API, `registry.opentofu.org` 2026-10-07 | OpenTofu + openstack-провайдер |
| S3 — **Ceph Object Gateway (squid, Ceph 19)**: `https://api-ru-moscow-vol5.a2-cloud.ru:6780`, path-style отвечает (`NoSuchBucket`); Swift на том же хосте `/swift/v1/AUTH_<project>`; SigV4 работает только на корне хоста. Регион и `access_key` — `GET /s3-access` | заголовок `server: Ceph Object Gateway (squid)`, 2026-10-07; OpenAPI `/s3-access`; [вики: Swift](https://wiki.a2cloud.ru/books/api-dlia-obieektnogo-xranilishha-swift/page/avtorizaciia-v-xranilishhe) | своя подпись SigV4 шлюза и backend state проверяются против RGW |
| Снаружи РФ отвечают: портал API, Keystone, Nova, Neutron, Heat, S3. Вики — только из РФ | `curl` вне РФ и через ВМ в РФ, 2026-10-07 | GitHub-hosted раннер, скорее всего, дотянется до API облака |
| Сервисы в `WWW-Authenticate` ссылаются на внутренний Keystone `http://10.16.4.100:5000` | ответ Nova/Neutron 401, 2026-10-07 | проверить `public`-адреса в каталоге Keystone; иначе — `endpoint_overrides` провайдера |

### Q2. OpenTofu или Terraform

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| OpenTofu 1.13.1 (2026-10-01), MPL-2.0; Terraform 1.16.5 (2026-10-02), BUSL 1.1 | GitHub API, 2026-10-07 | OpenTofu 1.13.x — открытая лицензия, без зависимости от HashiCorp |
| Из РФ закрыты `registry.terraform.io` и `releases.hashicorp.com` («not available in your region») и `registry.opentofu.org` (403 Cloudflare, геоблок с 2024-08) | замер из РФ 2026-10-07; [Yandex Cloud: known issues](https://yandex.cloud/ru/docs/troubleshooting/terraform/known-issues/failed-to-quety-available-provider-packages); [securitylab](https://www.securitylab.ru/news/551588.php) | `tofu init` — на раннере вне РФ; для запуска из РФ — зеркало |
| Зеркало `terraform-mirror.yandexcloud.net` отвечает из РФ, свежее (aws 6.67.0 от 2026-09-30), отдаёт пути `registry.opentofu.org/...`; бинарник `tofu` с GitHub Releases из РФ скачивается | замер 2026-10-07 | `network_mirror` в `.tofurc` + `.terraform.lock.hcl` в git |
| `use_lockfile` (блокировка в S3 без DynamoDB): OpenTofu с 1.10.0 (2025-06-23); Terraform GA с 1.11. Механизм — условная запись (`If-None-Match`) | CHANGELOG opentofu v1.10, terraform v1.10/1.11 | поддержку условной записи в RGW A2 — проверить на бакете |
| Не-AWS S3: `skip_credentials_validation`, `skip_requesting_account_id`, `skip_region_validation`, `skip_metadata_api_check`, `skip_s3_checksum`, `use_path_style`, `endpoints { s3 = … }` | [OpenTofu: backend s3](https://opentofu.org/docs/language/settings/backends/s3/) | все `skip_*` — включить |
| Шифрование state (OpenTofu ≥ 1.7): `aes_gcm` + `pbkdf2` (пароль ≥ 16 символов), `enforced = true`, отдельно plan | [OpenTofu: state encryption](https://opentofu.org/docs/language/state/encryption/) | state и plan шифруются; пароль — секрет CI |
| Уязвимости 2025–2026: в основном DoS при `init` с враждебного сервера; high GHSA-q7j3-v8qv-22vq (2026-06-18, git-URL модуля) | GitHub security advisories opentofu | свежий патч, только свои модули |

### Q3. Первичная настройка хоста

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Для одного хоста — cloud-init (`user_data`); Ansible — когда хостов много или нужна постоянная донастройка. cloud-init 26.2 (2026-07-29); ansible-core 2.21.5 (2026-10-05, GPL-3.0) | [dbi-services](https://www.dbi-services.com/blog/cloud-init-native-ansible-support/); GitHub API | `user_data` из OpenTofu; Ansible не нужен |
| Из РФ: `download.docker.com` (apt) — 200; Docker Hub — токен и manifest 200; `packages.grafana.com` — 403. Зеркала живы: `mirror.yandex.ru/mirrors/docker/`, `dockerhub.timeweb.cloud`, `mirror.gcr.io` | замер 2026-10-07 | Docker из официального apt, `registry-mirrors` в `daemon.json` заранее |

### Q4. Выкатка и доставка образов

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `DOCKER_HOST=ssh://…` / `docker context` — штатная удалённая работа с compose; нужен доступ к docker-сокету | [Docker: protect access](https://docs.docker.com/engine/security/protect-access/) | `docker compose up -d` по SSH из CI без доп. инструментов |
| Docker Hub закрывал РФ 2024-05-30, вернул ~2024-06-05; сейчас отвечает. GitHub из РФ: с 2026-05-05 доля сбоев соединений выросла с 4 до 16% (ТСПУ); PyPI лежал ~сутки 2026-06-01; `ghcr.io` сейчас отдаёт слои | [therecord](https://therecord.media/docker-hub-suspends-services-russia); [Хабр, 06.2026](https://habr.com/ru/articles/1047444/); [Interfax 2026-05-20](https://interfax.com/newsroom/top-stories/117686/); замер 2026-10-07 | зарубежный реестр на стороне сервера — точка отказа выкатки |
| `docker save \| gzip \| ssh docker load` — без реестра; `unregistry`/`docker pussh` v0.4.3 (2026-06-12, Apache-2.0) — передаёт только недостающие слои | GitHub API | образ шлюза ~10–15 МБ — хватит `docker save`, без зависимостей |
| `docker-rollout` v0.14 (2026-07-12, MIT): без простоя только с динамическим прокси (Traefik) | [docker-rollout](https://github.com/wowu/docker-rollout) | не нужен; простой — секунды, но SSE рвутся → штатная остановка: `SIGTERM` → ждать потоки в пределах `stop_grace_period` |
| Откат: `image: …:${TAG}` с тегом git SHA, прошлый тег — в файле на сервере, ≥ 2 образа хранятся | практика compose `.env` | откат за секунды без сети |

### Q5. GitHub Actions

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Environments и environment-секреты в private-репо — только Pro/Team; required reviewers и wait timer в private — только Enterprise. Секреты уровня репозитория есть на всех планах | [GitHub Docs: environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments) | ручного «одобрить apply» не будет; ворота — ревью PR и защита ветки `stage` |
| С 2025-12-08 правила deployment branches для `pull_request` проверяются против `refs/pull/N/merge`; `pull_request_target` берёт workflow из default-ветки и опасен (кампания prt-scan, 2026-03) | [changelog 2025-11-07](https://github.blog/changelog/2025-11-07-actions-pull_request_target-and-environment-branch-protections-changes/); [CSA: prt-scan](https://labs.cloudsecurityalliance.org/research/csa-research-note-github-actions-prt-scan-supply-chain-2026/) | `pull_request` → проверки и `tofu plan` (read-only креды); `push` в `stage` → apply и выкатка |
| Цены 2026: Linux 2-core $0.006/мин; включено Free 2000, Pro/Team 3000 мин/мес; плата $0.002/мин за self-hosted отложена (2025-12-15) | [GitHub: 2026 pricing](https://github.com/resources/insights/2026-pricing-changes-for-github-actions) | минут хватит с запасом |
| Hosted-раннеры выходят с IP Azure (тысячи диапазонов, меняются) | `api.github.com/meta` | allowlist на SSH сервера по IP непрактичен |
| Self-hosted раннер в РФ: эндпоинты GitHub из РФ отвечают; риск — любой с правом read может открыть PR, раннер с доступом к docker ≈ root | замер 2026-10-07; [GitHub: secure use](https://docs.github.com/en/actions/reference/security/secure-use) | запасной вариант: отдельный пользователь, `--ephemeral`, без PR из форков |
| Санкции: официально не продаются РФ только GHES и Copilot; ранее (2022) ограничивали аккаунты подсанкционных лиц | [GitHub and trade controls](https://docs.github.com/en/site-policy/other-site-policies/github-and-trade-controls) | оплата Pro/Team — не российской картой; риск для процесса, не для данных |

### Q6. TLS и SSE

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Caddy v2.11.7 (2026-10-03, Apache-2.0); образ `caddy:2.11-alpine` ~24 МБ; в 2026 — серия CVE-исправлений (2.11.1–2.11.4). **2.11.6** ввёл таймауты простоя 1 мин, из-за чего SSE по `POST` через HTTP/1.1 обрывались ровно через 60 с; исправлено в **2.11.7** | [Caddy releases v2.11.6, v2.11.7](https://github.com/caddyserver/caddy/releases) | Caddy ≥ 2.11.7, приёмочный тест потока > 60 с по `POST` |
| `reverse_proxy` сбрасывает `text/event-stream` сразу; транспортные таймауты по умолчанию не заданы; `stream_close_delay` — не рвать потоки при перезагрузке конфига | [Caddy: reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) | шлюз ставит `text/event-stream`; `flush_interval -1` — явно |
| nginx: `proxy_buffering on` по умолчанию (или `X-Accel-Buffering: no`), `proxy_read_timeout` 60 с; плюс certbot и крон. Traefik v3.7.14 (MIT) — избыточен. `autocert` — зависимость `x/crypto` и TLS в процессе шлюза | [nginx proxy](https://nginx.org/en/docs/http/ngx_http_proxy_module.html); GitHub API | проигрывают Caddy по числу частей; `X-Accel-Buffering: no` шлюзу отдавать всё равно |
| Let's Encrypt: OCSP убран (2025-05-07); сроки — 90 дней по умолчанию, 45 дней по желанию, с 2027-02-10 — 64 дня; лимит 5 сертификатов на одинаковый набор имён за 7 дней; ACME из РФ отвечает | [LE: cert lifetimes](https://letsencrypt.org/docs/cert-lifetimes/); [LE: rate limits](https://letsencrypt.org/docs/rate-limits/); замер 2026-10-07 | автопродление обязательно; том `caddy_data` сохраняется, иначе упрёмся в лимит при пересоздании |
| `.ru`: LE выдаёт, кроме доменов лиц из списка SDN (отказ `max.ru`, 06.2026); договор v1.8 (2026-07-06) — «где и кому выдаём, не меняется» | [LE community: max.ru](https://community.letsencrypt.org/t/why-issue-certificate-for-max-ru-forbidden-by-policy/248143); [LE: v1.8](https://community.letsencrypt.org/t/updating-the-let-s-encrypt-subscriber-agreement-to-v1-8/248355) | политический риск; запасной ACME-эмитент в Caddy без правки шлюза |

### Q7. Образ Go

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Go 1.27.1 (2026-09-01); поддерживаются две последние ветки (1.26 — до ~02.2027); в 1.27 — стандартный UUID и новый JSON | [Go release history](https://go.dev/doc/devel/release); [Go 1.27](https://go.dev/doc/go1.27) | `go 1.27` |
| С Go 1.21 сборка детерминирована: `CGO_ENABLED=0 go build -trimpath` | [Go blog: rebuild](https://go.dev/blog/rebuild) | `-ldflags "-s -w -X main.version=$SHA"` |
| `gcr.io/distroless/static-debian13:nonroot` (UID 65532, CA-сертификаты; debian12 не обновляется), Apache-2.0, доступен из РФ; `cgr.dev` (Chainguard) из РФ — 403; `scratch` — всё вручную | [distroless](https://github.com/GoogleContainerTools/distroless); замер 2026-10-07 | distroless static-debian13 nonroot; база тянется только в CI |
| HEALTHCHECK без shell — exec-форма `["CMD","/gateway","-healthcheck"]` | практика | режим бинарника; нужен и для `depends_on: service_healthy` |

### Q8. Postgres и бэкап

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| 18.6 (EOL 2030-11), 17 (2029-11), 16 (2028-11); PG 19 — beta 4 (2026-09-24), GA ожидается в октябре 2026 | [PostgreSQL versioning](https://www.postgresql.org/support/versioning/); [PG 19 beta 4](https://www.postgresql.org/about/news/postgresql-19-beta-4-3386/) | **18** вместо заявленной 16: на два года дольше поддержка; на 19 — после 19.1–19.2 |
| Официальный образ `postgres:18` (Debian trixie) собран с `--with-lz4`; **с 18 `PGDATA` = `/var/lib/postgresql/18/docker`** | [Docker Hub postgres](https://hub.docker.com/_/postgres); `pg_config` образа, 2026-10-07 | `default_toast_compression=lz4` явно; том — на `/var/lib/postgresql` |
| PG 18: AIO, `uuidv7()`, чек-суммы данных по умолчанию | [PG 18 released](https://www.postgresql.org/about/news/postgresql-18-released-3142/) | `uuidv7()` — ключи журнала без расширений |
| pgBackRest: архивирован 2026-04-27, спасён спонсорами в мае, v2.59.3 (2026-10-04, MIT); WAL-G v3.0.9 (2026-08-20, Apache-2.0) — оба для PITR | [LWN](https://lwn.net/Articles/1069951/); GitHub API | для малой бессрочной части избыточны |
| rclone v1.75.1 (2026-09-04, MIT, подписанные релизы); s5cmd затух (последний релиз 2024-12); MinIO `mc` — архив | GitHub API | `pg_dump -Fc` по расписанию → rclone в S3 |

### Q9. Мониторинг

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Prometheus 3.15.0 (2026-09-25); **LTS 3.13** (3.13.4 от 2026-10-02, поддержка до 2027-07-31); образ ~107 МБ. Alertmanager 0.34.1 (2026-09-17), ~41 МБ; Telegram встроен с 0.24, `bot_token_file` с 0.31; email встроен | [Prometheus release cycle](https://prometheus.io/docs/introduction/release-cycle/); [Alertmanager config](https://prometheus.io/docs/alerting/latest/configuration/) | Prometheus 3.13 LTS + Alertmanager; канал — одним блоком `receivers` позже |
| VictoriaMetrics 1.153.0 (Apache-2.0) экономнее по памяти в разы, но vmalert шлёт оповещения только через Alertmanager — три контейнера против двух | [vmalert](https://docs.victoriametrics.com/victoriametrics/vmalert/) | на тысячах рядов выгоды нет |
| node_exporter 1.12.1, postgres_exporter 0.20.1, blackbox_exporter 0.29.0 — все Apache-2.0, сопровождаются | GitHub API, 2026-10-07 | blackbox закрывает «`/health` недоступен 1 мин» и срок сертификата |
| `promtool test rules` — в образе Prometheus | Prometheus docs | правила тестируются в CI без новых зависимостей |
| Native histograms стабильны с 3.8, но требуют `scrape_native_histograms` и не текстового формата | [native histograms](https://prometheus.io/docs/specs/native_histograms/) | классические `_bucket` + `histogram_quantile` |
| Grafana 13.2.3 — AGPL-3.0, образ ~480 МБ | GitHub API | не нужна |
| Telegram в РФ замедляется РКН с 2026-02-10 | bfm.ru, 2026-02 | основным каналом позже — email, Telegram — дублем |

### Q10. Секреты

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| SOPS 3.13.3 (2026-07-23, MPL-2.0, CNCF Sandbox), 4 advisory от 2026-08-14 (high — утечка токена Vault при расшифровке чужих файлов); age 1.3.2 (2026-08-29, BSD-3) | GitHub API | при росте числа секретов — SOPS+age; сейчас не нужен |
| Маскирование: `::add-mask::` для несекретных значений; JSON/производные значения маскируются ненадёжно | [GitHub: secure use](https://docs.github.com/en/actions/reference/security/secure-use) | одно значение — один секрет; `.env` собирается на раннере и не печатается |
| Инциденты: tj-actions/changed-files (CVE-2025-30066, 03.2025), GhostAction (09.2025), trivy-action (03.2026, переписаны 76 из 77 тегов, вредоносный Trivy 0.69.4), prt-scan (03.2026), Megalodon (2026-05). С 2025-08-15 у GitHub есть политика «только SHA» | [CISA](https://www.cisa.gov/news-events/alerts/2025/03/18/supply-chain-compromise-third-party-github-action-cve-2025-30066); [Aqua blog](https://www.aquasec.com/blog/); [changelog 2025-08-15](https://github.blog/changelog/2025-08-15-github-actions-policy-now-supports-blocking-and-sha-pinning-actions/) | только `actions/*` по SHA + свои shell-шаги; `permissions: contents: read`, `pull-requests: write` — одной job |

### Q11. Локальный паритет

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| MinIO CE: бинарники и образы прекращены 2025-10, «не сопровождается» с 2026-02-12, репозиторий в архиве (AGPL-3.0). LocalStack с 2026.03 требует токен, репозиторий в архиве | GitHub API; [blog.vonng.com](https://blog.vonng.com/en/db/minio-resurrect/); [InfoQ 2026-02](https://www.infoq.com/) | исключены |
| Versity S3 Gateway v1.8.0 (2026-09-04, Apache-2.0, Go): `versitygw posix /dir`, один контейнер. Garage 2.4.1 (AGPL-3.0, нужна настройка layout), SeaweedFS 4.48 (Apache-2.0) — запасной; RustFS — CVE-2025-68926 (9.8), только из альфы | GitHub API | **Versity** в профиле `local` |
| Caddy `tls internal` — свой CA, автообновление; mkcert — последний релиз 2022 | [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https); GitHub API | локально — `tls internal`, mkcert не нужен |
| Compose v5.6.0: `profiles`, слияние `-f`, `compose.override.yaml`, `docker compose config` | [Compose profiles](https://docs.docker.com/compose/how-tos/profiles/) | общий `compose.yaml`, прод — `-f compose.prod.yaml`, заглушки — профиль `local` |

### Q12. Тестирование IaC

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `tofu test` стабилен с 1.6; `mock_provider`, `override_resource` — с 1.8 | [OpenTofu: test](https://opentofu.org/docs/cli/commands/test/) | тесты модулей без облака и бесплатно — основа CI |
| tflint 0.64.0 — правил для OpenStack нет; checkov 3.3.25 (Apache-2.0); Trivy — скомпрометирован 2026-03 (CVE-2026-33634); shellcheck 0.11.0, hadolint 2.15.1 (GPL-3.0, только в CI) | GitHub API; [Palo Alto Unit 42, 2026-03](https://www.paloaltonetworks.com/) | `tofu fmt/validate/test`, `docker compose config -q`, shellcheck, hadolint, checkov по digest; tflint — по желанию; trivy не брать |
| Дымовые проверки: `curl --fail https://…/health` без `-k`, срок сертификата — `probe_ssl_earliest_cert_expiry` blackbox | blackbox_exporter | одна проверка — и после выкатки, и в мониторинге |

## Выводы для спеки

- **[заменено В11]** **В1. IaC — OpenTofu 1.13 + официальный `openstack`-провайдер через Keystone A2 Cloud, а не портальный API.**
  Портал не отдаёт `user_data`, DNS и плавающие IP и не имеет провайдера; OpenStack API даёт всё и доступен снаружи
  РФ. → Требование: сервисная учётная запись OpenStack без 2FA (или application credential), ограниченная проектом
  `llm-gateway`. Вопрос владельцу и A2: видны ли и тарифицируются ли в портале ресурсы, созданные через OpenStack API.
  → Q1, Q2.
- **[заменено В12]** **В2. S3 A2 — Ceph RGW (squid): бакеты state и архива — там же, с проверкой условной записи.** Бакеты создаются
  через портал (`POST /orders`) один раз, вне `tofu` (курица и яйцо); state шифруется (`aes_gcm` + `pbkdf2`,
  `enforced`). → Приёмочный тест: `use_lockfile` на RGW держит блокировку (второй `plan` ждёт). Не держит — запасной
  путь: один исполнитель (`concurrency` в CI) без блокировки. → Q1, Q2.
- **В3. Сборка и `tofu init` — на GitHub-hosted раннере; на сервер — готовый образ `docker save | ssh docker load`.**
  Официальные реестры провайдеров из РФ закрыты, GitHub в РФ с 05.2026 нестабилен; снаружи всё доступно, а образ
  шлюза — 10–15 МБ. Базовые образы (`postgres`, `caddy`, `prom/*`) — через `registry-mirrors`. Самостоятельный раннер в
  РФ — запасной вариант, если SSH с IP Azure к серверу окажется ненадёжным. → Q2, Q4, Q5, Q13.
- **В4. Схема CI: `pull_request` в `stage` → проверки + `tofu plan` комментарием; `push` в `stage` (влив) → apply,
  выкатка, дымовые проверки; откат — прошлый тег по SHA.** Ручного одобрения через environment в private-репо нет
  (только Enterprise), environments и их секреты — только на Pro/Team. → Ворота — ревью PR и защита `stage`;
  нужен план GitHub Pro/Team либо секреты уровня репозитория. Отвечает на открытый вопрос карточки. → Q5.
- **[заменено В14, В15]** **В5. Хост: cloud-init из `tofu`; TLS — Caddy ≥ 2.11.7 (Let's Encrypt, HTTP-01).** У A2 нет DNS — запись A для
  домена ведётся у регистратора (как код — только если у DNS-провайдера есть провайдер OpenTofu). Приёмочный тест —
  SSE по `POST` дольше 60 с через Caddy. Том `caddy_data` переживает пересоздание. → Q3, Q6.
- **В6. Postgres 18 вместо заявленной 16** (поддержка до 2030, `uuidv7()`, `lz4` в образе есть; меняется путь
  `PGDATA`). Бэкап бессрочной части — `pg_dump -Fc` по расписанию в S3 через rclone; PITR не нужен. Отклонение от
  `docs/design.md` («Postgres 16») — согласовать с владельцем. → Q8.
- **В7. Мониторинг: Prometheus 3.13 LTS + Alertmanager + node/postgres/blackbox exporter**, ~190 МБ образов, всё
  Apache-2.0, без Grafana; правила проверяются `promtool test rules`; гистограммы — классические бакеты. → Q9.
- **В8. Образ: Go 1.27, `CGO_ENABLED=0 -trimpath`, `gcr.io/distroless/static-debian13:nonroot`, healthcheck —
  `/gateway -healthcheck`.** → Q7.
- **В9. Локально — тот же `compose.yaml` + профиль `local`: Versity S3 Gateway вместо RGW, Caddy `tls internal`.**
  MinIO и LocalStack исключены. → Q11.
- **В10. Цепочка поставок CI: только `actions/*` по SHA (политика «require SHA»), минимальные `permissions`, без
  `pull_request_target`; trivy не использовать.** Секреты — GitHub Secrets → `.env` (0600) на сервере при выкатке;
  SOPS+age — когда секретов станет больше. → Q10, Q12.

## Не подтверждено

- Поддержка условной записи (`If-None-Match: *`) в RGW A2 — нужна для `use_lockfile`; источника нет, проверить на
  бакете.
- Каталог Keystone A2: какие адреса у `public`-интерфейса (сервисы ссылаются на внутренний `10.16.4.100`); разрешены ли
  application credentials; видимость и тарификация в портале ресурсов, созданных через OpenStack API — вопрос в
  поддержку A2.
- Доступность API и SSH сервера A2 именно с IP GitHub-hosted раннеров (Azure): проверено только с одной машины вне РФ.
- Скорость и доступность реестров и зеркал из сети A2: все замеры «из РФ» — с ВМ другого провайдера через туннель.
- Есть ли у A2 свой реестр образов и DNS — в API и вики не найдено (гипотеза: нет).
- Квоты A2 на плавающие IP, типы дисков (`ssd`/`hdd`) и их производительность для дискового спула — не исследовано.
- Ограничения GitHub для аккаунтов из РФ в 2026 (оплата Pro/Team): официальный документ называет только GHES и
  Copilot.
- Отдаёт ли текстовый формат Prometheus native histograms — принято «нет», не проверено.
- Versity: SigV4, path-style и multipart — по README, не на нашем клиенте.
- Стоимость регулярного «уничтожить и поднять» на A2 (почасовая ВМ, IP) — не считалась.
- В какой версии SOPS закрыты advisory 2026-08-14.

## Источники

Дата обращения для всех — 2026-10-07.

- [A2 Cloud API (OpenAPI v1)](https://my.a2-cloud.ru/docs/api), [openapi.json](https://my-api.a2-cloud.ru/openapi.json)
- [A2 Cloud: публичное облако на OpenStack](https://a2-cloud.ru/solutions/publichnoe-oblako/); вики A2:
  [ВМ](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/sozdanie-virtualnoi-masiny),
  [сеть](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/setevaia-infrastruktura),
  [2FA](https://wiki.a2cloud.ru/books/instrukcii-openstack/page/avtorizaciia-v-openstack-s-ispolzovaniem-2fa),
  [Swift](https://wiki.a2cloud.ru/books/api-dlia-obieektnogo-xranilishha-swift/page/avtorizaciia-v-xranilishhe)
- [terraform-provider-openstack](https://github.com/terraform-provider-openstack/terraform-provider-openstack)
- [OpenTofu: backend s3](https://opentofu.org/docs/language/settings/backends/s3/),
  [state encryption](https://opentofu.org/docs/language/state/encryption/), [test](https://opentofu.org/docs/cli/commands/test/)
- [Yandex Cloud: зеркало провайдеров](https://yandex.cloud/ru/docs/troubleshooting/terraform/known-issues/failed-to-quety-available-provider-packages)
- [GitHub Docs: environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments),
  [secure use](https://docs.github.com/en/actions/reference/security/secure-use),
  [trade controls](https://docs.github.com/en/site-policy/other-site-policies/github-and-trade-controls),
  [pricing 2026](https://github.com/resources/insights/2026-pricing-changes-for-github-actions)
- [GitHub changelog: pull_request_target (2025-11-07)](https://github.blog/changelog/2025-11-07-actions-pull_request_target-and-environment-branch-protections-changes/),
  [SHA pinning policy (2025-08-15)](https://github.blog/changelog/2025-08-15-github-actions-policy-now-supports-blocking-and-sha-pinning-actions/)
- [CISA: tj-actions](https://www.cisa.gov/news-events/alerts/2025/03/18/supply-chain-compromise-third-party-github-action-cve-2025-30066),
  [CSA: prt-scan](https://labs.cloudsecurityalliance.org/research/csa-research-note-github-actions-prt-scan-supply-chain-2026/)
- [Docker: protect access](https://docs.docker.com/engine/security/protect-access/),
  [Compose profiles](https://docs.docker.com/compose/how-tos/profiles/), [docker-rollout](https://github.com/wowu/docker-rollout),
  [unregistry](https://github.com/psviderski/unregistry)
- [therecord: Docker Hub и РФ](https://therecord.media/docker-hub-suspends-services-russia),
  [Хабр: GitHub в РФ, 06.2026](https://habr.com/ru/articles/1047444/)
- [Caddy releases](https://github.com/caddyserver/caddy/releases),
  [reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy),
  [automatic HTTPS](https://caddyserver.com/docs/automatic-https),
  [nginx proxy](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)
- [Let's Encrypt: cert lifetimes](https://letsencrypt.org/docs/cert-lifetimes/), [rate limits](https://letsencrypt.org/docs/rate-limits/),
  [max.ru](https://community.letsencrypt.org/t/why-issue-certificate-for-max-ru-forbidden-by-policy/248143),
  [договор v1.8](https://community.letsencrypt.org/t/updating-the-let-s-encrypt-subscriber-agreement-to-v1-8/248355)
- [Go release history](https://go.dev/doc/devel/release), [Go: reproducible builds](https://go.dev/blog/rebuild),
  [distroless](https://github.com/GoogleContainerTools/distroless)
- [PostgreSQL versioning](https://www.postgresql.org/support/versioning/),
  [PG 18](https://www.postgresql.org/about/news/postgresql-18-released-3142/), [postgres image](https://hub.docker.com/_/postgres),
  [LWN: pgBackRest](https://lwn.net/Articles/1069951/), [rclone](https://github.com/rclone/rclone/releases)
- [Prometheus release cycle](https://prometheus.io/docs/introduction/release-cycle/),
  [Alertmanager config](https://prometheus.io/docs/alerting/latest/configuration/),
  [native histograms](https://prometheus.io/docs/specs/native_histograms/), [vmalert](https://docs.victoriametrics.com/victoriametrics/vmalert/)
- [Versity S3 Gateway](https://github.com/versity/versitygw), [MinIO: судьба CE](https://blog.vonng.com/en/db/minio-resurrect/)

## Дополнение 2026-10-07: портал A2 и доступ по IP

Собрано 2026-10-07 после решений владельца (карточка, «Решения владельца»): облако — только портальный API A2, всё
заводится через портал (SSH-ключ — владелец вручную), первичная настройка — bash по SSH (`user_data` в портале нет),
сборка — GitHub-hosted раннеры, доступ к шлюзу на первом этапе — по IP с ключом `Bearer`, GitHub Free (private, без
защиты веток и environments), Postgres 18, PR в `stage` → проверки и план, влив → выкатка без ручных шагов.
Инструменты: OpenAPI A2 прочитан целиком (`jq`, 59 путей, 80 операций), `curl` вне РФ и через ВМ в РФ, GitHub API,
веб-поиск и чтение страниц. Субагенты не запускались. Прежние выводы В1, В2, В5 помечены «заменено».

### Вопросы

- Q14. Портальный API A2 подробно: ВМ, диски, сеть и security groups, асинхронность, удаление, идемпотентность, ключ
  API, лимиты, S3; можно ли собрать «желаемое состояние» скриптом; `Mastercard/restapi` или bash+curl+jq.
- Q15. TLS при доступе по IP без домена: Let's Encrypt для IP, поддержка в Caddy, альтернативы.
- Q16. Идемпотентные bash-скрипты настройки сервера по SSH: структура, проверки, тестирование, ловушки, ключ хоста.
- Q17. «Состояние» инфраструктуры без OpenTofu state на GitHub Free; одна выкатка за раз; аудит.
- Q18. Доступность портального API и SSH сервера A2 с GitHub-hosted раннеров.

### Q14. Портальный API A2

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Версия `v1`, базовый адрес `https://my-api.a2-cloud.ru/api/v1`; внутри `v1` поля и ручки не ломают, только добавляют — клиент обязан игнорировать неизвестные поля. Ответы в обёртке `data`, списки — целиком, без страниц (кроме объектов бакета). Идентификаторы — целые числа, `openstack_id` — UUID | OpenAPI v1, `info.description`, 2026-10-07 | `jq` с `.data[]`, без пагинации; разбор ответа — по нужным полям |
| `POST /servers`: обязательны `tariff_id`, `image_id` (`versions[].id` из `GET /images`), `username`, `extra_disks` (первый — загрузочный ≥ 10 ГБ). Необязательны `price_id`, `project_id`, `hostname`, `password_auth` (по умолчанию `true`), `public_key_auth` (по умолчанию `false`) + `ssh_key_ids`, `network_ids`, `security_group_ids` (группа `default` ставится всегда), `assign_public_ip` (по умолчанию `true`, цена IP входит в заказ), `fixed_ip`, `monitoring`. **Поля `name` при создании нет** — только `PATCH /servers/{id}` (`name`, `comment`). **`user_data` нет** | OpenAPI `ServerCreateRequest`, `PATCH /servers/{server}` | вход только по ключу: `password_auth:false`, `public_key_auth:true`, `ssh_key_ids`; метка ВМ для поиска — `hostname` (задаётся атомарно при заказе), `name`/`comment` — после |
| Образы — `GET /images` (семейства и версии с ценой лицензии), тарифы — `GET /tariffs`, типы дисков и сети для заказа — `GET /resources`; есть ли Ubuntu 24.04 / Debian 13 — без ключа не видно (в OpenAPI и на сайте списка нет) | OpenAPI; сайт `a2-cloud.ru`, вики A2 (через ВМ в РФ) — 2026-10-07 | первый шаг с ключом — выгрузить справочники; образ выбирается по имени версии, не по зашитому id |
| Асинхронность: `POST /servers` → `201` и `status: creating`; ждать `status: active` в `GET /servers/{id}`. `status` — состояние **услуги в биллинге** (`not_paid`, `creating`, `active`, `suspended`, `deleted`, `failed`); питание — `power_state` (`on`, `off`, `installing`…), только в карточке. Статусы дисков — из OpenStack (`creating`, `available`, `in-use`, `error`), неизвестные — считать «в процессе». Опрос — раз в несколько секунд. Отдельного объекта «операция/заказ» со статусом нет | OpenAPI, «Статусы ресурсов» | ожидание: `status=active` и `power_state=on` и `public_ip` не пуст, затем SSH-порт; таймаут и `failed` → ошибка прогона |
| `not_paid` — заказ создан, но денег не хватило; `POST /orders/calculate` считает цену и «хватает ли баланса», ничего не списывая; `GET /tenant` — баланс и на сколько его хватит | OpenAPI | `calculate` — часть `plan`; баланс — дымовая проверка и порог мониторинга |
| Диски: `POST /volumes` (`name` ≤ 64, `size_gb` 1–2000, `volume_type` строкой, `project_id`); `POST /volumes/{id}/attach` (`service_id` = id ВМ), `detach`; `GET /volumes` отдаёт `server_id`. `DELETE /servers/{id}?delete_volumes=true` удаляет «вместе с подключёнными дисками»; значение по умолчанию не указано. Диск, подключённый к ВМ, следует за проектом машины | OpenAPI `/volumes*`, `DELETE /servers/{server}` | том данных — **отдельный ресурс** `POST /volumes`, не `extra_disks`; удаление ВМ — только с явным `delete_volumes=false`; перенос на новую ВМ — `detach` → `attach` |
| Публичный IP — флаг `assign_public_ip` при заказе, поле `public_ip` в карточке. Отдельного ресурса «IP» (резерв, перенос между ВМ) в портале нет | OpenAPI (59 путей) | **пересоздание ВМ, скорее всего, меняет адрес** → у потребителя меняется адрес шлюза и выпускается новый сертификат; пересоздание ВМ — редкая ручная по смыслу операция, не часть выкатки |
| Security groups: `POST /security-groups` (`name`, `description`, `project_id`; `default` зарезервирована, в неё правила не добавить), правила `POST …/{id}/rules` (`direction`, `protocol` tcp/udp/icmp, `port_min/max`, `remote_ip`, `ethertype`), удаление правила по id; привязка к ВМ — при заказе или `POST /servers/{id}/security-groups/{sg}/attach` | OpenAPI | правила — сравнение множеств (направление, протокол, порты, префикс) → добавить недостающие / удалить лишние |
| Сети: `GET/POST /networks` (`name`, `cidr`), роутер тенанта `POST /networks/router` идемпотентен (200 — уже есть). Без `network_ids` ВМ уходит в сеть проекта (создаётся сама) | OpenAPI | своя сеть не нужна: одна ВМ, сеть проекта по умолчанию |
| Идемпотентности на уровне API нет: ни `Idempotency-Key`, ни тегов/меток; есть `name` (диски, группы, сети, бакеты, проекты), `hostname` и `comment` у ВМ, фильтр `project_id` у списков | поиск по OpenAPI, 2026-10-07 | идемпотентность — на стороне скрипта: «найти по имени в проекте → создать, если нет»; при сбое между `POST` и ответом — повторный поиск перед повтором `POST` (иначе двойной заказ и двойное списание) |
| Ключ API: `Bearer`, показывается один раз; привязан к тенанту; сужается правами (`servers:read/config/delete/…`, `volumes:read/write/delete`, `security-groups:read/write`, `networks:read`, `s3:read/write`, `ssh-keys:read`, `catalog:read`, `billing:read`, `orders:create`…), списком проектов, IP-адресами и сроком. Ключ, ограниченный проектами, не может создавать роутеры и проекты и не видит общий доступ к S3. `GET /me` — права, срок, `allowed_ips` | OpenAPI, «Аутентификация» | ключ CI — с проектом `llm-gateway` и сроком; `allowed_ips` неприменим (IP раннеров GitHub меняются); `GET /me` — первый шаг прогона |
| Лимит 60 запросов/с **на пользователя** (все его ключи делят окно); `429` + `Retry-After`; заголовки `X-RateLimit-*` | OpenAPI | скрипт — ~10–20 запросов за прогон; обработка `429` по `Retry-After` |
| `422` с `success:false` — отказ по правилам или сбой облака, автоматически не повторять; `502` — сбой действия в облаке; `404` и для чужого ресурса | OpenAPI, «Ошибки» | повтор — только `429`/`5xx` для GET; изменения — без слепых повторов |
| S3: бакет — только заказ `POST /orders` (`service_id` услуги S3 из `GET /tariffs`, `data: {name, quota_gb}`), плата почасово за **заказанный** объём; размер — `POST /buckets/{id}/quota`. `GET /s3-access` — `endpoint` (корень хоста, не Swift), `region`, `access_key`; **секретный ключ через API не отдаётся** — только в кабинете | OpenAPI `/orders`, `/buckets*`, `/s3-access` | бакеты заказываются скриптом один раз; секретный ключ S3 владелец переносит из кабинета в секрет GitHub вручную (одна ручная операция, как SSH-ключ) |
| Прочее: `GET /servers/{id}/console-log` (вывод консоли, секреты маскируются), `reinstall` (диск создаётся заново), снапшоты и бэкапы ВМ, `metrics` | OpenAPI | `console-log` — источник ключа хоста SSH (Q16) |
| `Mastercard/terraform-provider-restapi` v3.0.0 (2026-02-27, Apache-2.0, активен): CRUD по путям, `read_search` по полю; ожидания асинхронного статуса в документации ресурса нет; любое поле, кроме `name`/`comment`, у ВМ не меняется `PATCH` → замена ресурса; нужен state и его хранилище | GitHub API, README и `docs/resources/object.md`, 2026-10-07 | проигрывает: ни ожидания, ни поиска по `hostname` до создания, плюс возвращается вопрос хранения state. **bash + curl + jq** (`jq` 1.8.2, 2026-06-20) |

### Q15. TLS по IP

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Let's Encrypt: сертификаты на IPv4/IPv6 и профиль `shortlived` — **GA с 2026-01-15**; IP-сертификат только в `shortlived`, срок 160 ч (~6,7 дня); проверка — только **HTTP-01 или TLS-ALPN-01** (DNS-01 нельзя) | [LE: 6day and IP GA](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability.html); [LE: first IP cert, обновление 2026-01-15](https://letsencrypt.org/2025/07/01/issuing-our-first-ip-address-certificate.html) | публичный доверенный сертификат по IP возможен; порт 80 или 443 открыт миру |
| Лимиты LE для IP: 50 сертификатов на адрес (для IPv6 — /64) за 7 дней; **5 на одинаковый набор имён за 7 дней**; 5 неудачных проверок на имя в час | [LE: rate limits](https://letsencrypt.org/docs/rate-limits/) | при 6-дневном сроке продление каждые ~2–3 дня — в лимите; потеря хранилища Caddy при частых пересозданиях упрётся в 5/7 дней → `caddy_data` на томе данных |
| Caddy: по умолчанию IP-адрес сайта обслуживается **внутренним CA** (самоподписанный); для LE нужен явный `issuer acme { profile shortlived }` (или `cert_issuer acme { profile shortlived }` глобально); `profile` помечен EXPERIMENTAL (черновик ACME profiles). Ошибка «subject cannot have public IP certificate» (issue #7399) для IPv4 снята обновлением, для IPv6 исправлена в master 2026-04-25 и закрыта; Caddy 2.11.7 (2026-10-03) — после исправления. Предложение сделать `shortlived` профилем по умолчанию (#7441) открыто | [Caddy: tls](https://caddyserver.com/docs/caddyfile/directives/tls); [automatic HTTPS](https://caddyserver.com/docs/automatic-https); [#7399](https://github.com/caddyserver/caddy/issues/7399); [#7441](https://github.com/caddyserver/caddy/issues/7441); GitHub API | Caddy 2.11.7, адрес сайта — IP, `tls { issuer acme { profile shortlived } }`; приёмочный тест: `curl` без `-k` к `https://<IP>/health` |
| Риски: 6-дневный срок — сбой продления виден через ~4 дня, а не через месяц; смена IP при пересоздании ВМ → новый сертификат и новый адрес у потребителя; политика LE в отношении РФ (В5, `max.ru`) относится к доменам из SDN, для IP отдельной политики не найдено | там же | оповещение «сертификат истекает < 72 ч» (`probe_ssl_earliest_cert_expiry`) обязательно |
| Альтернатива — внутренний CA Caddy (`tls internal`): корень на 10 лет, промежуточный — 7 дней по умолчанию, автообновление; корень лежит в `…/pki/authorities/local/root.crt` хранилища Caddy. Потребитель на `httpx` закрепляет его: `httpx.Client(verify=ssl.create_default_context(cafile=…))` | [Caddy PKI](https://www.mintlify.com/caddyserver/caddy/modules/pki); [httpx: SSL](https://www.python-httpx.org/advanced/ssl/) | запасной путь при отказе LE; цена — раздать и обновлять корень у каждого потребителя; корень должен пережить пересоздание (на томе данных) |
| HTTP без TLS: ключ `Bearer` потребителя, промпты и ответы с данными клиентов идут открытым текстом через сети провайдеров | — (следствие протокола) | **не допускается** даже на первом этапе |

### Q16. Настройка сервера bash-скриптами по SSH

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Гонка за блокировку dpkg: `apt-daily`/`unattended-upgrades` стартуют параллельно с cloud-init на первой загрузке → «Could not get lock /var/lib/dpkg/lock-frontend». Решения: `apt-get -o DPkg::Lock::Timeout=600`, дождаться `cloud-init status --wait`, временно остановить `apt-daily*.timer` | [LP #1693361](https://launchpad.net/bugs/1693361); [kitemetric: dpkg lock](https://kitemetric.com/blogs/resolve-ubuntu-dpkg-lock-contention-a-comprehensive-guide) | первый шаг скрипта: `cloud-init status --wait` (если есть), все `apt-get` — с `DPkg::Lock::Timeout`, `DEBIAN_FRONTEND=noninteractive` |
| cloud-init модуль `keys_to_console` печатает в консоль `-----BEGIN SSH HOST KEY KEYS-----` в формате для `known_hosts`; консоль OpenStack читается снаружи. Портал A2 отдаёт `GET /servers/{id}/console-log` | [cloud-init: LP #893400](https://launchpad.net/bugs/893400), [коммит](https://opendev.org/x/cloud-init/commit/efda2350a9d72469ea0e6b9d1f27427435e5d66c); OpenAPI A2 | ключ хоста — из `console-log` по аутентифицированному API → `known_hosts` прогона; `StrictHostKeyChecking=yes`. Пересоздали ВМ — ключ берётся заново тем же путём |
| Инструменты: shellcheck 0.11.0 (2025-08), `shfmt` (mvdan/sh 3.14.1, 2026-09), bats-core 1.14.0 (2026-07-21, MIT) | GitHub API, 2026-10-07 | shellcheck + shfmt в CI; bats — для функций скрипта (разбор JSON, сравнение правил), не для облака |
| Структура (практика): `set -Eeuo pipefail`, `trap … ERR` с номером строки; каждый шаг — функция «проверить → сделать → проверить», повторный запуск ничего не меняет; конфиги — запись во временный файл и `install -m` / сравнение `cmp` перед заменой и перезапуском; версии пакетов закреплены; скрипт передаётся по SSH целиком (`ssh host 'bash -s' < bootstrap.sh`) и не зависит от состояния раннера | общая практика (гипотеза, проверяется тестом «второй прогон — 0 изменений») | приёмочный тест: двойной прогон, второй — без изменений и без перезапусков |
| Локальный стенд: Incus 7.5.1 (2026-09-25, Apache-2.0) — ВМ из облачного образа Ubuntu с cloud-init воспроизводит первую загрузку, включая гонку apt; Docker в контейнере Incus — `security.nesting=true`; multipass 1.16.4 — проще, только Ubuntu. Контейнер Docker с systemd — хуже: нет cloud-init и реального первого старта | GitHub API, 2026-10-07 | локально — Incus ВМ (или multipass), тот же `bootstrap.sh` по SSH |

### Q17. Состояние без OpenTofu, одна выкатка, аудит

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Портал отдаёт списки целиком, ресурсов у задачи ~6 (ВМ, том, группа, бакеты ×2, проект) — полный опрос за прогон — единицы запросов при лимите 60/с | OpenAPI | **файла состояния нет**: «истина» — портал, ключ поиска — имя/`hostname` в проекте `llm-gateway`; желаемое — файл в репозитории |
| Хранить id в репо/артефакте/S3 — второй источник истины, расходится при ручных правках в кабинете; артефакты и логи на GitHub хранятся по умолчанию 90 дней (private — до 400 дней по настройке) | [GitHub: retention](https://docs.github.com/en/organizations/managing-organization-settings/configuring-the-retention-period-for-github-actions-artifacts-and-logs-in-your-organization) | id не храним; `plan` (JSON + текст) — артефакт прогона и комментарий к PR — это и есть аудит |
| `concurrency` доступен на всех планах; при `cancel-in-progress: false` по умолчанию держится **одна** ожидающая задача, более новая отменяет старую ожидающую; `queue: max` — очередь до 100 FIFO (нельзя вместе с `cancel-in-progress: true`) | [GitHub: concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency) | выкатка: `group: deploy-prod`, `cancel-in-progress: false`; план PR — своя группа на PR с `cancel-in-progress: true` |
| Защиты веток и environments на Free/private нет (В4) → секреты уровня репозитория доступны любому workflow любой ветки этого репозитория | [GitHub: environments](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments) | разделение ключей «чтение для PR / запись для `stage`» защищает от ошибки, не от участника с правом записи; ворота — что в репозитории пишет только владелец |

### Q18. Доступность с GitHub-hosted раннеров

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Вне РФ (локальная машина): `openapi.json` — 200, `/api/v1/me` без ключа — 401 (TTFB ~2–3,5 с, соединение ~0,7 с), S3 `:6780` — 200; nginx 1.31.1. Географических ограничений в документации портала нет; ограничение по IP — только опция ключа | `curl` 2026-10-07; OpenAPI | API, скорее всего, доступен с Azure; задержка ~3 с на запрос — учесть в таймаутах |
| Входящий SSH из-за рубежа к серверам в РФ: на форумах 2026 — сообщения о блокировках ТСПУ отдельных зарубежных адресов и о проблемах порта 22; официальных данных нет | [ntc.party](https://ntc.party/) (форум, только подсказка); новости 08.2026 | риск выкатки; проверка первым прогоном CI; запасные пути — другой порт SSH или самостоятельный раннер в РФ (В3) |
| Проверить с самого раннера GitHub без пуша в репозиторий нельзя | — | первая job CI — дымовая: `GET /me`, `GET /tenant`, `ssh -o ConnectTimeout=10` к серверу |

### Выводы для спеки (дополнение)

- **В11. IaC — скрипт bash + curl + jq против портального API A2 (`plan` / `apply`), желаемое состояние — файл в
  репозитории; `Mastercard/restapi` и OpenTofu не используются.** Заменяет В1. Скрипт: `GET /me` → справочники
  (`/images`, `/tariffs`, `/resources`, `/ssh-keys`) по именам → поиск ресурсов по имени/`hostname` в проекте →
  `plan` (что создать, что изменить, что расходится, цена `POST /orders/calculate`) → `apply` (создать недостающее, ждать
  `active`, обработка `429`, без слепых повторов `POST`). Неизменяемые поля ВМ (тариф, образ) в `plan` — «расхождение,
  нужна замена», заменой `apply` по умолчанию не занимается. → Q14.
- **В12. Файла состояния нет; одна выкатка — `concurrency` (`deploy-prod`, без отмены); аудит — `plan` комментарием
  к PR и артефактом прогона.** Заменяет В2 в части state; S3 A2 (RGW) остаётся для архива и бэкапов. → Q17.
- **В13. Том данных — отдельный диск `POST /volumes`, подключение `attach`; удаление ВМ — только с
  `delete_volumes=false`. Публичный IP привязан к ВМ и не резервируется → пересоздание ВМ меняет адрес шлюза у
  потребителя.** → Требования: адрес — выход `plan`/`apply` и параметр потребителя; пересоздание ВМ не входит в
  обычную выкатку. → Q14.
- **В14. TLS по IP — Caddy 2.11.7 + Let's Encrypt, профиль `shortlived` (160 ч), HTTP-01/TLS-ALPN-01; хранилище Caddy
  — на томе данных; HTTP без TLS запрещён.** Заменяет В5 в части TLS по домену. Оповещение «сертификат < 72 ч»
  обязательно. Запасной путь — `tls internal` с закреплением корня у `neral-reports`. Переход на домен позже — смена
  адреса сайта в Caddyfile. → Q15.
- **В15. Первичная настройка — идемпотентный `bootstrap.sh` по SSH: `cloud-init status --wait`, `DPkg::Lock::Timeout`,
  шаги «проверить → сделать», ключ хоста — из `GET /servers/{id}/console-log` (без `StrictHostKeyChecking=no`);
  shellcheck + shfmt + bats в CI; локально — ВМ Incus.** Заменяет В5 в части cloud-init. Приёмка — повторный прогон
  без изменений. → Q16.
- **В16. Ключи: API A2 — два ключа с проектом `llm-gateway` и сроком (чтение — для PR, запись с `orders:create` — для
  выкатки), без `allowed_ips`; SSH-ключ и секретный ключ S3 — вручную владельцем из кабинета в секреты GitHub.** На
  GitHub Free разделение ключей — защита от ошибки, не от злоумышленника. Срок ключа — повод для оповещения о ротации
  (`GET /me` отдаёт `expires_at`). → Q14, Q17.
- **В17. Доступность: портальный API отвечает снаружи РФ (~3 с на запрос), с IP GitHub не проверено; входящий SSH
  из-за рубежа — риск ТСПУ.** Первая job CI — дымовая проверка API и SSH; при отказе — самостоятельный раннер в РФ
  (В3). → Q18.

### Не подтверждено (дополнение)

- Есть ли в каталоге A2 Ubuntu 24.04 и Debian 13 — `GET /images` требует ключ; на сайте и в вики списка нет.
- Сохраняется ли публичный IP при `reinstall` и теряется ли при удалении/пересоздании ВМ (гипотеза: при пересоздании
  меняется); переживает ли подключённый дополнительный диск `reinstall`.
- Значение `delete_volumes` по умолчанию; синхронен ли `attach` (ответ «Диск подключён» — гипотеза: да).
- Печатают ли образы A2 ключи хоста в `console-log` (зависит от cloud-init в образе) и не маскирует ли их портал.
- Отдаётся ли `hostname` в списке `GET /servers` (в схеме `ServerResource` есть, в примерах не проверено) — от этого
  зависит поиск ВМ без `name`.
- Время от `POST /servers` до `active` и SSH; поведение при `not_paid`.
- Доступность API и SSH с IP Azure (GitHub-hosted) и блокировки ТСПУ для входящего SSH — только косвенно.
- Расхождение имён поля типа диска: `volume_type` (строка) в `POST /volumes` и `volume_type_id` в `extra_disks`.
- Практика структуры bash-скриптов (Q16, строка 4) — общая практика без первоисточника; проверяется приёмочным тестом.

### Источники (дополнение)

Дата обращения для всех — 2026-10-07.

- [A2 Cloud API (OpenAPI v1)](https://my.a2-cloud.ru/docs/api), [openapi.json](https://my-api.a2-cloud.ru/openapi.json) — прочитан целиком
- [Mastercard/terraform-provider-restapi](https://github.com/Mastercard/terraform-provider-restapi)
- [Let's Encrypt: 6-day and IP GA](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability.html),
  [first IP certificate](https://letsencrypt.org/2025/07/01/issuing-our-first-ip-address-certificate.html),
  [rate limits](https://letsencrypt.org/docs/rate-limits/)
- [Caddy: tls](https://caddyserver.com/docs/caddyfile/directives/tls), [automatic HTTPS](https://caddyserver.com/docs/automatic-https),
  [issue #7399](https://github.com/caddyserver/caddy/issues/7399), [issue #7441](https://github.com/caddyserver/caddy/issues/7441),
  [Caddy PKI](https://www.mintlify.com/caddyserver/caddy/modules/pki)
- [httpx: SSL](https://www.python-httpx.org/advanced/ssl/)
- [Launchpad #1693361: cloud-init и dpkg lock](https://launchpad.net/bugs/1693361),
  [kitemetric: dpkg lock](https://kitemetric.com/blogs/resolve-ubuntu-dpkg-lock-contention-a-comprehensive-guide),
  [Launchpad #893400: host keys в консоль](https://launchpad.net/bugs/893400),
  [cloud-init коммит](https://opendev.org/x/cloud-init/commit/efda2350a9d72469ea0e6b9d1f27427435e5d66c)
- [shellcheck](https://github.com/koalaman/shellcheck), [mvdan/sh](https://github.com/mvdan/sh), [bats-core](https://github.com/bats-core/bats-core),
  [Incus](https://github.com/lxc/incus), [multipass](https://github.com/canonical/multipass), [jq](https://github.com/jqlang/jq)
- [GitHub: concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency),
  [retention](https://docs.github.com/en/organizations/managing-organization-settings/configuring-the-retention-period-for-github-actions-artifacts-and-logs-in-your-organization)
- [ntc.party: блокировки ТСПУ](https://ntc.party/) — форум, только как подсказка

## Дополнение 2026-10-07: миграции базы

Собрано 2026-10-07 (веб-поиск и чтение страниц; GitHub API — релизы, лицензии, `go.mod` и исходники библиотек на
тегах; OSV.dev — уязвимости). Повод — замечание владельца: в спеке 0.4 нет процесса выкатки изменений схемы. Контекст:
Go 1.27 + `pgx`, Postgres 18 в compose, один экземпляр шлюза, выкатка по вливу в `stage` с автоматическим откатом образа
(R15, R17), бэкапов нет; будущие таблицы `request`, `payload`, `trace` секционированы по дням (разделы создаёт шлюз,
3 дня вперёд), `usage_daily`, `archive` — бессрочно.

### Вопросы

- Q19. Чем выкатывать миграции: свой мигратор (`embed` + таблица версий + `pg_advisory_lock`) или goose /
  golang-migrate / Atlas / tern — версии, сопровождение, лицензии, зависимости, уязвимости.
- Q20. Где запускать: отдельный шаг до старта новой версии или при старте приложения; что при одном экземпляре.
- Q21. Откат: forward-only или down-миграции; expand/contract и автоматический откат образа; транзакционный DDL, что
  нельзя в транзакции; `lock_timeout` / `statement_timeout`; блокировки.
- Q22. Миграции при секционировании по дням: что в миграции, что в коде; что наследуют разделы в Postgres 18.
- Q23. Защита данных без бэкапов: снимок перед миграцией; проверки миграций в CI (чистая база, прошлая схема, дрейф).

### Q19. Инструмент миграций

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| **goose** v3.28.0 (2026-09-02), MIT, ~11,5 тыс. звёзд, коммиты 2026-10. API `Provider`: `fs.FS` (`embed`), `WithSessionLocker` (Postgres — `pg_try_advisory_lock`), `WithAllowOutofOrder`, `WithIsolateDDL`; файл — в одной транзакции, `-- +goose NO TRANSACTION` — для `CREATE INDEX CONCURRENTLY`. Ядро тянет `database/sql` (с `pgx` — через `pgx/v5/stdlib`), `sethvargo/go-retry`, `go.uber.org/multierr`, `mfridman/interpolate`; в `go.mod` модуля — драйверы MySQL, ClickHouse, MSSQL, SQLite и др. (в бинарь не попадают, в граф модулей — да) | GitHub API, тег v3.28.0: `go.mod`, `provider_options.go`, `lock/postgres.go`; [аннотации](https://pressly.github.io/goose/documentation/annotations/) | лучший из готовых; цена — 3–4 новых модуля и `database/sql` рядом с `pgx` |
| Поведение goose, когда в базе версия **новее**, чем в бинаре: новых нет → ничего не применяется, ошибки нет | `internal/gooseutil/resolve.go`, `UpVersions` (v3.28.0) | совместим с откатом образа (R17) |
| **golang-migrate** v4.20.1 (2026-09-09; прошлый релиз — 2025-11), MIT, ~19 тыс. звёзд, 493 открытых issue; `go.mod` — ~200 строк зависимостей; Postgres — `pg_advisory_lock`; при сбое база помечается `dirty`, дальше — только ручной `force`; драйвер `pgx/v5` не оборачивает файл в `BEGIN` (транзакционность — только неявная у многооператорного запроса) | GitHub API; [FAQ](https://github.com/golang-migrate/migrate/blob/master/FAQ.md); `database/pgx/v5/pgx.go` v4.20.1 | не подходит: при базе новее бинаря `up` падает (`readUp` → `versionExists`) — ломает автооткат; ручной `force` при сбое |
| **tern** v2.4.3 (2026-08-23), MIT, автор `pgx` (jackc), ~1,3 тыс. звёзд; пакет `migrate` на `pgx` напрямую, `pg_advisory_lock`, транзакция на файл, `---- tern: disable-tx ----`; тянет `Masterminds/sprig/v3` (шаблоны) и с ним ~8 транзитивных модулей | GitHub API: `go.mod`, `migrate/migrate.go` | не подходит: при версии в базе больше числа миграций — `BadVersionError` (ломает автооткат); `sprig` — лишние зависимости |
| **Atlas** v1.3.0 (2026-08-02): Community — Apache-2.0, обычный бинарь — под Atlas MSA (проприетарные функции). В Community нет `migrate down`, `migrate lint`, `migrate test`, обнаружения дрейфа | [Atlas Community Edition](https://atlasgo.io/community-edition) | избыточен: отдельный бинарь, ценные функции — в платной сборке |
| Малые библиотеки «только stdlib + `pgx`» (напр. `adlio/pgxschema`, MIT, advisory lock, `embed`) — 2 звезды, один автор | GitHub API (2026-07) | не брать: риск сопровождения выше, чем у своего кода того же объёма |
| Уязвимости: по goose, golang-migrate, tern, Atlas, sprig в OSV записей нет. У `pgx` v5 — GO-2026-4771/4772 (исправлено в 5.9.0) и GO-2026-5004, SQL-инъекция через `$`-строки (исправлено в 5.9.2); текущая — v5.11.0 (2026-09-07) | [OSV.dev](https://osv.dev/) (2026-10-07) | закрепить `pgx` ≥ 5.9.2, лучше 5.11 |
| Свой мигратор: каталог `migrations/*.sql` в `embed.FS`, таблица `schema_migrations(version, name, sha256, applied_at)`, сессионный `pg_advisory_lock`, файл — в транзакции с `SET LOCAL lock_timeout`, пометка «без транзакции» — общий приём всех четырёх инструментов выше | исходники goose, tern, golang-migrate | ~150–200 строк на `pgx`, без новых зависимостей; поведение при откате и контрольные суммы — наши |

### Q20. Где запускать

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Против миграций при старте приложения: каждый экземпляр пытается мигрировать; приложению нужны права владельца схемы | [Andrew Lock, 2020-10-13](https://andrewlock.net/deploying-asp-net-core-applications-to-kubernetes-part-7-running-database-migrations/) | при одном экземпляре первый довод слаб (и закрыт advisory lock), второй — в силе |
| Практика 2026 — отдельный шаг до выкатки (job / init-контейнер) с advisory lock | [OneUptime, 2026-02-09](https://oneuptime.com/blog/post/2026-02-09-database-migration-jobs-before-rollouts/view); [Atlas: init container](https://atlasgo.io/guides/deploying/k8s-init-container) | — |
| Compose: `depends_on.condition: service_completed_successfully` — зависимый сервис стартует после успешного завершения одноразового | [Compose file: services](https://docs.docker.com/reference/compose-file/services/) | возможно, но порядок «снимок → миграция → `up` → откат» удобнее вести в `deploy.sh` |

### Q21. Откат, транзакции, блокировки

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Expand / migrate / contract: несовместимое изменение — в три выкатки; на каждом шаге старая и новая версия кода работают с одной схемой | [Fowler, ParallelChange, 2014](https://martinfowler.com/bliki/ParallelChange.html); [Redgate: avoid rollbacks](https://www.red-gate.com/blog/how-to-avoid-rollbacks-in-database-devops/) | правило: миграция релиза N совместима с кодом N−1 — тогда откат образа (R17) безопасен без down-миграций |
| DDL в Postgres транзакционен, кроме операций с базами и табличными пространствами | [PG wiki: Transactional DDL](https://wiki.postgresql.org/wiki/Transactional_DDL_in_PostgreSQL:_A_Competitive_Analysis) | провал миграции в транзакции — схема не меняется, «грязного» состояния нет |
| Нельзя в транзакции: `CREATE INDEX CONCURRENTLY` (при сбое оставляет `INVALID` индекс — удалить и повторить), `DETACH PARTITION CONCURRENTLY` | [PG 18: CREATE INDEX](https://www.postgresql.org/docs/18/sql-createindex.html); [ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html) | пометка «без транзакции» в мигратор, такая миграция — один оператор, идемпотентна (`IF NOT EXISTS`) |
| `ALTER TABLE` по умолчанию берёт `ACCESS EXCLUSIVE`; ожидающий его DDL блокирует все последующие запросы к таблице (очередь блокировок). Лечение — короткий `lock_timeout` и повтор с отступом | [PG 18: ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html); [postgres.ai, 2021-09-23](https://postgres.ai/blog/20210923-zero-downtime-postgres-schema-migrations-lock-timeout-and-retries); [Xata: lock queue](https://xata.io/blog/migrations-and-exclusive-locks) | `SET LOCAL lock_timeout` (секунды), повтор файла N раз; `statement_timeout` — на всю миграцию |
| `lock_timeout`, `statement_timeout`, `transaction_timeout` не рекомендуется задавать в `postgresql.conf` — влияют на все сессии | [PG 18: client config](https://www.postgresql.org/docs/18/runtime-config-client.html) | задавать в сессии мигратора |
| `ADD COLUMN` с неизменчивым `DEFAULT` — без перезаписи; смена типа — перезапись таблицы и индексов; `ADD CONSTRAINT … NOT VALID` + `VALIDATE` (под `SHARE UPDATE EXCLUSIVE`); в PG 18 — `NOT VALID` для `NOT NULL` и для внешних ключей на секционированных таблицах | [PG 18: ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html); [PG 18 release notes](https://www.postgresql.org/docs/18/release-18.html) | список «безопасных» и «опасных» операций — в `docs/` миграций |
| Down-миграции у Atlas — только в платной сборке; в Rails часть изменений объявлена необратимой | [Atlas CE](https://atlasgo.io/community-edition); [Rails guides](https://guides.rubyonrails.org/active_record_migrations.html) | forward-only: исправление — новой миграцией вперёд |

### Q22. Секционирование по дням

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Индексы, ограничения и пользовательские строчные триггеры родителя клонируются на новый раздел; `CHECK` и `NOT NULL` наследуются всегда; identity не наследуется; столбцы раздела строго совпадают с родителем | [PG 18: CREATE TABLE](https://www.postgresql.org/docs/18/sql-createtable.html); [PG 18: partitioning](https://www.postgresql.org/docs/18/ddl-partitioning.html) | миграция меняет только родителя — разделы (и будущие) получают изменение сами |
| `ADD COLUMN`, `SET DEFAULT`, смена типа на родителе распространяются на разделы; первичный / уникальный ключ обязан включать ключ секционирования | [PG 18: ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html); [partitioning](https://www.postgresql.org/docs/18/ddl-partitioning.html) | смена типа столбца на `payload` — перезапись всех разделов: только через expand/contract |
| `CREATE INDEX CONCURRENTLY` на секционированной таблице не поддерживается; приём — `CREATE INDEX … ON ONLY` родителя, `CONCURRENTLY` на каждом разделе, `ALTER INDEX … ATTACH PARTITION` | [PG 18: CREATE INDEX](https://www.postgresql.org/docs/18/sql-createindex.html) | новый индекс на `request`/`trace` — многошаговая миграция без транзакции |
| `CREATE TABLE … PARTITION OF` и `DROP TABLE` раздела берут `ACCESS EXCLUSIVE` на родителя; `ATTACH PARTITION` и `DETACH … CONCURRENTLY` — `SHARE UPDATE EXCLUSIVE` | [PG 18: CREATE TABLE](https://www.postgresql.org/docs/18/sql-createtable.html); [ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html) | ежедневное создание разделов шлюзом и миграция борются за блокировку родителя: обоим — `lock_timeout`; разделы — заранее (3 дня), удаление — через `DETACH CONCURRENTLY` |

### Q23. Снимок перед миграцией и проверки в CI

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| GitLab (Omnibus) по умолчанию делает бэкап базы перед установкой новой версии; отключение — файлом `/etc/gitlab/skip-auto-backup` | [GitLab: upgrade package](https://docs.gitlab.com/update/package/) (2026-10-07) | прецедент «снимок перед миграцией» у зрелого продукта |
| `pg_dump` даёт согласованный снимок без блокировки читателей и писателей, но держит `ACCESS SHARE` на объектах до конца — DDL с `ACCESS EXCLUSIVE` встанет в очередь; `--exclude-table-data` по шаблону; `-Fc` — сжатый формат | [PG 18: pg_dump](https://www.postgresql.org/docs/18/app-pgdump.html) | снимок строго до миграции, не параллельно; со схемой и бессрочной частью, без данных `request`/`payload`/`trace` (10-дневный хвост; потеря — осознанная цена, решение владельца) |
| Схему как файл держат в репозитории и сверяют (Rails `structure.sql`); дрейф ловят сравнением `pg_dump --schema-only` с эталоном или инструментами (Atlas — платно, pgmold, pg-schema-diff) | [Rails guides](https://guides.rubyonrails.org/active_record_migrations.html); [pg_dump](https://www.postgresql.org/docs/18/app-pgdump.html); [pgmold](https://docs.rs/crate/pgmold/0.33.5) | CI: миграции на чистом Postgres 18 → `pg_dump --schema-only` → сравнить с `migrations/schema.sql` в репозитории; вторая проверка — применить новые миграции на схеме из `main`/прошлого тега |

### Выводы для спеки (дополнение 2)

- **В18. Свой мигратор в шлюзе (`gateway -migrate`), без новых зависимостей; запасной вариант — goose v3.28.**
  `migrations/NNNN_<имя>.sql` в `embed.FS`; таблица `schema_migrations(version, name, sha256, applied_at)`; сессионный
  `pg_advisory_lock`; файл — одна транзакция; пометка «без транзакции» для `CONCURRENTLY`; изменённый уже применённый
  файл (другая `sha256`) — отказ. Версия в базе **новее** бинаря — не ошибка (предупреждение в лог и `/health`), иначе
  ломается автооткат. golang-migrate и tern отвергнуты именно за ошибку в этом случае, Atlas — за платную сборку.
  → Требование R (мигратор), критерий приёмки «откат образа при базе новее — шлюз стартует». → Q19, Q21.
- **В19. Миграции — отдельный шаг `deploy.sh` до `compose up`: `-migrate -status` → (есть новые) снимок → `docker
  compose run --rm gateway -migrate` → `up` → дымовые проверки.** Провал миграции — выкатка красная, старая версия
  продолжает работать (DDL откатился транзакцией). Не при старте приложения: шаг виден в логе CI, снимок делается до
  него, у рабочей роли шлюза позже можно отнять права DDL. → Q20.
- **В20. Forward-only + правило совместимости: миграция релиза N обязана работать с кодом N−1** (expand/contract;
  удаление и переименование — через две выкатки). Тогда откат образа по R17 не трогает базу; down-миграций нет. Каждой
  миграции — `SET LOCAL lock_timeout` (порядок секунд) с повтором и `statement_timeout`; смена типа столбца на
  секционированных таблицах и индексы на них — только многошаговым приёмом (Q22). → Новое требование к ревью PR
  (список опасных операций), риск в разделе 4. → Q21, Q22.
- **В21. Секционированные таблицы: родитель, индексы, ограничения — миграцией; разделы — кодом шлюза (шаг 2 плана),
  тоже под `lock_timeout`.** Изменения родителя наследуются разделами, кроме identity и параметров, заданных разделу
  отдельно. Создание раздела берёт `ACCESS EXCLUSIVE` на родителя — конкурент миграции; удаление — `DETACH …
  CONCURRENTLY`. В этой задаче таблиц ещё нет: нужен только каркас мигратора и первая миграция (`schema_migrations`).
  → Q22.
- **В22. Снимок перед миграцией: `pg_dump -Fc` без данных секционированных таблиц, только когда есть новые миграции,
  в `/srv/gateway/backup/`, хранить 3 последних; провал снимка — выкатка останавливается до миграции.** CI: миграции на
  чистом Postgres 18 + сверка `pg_dump --schema-only` с `migrations/schema.sql`; повторный прогон — без изменений;
  применение поверх схемы прошлого `stage`. Это не заменяет регулярный бэкап (снимок на том же диске). → Q23.

### Не подтверждено (дополнение 2)

- Длительность `pg_dump` бессрочной части и место под 3 снимка — объёмов ещё нет; оценить на шаге 1–3.
- Наследуется ли разделами `COMPRESSION lz4`, заданный столбцу родителя, и параметры хранения (`WITH (…)`) —
  в документации PG 18 явного ответа не найдено; опора — `default_toast_compression=lz4` (R9), проверить тестом.
- Порог `lock_timeout` для нашего профиля (postgres.ai приводит 50 мс в примере, обзоры — «до 2 с») — гипотеза
  «1–3 с, 5 повторов», подобрать замером.
- Что `compose up` после завершённого одноразового сервиса не нарушает R16 (повторная выкатка без пересоздания) —
  не проверено; при шаге в `deploy.sh` (`run --rm`) вопрос снимается.
- Объём своего мигратора «150–200 строк» — оценка по исходникам tern/goose, не замер.

### Источники (дополнение 2)

Дата обращения для всех — 2026-10-07.

- [pressly/goose](https://github.com/pressly/goose) v3.28.0, [аннотации](https://pressly.github.io/goose/documentation/annotations/)
- [golang-migrate/migrate](https://github.com/golang-migrate/migrate) v4.20.1, [FAQ](https://github.com/golang-migrate/migrate/blob/master/FAQ.md)
- [jackc/tern](https://github.com/jackc/tern) v2.4.3; [jackc/pgx](https://github.com/jackc/pgx) v5.11.0
- [Atlas Community Edition](https://atlasgo.io/community-edition), [ariga/atlas](https://github.com/ariga/atlas) v1.3.0
- [adlio/pgxschema](https://github.com/adlio/pgxschema)
- [OSV.dev](https://osv.dev/): GO-2026-4771, GO-2026-4772, GO-2026-5004
- PostgreSQL 18: [partitioning](https://www.postgresql.org/docs/18/ddl-partitioning.html),
  [CREATE TABLE](https://www.postgresql.org/docs/18/sql-createtable.html), [CREATE INDEX](https://www.postgresql.org/docs/18/sql-createindex.html),
  [ALTER TABLE](https://www.postgresql.org/docs/18/sql-altertable.html), [client config](https://www.postgresql.org/docs/18/runtime-config-client.html),
  [pg_dump](https://www.postgresql.org/docs/18/app-pgdump.html), [release 18](https://www.postgresql.org/docs/18/release-18.html)
- [PG wiki: Transactional DDL](https://wiki.postgresql.org/wiki/Transactional_DDL_in_PostgreSQL:_A_Competitive_Analysis)
- [postgres.ai: lock_timeout and retries](https://postgres.ai/blog/20210923-zero-downtime-postgres-schema-migrations-lock-timeout-and-retries),
  [Xata: schema changes and the lock queue](https://xata.io/blog/migrations-and-exclusive-locks)
- [Fowler: ParallelChange](https://martinfowler.com/bliki/ParallelChange.html),
  [Redgate: avoid rollbacks](https://www.red-gate.com/blog/how-to-avoid-rollbacks-in-database-devops/)
- [Andrew Lock: running database migrations](https://andrewlock.net/deploying-asp-net-core-applications-to-kubernetes-part-7-running-database-migrations/),
  [OneUptime: migration jobs before rollouts](https://oneuptime.com/blog/post/2026-02-09-database-migration-jobs-before-rollouts/view),
  [Atlas: init container](https://atlasgo.io/guides/deploying/k8s-init-container)
- [Docker Compose: services, depends_on](https://docs.docker.com/reference/compose-file/services/)
- [GitLab: upgrade package, auto-backup](https://docs.gitlab.com/update/package/)
- [Rails: Active Record migrations](https://guides.rubyonrails.org/active_record_migrations.html), [pgmold](https://docs.rs/crate/pgmold/0.33.5)
