# service-contract — актуальная практика

Собрано 2026-10-09 (WebFetch официальной документации и исходного кода, GitHub API релизов, чтение `reports` `main`
и `reports-llm` `docs/infra-deploy`). Для спеки `tasks/service-contract/spec.md`.

Переиспользовано, не повторялось: `reports-llm` `docs/infra-deploy:tasks/infra-deploy/research.md` — Q6 (Caddy 2.11.7,
SSE, обрыв потоков в 2.11.6), Q11 (Compose profiles, `-f`), Q12 (дымовая `curl --fail` без `-k`), В17 (доступность
машины с раннеров GitHub — риск); `reports` `main:tasks/reports-service/research.md` — стек `uvicorn` + `starlette` (В2).

## Вопросы
- Q1. Как self-hosted PaaS на одной машине (Kamal 2 / kamal-proxy, Dokku, CapRover; 12-factor) формулируют контракт
  приложения с платформой; что минимально нужно нам.
- Q2. Порт сервиса только на `127.0.0.1` при входе в сети хоста: подводные камни Docker; какой адрес видит контейнер;
  безопасно ли `FORWARDED_ALLOW_IPS="*"`.
- Q3. Caddy 2.11 `reverse_proxy`: заголовки `X-Forwarded-*`, `trusted_proxies`, SSE, таймауты; версия.
- Q4. Как сервис объявляет публичные пути общему входу: метки, файл-фрагмент, ручная таблица.
- Q5. Значения площадки в CI сервиса: `vars` против `secrets`, уровни, `gh variable set`, лимиты.
- Q6. Compose: убрать сервис или публикацию портов в оверлее — слияние, `!reset` / `!override`, profiles.
- Q7. Дымовая проверка после выкатки: публичный URL с раннера против `127.0.0.1` на хосте.

## Ответы

### Q1. Контракт приложения с платформой
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| 12-factor: приложение самодостаточно, отдаёт HTTP, привязываясь к порту; «контракт со средой исполнения — привязка к порту» | [12factor: port binding](https://12factor.net/port-binding) | ядро контракта — порт, остальное (TLS, домен) даёт площадка |
| Kamal 2 (`kamal` v2.12.0, `kamal-proxy` v0.10.2): `proxy.host`/`hosts`, `app_port` (по умолчанию 80), `healthcheck.path` (по умолчанию `/up`, раз в 1 с, таймаут 5 с, до таймаута выкатки), `ssl`, `forward_headers`, `response_timeout`, `buffering`; тома и `env` (clear/secret) — в `deploy.yml` | [Kamal: proxy](https://kamal-deploy.org/docs/configuration/proxy/); GitHub API 2026-10-09 | поля «домен, порт приложения, путь проверки здоровья, таймаут ответа, буферизация» — обязательный минимум и у нас |
| Dokku: приложение обязано слушать `$PORT`; проверки — `app.json` `healthchecks.web` (`path` по умолчанию `/`, `attempts` 3, `timeout` 5 с, порт по умолчанию 5000); без проверки — только «процесс жив» ~10 с; домен `<app>.<корневой домен>`; миграции — `predeploy`/`release` в образе, сбой валит выкатку | [Dokku: deployment](https://dokku.com/docs/deployment/application-deployment/); [zero-downtime checks](https://dokku.com/docs/deployment/zero-downtime-deploys/); [deployment tasks](https://dokku.com/docs/advanced-usage/deployment-tasks/) | миграции и проверка здоровья — ответственность сервиса, площадка лишь вызывает/опрашивает; совпадает с решением «механизм выкатки — в CI сервиса» |
| CapRover: `captain-definition` (`schemaVersion: 2`, Dockerfile или образ); порт контейнера, постоянные каталоги, переменные — настройки приложения в панели, не в репозитории | [captain-definition](https://caprover.com/docs/captain-definition-file.html); [app configuration](https://caprover.com/docs/app-configuration.html) | значения площадки живут у платформы, сервис их только читает — как наш замысел с переменными CI |
| Общее у всех: платформа гарантирует TLS, домен, маршрут, перезапуск; приложение — порт, путь здоровья, stateless-процесс, данные только в объявленных томах | сводка по строкам выше | минимум контракта: **порт** (на `127.0.0.1`), **домен / внешний URL**, **путь здоровья**, **публичные пути**, **каталог данных**, **имя проекта compose**, **доступ выкатки** |

### Q2. Порт на `127.0.0.1`, адрес клиента, `FORWARDED_ALLOW_IPS`
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Публикация по умолчанию — на все адреса (`0.0.0.0`, `[::]`), «небезопасно по умолчанию»; адрес `127.0.0.1` в `ports` — порт доступен только с хоста | [Docker: port publishing](https://docs.docker.com/engine/network/port-publishing/) (2026-10) | в контракте: `ports: ["127.0.0.1:<порт>:<порт контейнера>"]`, иная форма запрещена |
| До Docker **28.0.0** порт на `127.0.0.1` был доступен хостам того же L2-сегмента (moby#45610) | там же | на машине — Docker ≥ 28 (актуальный — 29.9.0, 2026-10-08); проверку версии — в проверку площадки devops, не сервиса |
| Docker перехватывает трафик опубликованных портов в таблице `nat` до цепочек `ufw` — правила `ufw` для них не действуют | [Docker: packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/) | защита — только привязка к `127.0.0.1` и облачная группа (уже так в `servers/a2-demo/README.md`) |
| Соединение на опубликованный loopback-порт обслуживает `docker-proxy` (userland-proxy, по умолчанию включён); контейнер видит адрес шлюза своей сети (`172.x.0.1`), а не `127.0.0.1`; шлюз зависит от сети compose-проекта | [ipspace: userland proxy](https://blog.ipspace.net/kb/DockerSvc/40-userland-proxy/) (Docker 19.03, старый замер); [Docker forum](https://forums.docker.com/t/how-to-get-real-ip-from-user-in-container-not-http-using-docker-bridge-networking-mode/136869) | значение по умолчанию uvicorn (`127.0.0.1`) **не сработает**: прокси не будет признан доверенным, лимит `public` увидит один адрес шлюза на всех клиентов |
| uvicorn 0.54.0 (в `requirements.lock` reports): `--forwarded-allow-ips` по умолчанию `$FORWARDED_ALLOW_IPS`, иначе `127.0.0.1`, `::1`; принимает адреса и сети (CIDR); `*` — доверять всем | [uvicorn settings](https://raw.githubusercontent.com/encode/uvicorn/master/docs/settings.md) | можно задать подсеть шлюза сети проекта вместо `*` |
| `ProxyHeadersMiddleware`: заголовки берутся, только если прямой пир доверен; при списке — `X-Forwarded-For` проходится справа налево до первого недоверенного; **при `*` берётся крайний левый** элемент | [proxy_headers.py](https://raw.githubusercontent.com/encode/uvicorn/master/uvicorn/middleware/proxy_headers.py) (master, 2026-10) | с `*` подмена возможна, если перед сервисом окажется прокси, дописывающий заголовок; с Caddy без `trusted_proxies` безопасно (см. Q3), но держится на настройке чужого репозитория |

### Q3. Caddy 2.11 `reverse_proxy`
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Последний релиз — v2.11.7 (2026-10-03); на A2 вход — `caddy:2.11.7-alpine` | GitHub API 2026-10-09; `servers/a2-demo/edge/compose.yaml` | версия актуальна; 2.11.6 рвал SSE через 60 с (infra-deploy Q6) — нижняя граница 2.11.7 |
| Caddy выставляет `X-Forwarded-For`, `-Proto`, `-Host`. Если клиент **не** из `trusted_proxies`, `X-Forwarded-For` **заменяется** адресом клиента (входящее значение отбрасывается), `-Proto` и `-Host` — из самого запроса | [reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy); [reverseproxy.go `addForwardedHeaders`](https://raw.githubusercontent.com/caddyserver/caddy/master/modules/caddyhttp/reverseproxy/reverseproxy.go) | при текущем Caddyfile (без `trusted_proxies`) сервис получает `X-Forwarded-For` из одного адреса — подделать его клиент не может. Контракт: площадка не включает `trusted_proxies` (или сообщает об этом сервисам) |
| `trusted_proxies` — глобальная опция `servers`; `trusted_proxies_strict` (с v2.8) — разбор справа налево; по умолчанию учитывается только `X-Forwarded-For` | [Caddy: global options](https://caddyserver.com/docs/caddyfile/options) | понадобится только при CDN перед машиной — тогда контракт меняется версией |
| `flush_interval -1` — без буферизации; `text/event-stream` и неизвестный `Content-Length` сбрасываются сразу и без него | [reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) | `flush_interval -1` — оставить явным (как сейчас); сервис обязан отдавать потоки с `text/event-stream` |
| Таймауты транспорта `http`: `dial_timeout` 3 с; `read_timeout`, `write_timeout`, `response_header_timeout` — без таймаута; `stream_timeout` — нет; `stream_close_delay` — 0 (потоки рвутся при `caddy reload`) | там же | в контракт: «прокси не ограничивает длительность ответа и потока»; потоки SSE рвутся при перезагрузке конфига входа — сервис/клиент обязаны переподключаться; на площадке можно задать `stream_close_delay` |
| Активная проверка: `health_uri` (интервал 30 с, таймаут 5 с, ждёт `200`) | там же | необязательно; путь здоровья из контракта годится и для неё |

### Q4. Как сервис объявляет публичные пути
| Вариант | Источник (дата / версия) | Плюсы / минусы для 3 сервисов и одного владельца |
| --- | --- | --- |
| Метки контейнеров: `caddy-docker-proxy` v2.13.1 (2026-07-02) — метки `caddy.*` → Caddyfile, перезагрузка по событиям Docker | [caddy-docker-proxy](https://github.com/lucaslorentz/caddy-docker-proxy) | **минус:** нужен `docker.sock` у входа; апстримы — только контейнеры в его ingress-сетях (противоречит «сеть хоста, `127.0.0.1`, сервисы не входят в чужие сети»); другой образ вместо официального Caddy. Не подходит |
| Метки Traefik (`docker` provider) | [Traefik: docker provider](https://doc.traefik.io/traefik/reference/install-configuration/providers/docker/) | сама документация: доступ к Docker API без ограничений — риск захвата хоста, рекомендует socket proxy; замена Caddy — переделка входа. Не подходит |
| Файл-фрагмент сервиса: `import sites/*.caddy` во входе, фрагмент кладёт выкатка сервиса; пустой glob — не ошибка | [Caddy: import](https://caddyserver.com/docs/caddyfile/directives/import) | **плюс:** пути рядом с кодом; **минус:** сервис снова знает про Caddy и TLS-вход, а выкатка получает право менять общий вход (ошибка фрагмента роняет `caddy reload` для всех) — против решения владельца «сервис знает только контракт» |
| Ручная таблица в репозитории площадки (как сейчас: `README.md` + `Caddyfile` devops), сервис публикует список путей в своей спеке | `servers/a2-demo/edge/Caddyfile` | **плюс:** один владелец, 3 сервиса, правка путей редка; вход меняется только через ветку devops; нет сокета Docker. **Минус:** рассинхрон — лечится приёмочным тестом (публичный путь отвечает не 404, закрытый — 404) |

### Q5. Значения площадки в CI сервиса
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Переменные (`vars`) — «для нечувствительной конфигурации», **выводятся в логи без маскирования**; для паролей — `secrets` | [GitHub: variables (concepts)](https://docs.github.com/en/actions/concepts/workflows-and-actions/variables) | `vars`: домен, внешний URL, порт, каталог данных, имя проекта; `secrets`: адрес машины (IP — данные окружения, правило devops), ключи SSH, known_hosts, S3, пароли |
| Лимиты: переменная ≤ 48 КБ; 500 на репозиторий, 100 на окружение, 1000 на организацию; суммарно ≤ 256 КБ на прогон; приоритет окружение > репозиторий > организация; имена — буквы/цифры/`_`, без префикса `GITHUB_` | [GitHub: variables (reference)](https://docs.github.com/en/actions/reference/workflows-and-actions/variables) | лимиты не мешают; уровень — репозиторий (окружения GitHub для private-репо без ручного одобрения не нужны, infra-deploy В4) |
| `gh variable set NAME` — `--body`, иначе **из stdin**; `-e/--env`, `-f/--env-file` (dotenv, много сразу), `-R/--repo`, `--org`/`--visibility`/`--repos` | [gh variable set](https://cli.github.com/manual/gh_variable_set) | devops вносит значения одним вызовом `gh variable set -R <repo> -f <файл>` (по аналогии с `set-gh-secrets.py`); значения в аргументах не светятся |

### Q6. Compose: локально с Caddy, на сервере без
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `ports` сливаются по ключу `{ip, target, published, protocol}`: оверлей **дописывает** публикации, а не заменяет | [Compose: merge](https://docs.docker.com/reference/compose-file/merge/) | порты нельзя держать в базовом файле, если на сервере они другие |
| `!reset` — сбросить атрибут (`ports: !reset []`); `!override` — заменить целиком; `!override` требует Compose ≥ 2.24.4; удалить сервис оверлеем документация не позволяет | там же; поисковая выдача по той же странице | убрать `caddy` на сервере оверлеем нельзя — только не включать |
| Сервисы без `profiles` включены всегда; с профилем — только при `--profile`/`COMPOSE_PROFILES`; явный вызов профильного сервиса поднимает и его `depends_on` | [Compose: profiles](https://docs.docker.com/compose/how-tos/profiles/) | надёжнее всего: в базовом `compose.yaml` только сервис (без Caddy и без `ports`); Caddy, мониторинг и порты стенда — в `compose.local.yaml` (или профиль `local`); на сервере — `compose.prod.yaml` с одной публикацией `127.0.0.1:${PORT}` |
| Compose v5.6.0 (2026-10-02) | GitHub API | версия плагина на машине — не проверена (см. «Не подтверждено») |

### Q7. Дымовая проверка после выкатки
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Kamal: перед переключением трафика `kamal-proxy` опрашивает путь здоровья **контейнера напрямую**; Dokku — так же, до переключения | [Kamal: proxy](https://kamal-deploy.org/docs/configuration/proxy/); [Dokku checks](https://dokku.com/docs/deployment/zero-downtime-deploys/) | проверка на хосте `127.0.0.1:<порт>/health` ловит: контейнер не поднялся, не та версия (`version` = тег), не тот порт публикации |
| Внешняя проверка `curl --fail https://<домен>/health` без `-k` (infra-deploy Q12) | `reports-llm` research Q12 | ловит то, чего не видно с хоста: DNS, TLS-сертификат, маршрут и фильтр путей входа, рассинхрон таблицы путей (Q4) |
| Риск: доступность машины с раннеров GitHub не подтверждена (ТСПУ, infra-deploy В17) | `reports-llm` research В17 | внешняя проверка с раннера может падать не по вине выкатки → откат зря |

## Выводы для спеки
- **В1. Контракт — 7 полей, площадка их выдаёт, сервис только читает:** порт на `127.0.0.1`, домен и внешний URL,
  путь здоровья (ответ `200` с версией), список публичных путей, каталог данных, имя проекта compose, доступ выкатки
  (хост, пользователь, ключи). Площадка гарантирует TLS, маршрут по домену, отсутствие таймаутов ответа и буферизации
  потоков. → Раздел контракта в devops, таблица «домен / порт / каталог / пути». Основание: Q1 (Kamal, Dokku, 12-factor).
- **В2. `FORWARDED_ALLOW_IPS="*"` безопасен только вместе с условием площадки «вход не включает `trusted_proxies` и
  заменяет `X-Forwarded-For`»; без `*` и без явного значения сервис не увидит адрес клиента вовсе** — контейнер видит
  шлюз сети Docker (`docker-proxy`), а не `127.0.0.1`. Рекомендация: в контракт записать гарантию площадки про
  `X-Forwarded-For` (одно значение — адрес клиента) и оставить в сервисе `*` с комментарием-ссылкой на контракт;
  альтернатива — подсеть сети проекта (жёстче, но адрес сети — деталь Docker, которую сервис знать не должен). →
  Требование к reports, приёмочный тест: подделанный `X-Forwarded-For` от клиента не меняет адрес для лимита `public`.
  Основание: Q2, Q3 (код uvicorn и Caddy).
- **В3. Публичные пути — ручная таблица и Caddyfile в devops; сервис объявляет их в своей спеке; метки и фрагменты не
  брать.** Рассинхрон ловит приёмка через публичный URL. Основание: Q4.
- **В4. Значения площадки — `vars` репозитория (домен, URL, порт, каталог, проект), чувствительное и адрес машины —
  `secrets`; вносит devops через `gh variable set -f`.** Из workflow reports уходят зашитые `reports.neral.tech`,
  `/srv/reports`, `TLS_MODE`, `ACME_EMAIL`. Основание: Q5.
- **В5. Compose reports: базовый файл — без Caddy, мониторинга и `ports`; локальный стенд — оверлей/профиль с Caddy;
  серверный оверлей — одна строка `127.0.0.1:${PORT}:8080`.** `!reset` не нужен. Дымовая проверка — две: на хосте
  `127.0.0.1:${PORT}/health` (решает откат) и через публичный URL (сигнал, при недоступности раннера — не откат, а
  предупреждение). `check-host.sh` теряет `mountpoint` и домен; требование отдельного диска — забота площадки.
  Основание: Q6, Q7.

## Не подтверждено
- Адрес источника в контейнере при **выключенном** userland-proxy и в Docker 29: ожидание модели — тоже шлюз сети
  (MASQUERADE + `route_localnet`); свежего первоисточника не нашёл. Проверить замером на A2 (`docker compose exec …`
  лог `request.client.host`) — входит в приёмку.
- Версии Docker и compose-плагина на A2 — в README площадки не записаны; гипотеза: ≥ 28 и ≥ 2.24.4 (ставились из
  репозитория Docker 2026-10-09).
- Версия Compose, в которой появился `!reset` (известно лишь «`!override` — с 2.24.4»).
- Coolify не разбирался (Kamal, Dokku, CapRover дали согласованную картину).
- Документация Caddy не говорит прямо про замену `X-Forwarded-For` — вывод сделан по исходному коду `master`; для
  2.11.7 поведение то же — предположение (функция не менялась в заметках релизов, не перепроверено построчно).

## Источники
- [12factor: port binding](https://12factor.net/port-binding) — 2026-10-09
- [Kamal: proxy](https://kamal-deploy.org/docs/configuration/proxy/) — 2026-10-09
- [Dokku: application deployment](https://dokku.com/docs/deployment/application-deployment/),
  [zero-downtime checks](https://dokku.com/docs/deployment/zero-downtime-deploys/),
  [deployment tasks](https://dokku.com/docs/advanced-usage/deployment-tasks/) — 2026-10-09
- [CapRover: captain-definition](https://caprover.com/docs/captain-definition-file.html),
  [app configuration](https://caprover.com/docs/app-configuration.html) — 2026-10-09
- [Docker: port publishing](https://docs.docker.com/engine/network/port-publishing/),
  [packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/) — 2026-10-09
- [ipspace: Docker userland proxy](https://blog.ipspace.net/kb/DockerSvc/40-userland-proxy/),
  [Docker forum: real IP in bridge mode](https://forums.docker.com/t/how-to-get-real-ip-from-user-in-container-not-http-using-docker-bridge-networking-mode/136869) — 2026-10-09
- [uvicorn settings](https://raw.githubusercontent.com/encode/uvicorn/master/docs/settings.md),
  [uvicorn proxy_headers.py](https://raw.githubusercontent.com/encode/uvicorn/master/uvicorn/middleware/proxy_headers.py) — 2026-10-09
- [Caddy: reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy),
  [global options](https://caddyserver.com/docs/caddyfile/options),
  [import](https://caddyserver.com/docs/caddyfile/directives/import),
  [reverseproxy.go](https://raw.githubusercontent.com/caddyserver/caddy/master/modules/caddyhttp/reverseproxy/reverseproxy.go) — 2026-10-09
- [caddy-docker-proxy](https://github.com/lucaslorentz/caddy-docker-proxy),
  [Traefik: docker provider](https://doc.traefik.io/traefik/reference/install-configuration/providers/docker/) — 2026-10-09
- [GitHub: variables (concepts)](https://docs.github.com/en/actions/concepts/workflows-and-actions/variables),
  [variables (reference)](https://docs.github.com/en/actions/reference/workflows-and-actions/variables),
  [gh variable set](https://cli.github.com/manual/gh_variable_set) — 2026-10-09
- [Compose: merge](https://docs.docker.com/reference/compose-file/merge/),
  [Compose: profiles](https://docs.docker.com/compose/how-tos/profiles/) — 2026-10-09
- GitHub API releases: caddy v2.11.7, docker/compose v5.6.0, moby docker-v29.9.0, caddy-docker-proxy v2.13.1,
  kamal v2.12.0, kamal-proxy v0.10.2, uvicorn 0.54.0 — 2026-10-09
