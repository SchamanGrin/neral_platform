# reports-service — актуальная практика

Собрано 2026-10-08 (веб-поиск, чтение страниц; PyPI, npm, GitHub Security Advisories, IETF Datatracker,
MDN browser-compat-data 8.1.4, Docker Hub, endoflife.date). Для спеки `tasks/reports-service/spec.md`.
Переиспользовано и не повторяется: `docs/research/02-openrouter-print-gateways.md` (печать, редакторы, signed
embedding), `tasks/report-engine/research.md` (OpenRouter, psycopg, зависимости ядра), `reports-llm`
`tasks/infra-deploy/research.md` (выкатка, Caddy и SSE, образы, миграции, мониторинг).

## Вопросы
- Q1. HTTP API долгого прогона: версия OpenAPI, стандарт идемпотентности, формат ошибок.
- Q2. HTTP-стек сервиса на Python при минимуме зависимостей.
- Q3. Очередь в Postgres: своя таблица или библиотека; пробуждение исполнителей.
- Q4. Проверка токена встраивания (JWS Ed25519): библиотека или своё; имя алгоритма.
- Q5. Как зрелые системы отдают встраивание (web component, токен, продление) и что с cookie в iframe.
- Q6. Web component без фреймворка: что поддерживают браузеры.
- Q7. Страница отчёта: печать A4 и правка — состояние браузеров и библиотек.
- Q8. Поставка пакетов отчётов в сервис (открытый В9): как это делают BI-системы.
- Q9. Образ Python-сервиса.
- Q10. Прямой выход к OpenRouter: лимит трат ключа.

## Ответы

### Q1. HTTP API долгого прогона
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| OpenAPI **3.2.0** (2025-09-23): потоковые типы (`text/event-stream`, JSON Lines) через `itemSchema`, метод `QUERY`, вложенные теги; совместима с 3.1 | [OAI: 3.2.0](https://www.openapis.org/?p=4078); [Swagger](https://swagger.io/blog/swagger-launches-support-for-openapi-3-2-0/) | контракт шага 0 — OpenAPI 3.2: события прогона SSE описываются в самом контракте, не отдельной схемой |
| `Idempotency-Key` — черновик IETF draft-07 (2025-10-15), **истёк 2026-04-18**, статус RFC не назначен | [Datatracker](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/), запрос API 2026-10-08 | основная защита — хэш запуска (спецификация 3.4); заголовок — по желанию, без опоры на стандарт |
| Формат ошибок — RFC 9457 Problem Details (знание модели, стабильный RFC 2023) | гипотеза, не перепроверено в этом ресерче | `application/problem+json` с кодом ошибки сервиса |

### Q2. HTTP-стек
| Что есть | Источник | Для нас |
| --- | --- | --- |
| `http.server`: «not recommended for production. It only implements basic security checks» | [Python docs](https://docs.python.org/3/library/http.server.html), 2026-10-08 | стандартная библиотека не годится для сервиса под внешний трафик |
| `uvicorn` 0.54.0 (2026-09-25; зависимости `click`, `h11`), `starlette` 1.7.0 (2026-09-23; `anyio` → `idna`); обе BSD-3 | PyPI, 2026-10-08 | +6 пакетов, чистый Python, SSE — `StreamingResponse`; минимальный зрелый вариант |
| `granian` 2.8.4 (Rust, колёса под платформу), `litestar` 2.24.0 — 68 записей зависимостей | PyPI | хуже по поставке и числу зависимостей |

### Q3. Очередь в Postgres
| Что есть | Источник | Для нас |
| --- | --- | --- |
| `NOTIFY` берёт глобальную блокировку при коммите → сериализация коммитов под нагрузкой (Recall.ai, три сбоя 03.2025; DBOS — потолок ~2,9 тыс./с); практика — таблица + `FOR UPDATE SKIP LOCKED`, `NOTIFY` только как пробуждение | [Recall.ai](https://recall.ai/blog/postgres-listen-notify-does-not-scale); [DBOS](https://dbos.dev/blog/postgres-listen-notify-scalability); [Simon Willison 2025-07](https://simonwillison.net/b/8826) | решение спецификации 3.4 подтверждено; пробуждение — опрос раз в 1–2 с (прогонов единицы в минуту) либо `NOTIFY` без опоры на доставку |
| Библиотеки: `procrastinate` 3.10.0 (2026-09-23), `pgqueuer` 1.5.0 (2026-10-04, 55 записей зависимостей) | PyPI | не берём: своя модель аренды и fencing (`attempt_id`) из спецификации им не соответствует, а зависимости лишние |
| `psycopg` 3.3.6 (2026-09-18, LGPL-3.0); в ядре закреплён 3.2.10 | PyPI | обновление до 3.3 — по желанию, не требуется задачей |

### Q4. Токен встраивания
| Что есть | Источник | Для нас |
| --- | --- | --- |
| **RFC 9864** (10.2025, Standards Track): полиморфный `alg: EdDSA` объявлен устаревшим, вместо него — `Ed25519` / `Ed448` | [RFC 9864](https://www.rfc-editor.org/rfc/rfc9864.html) | в токене `alg: "Ed25519"`; `EdDSA` принимать только если ключ инсталляции Ed25519 (переходный режим) |
| PyJWT 2.15.1 (2026-09-28): за 09.2026 — **10 CVE**, из них критическая (обход проверки PEM → подмена алгоритма на HMAC), высокие (DER-ключ как HMAC-секрет, пустой HMAC-ключ), повторное появление обхода проверки claims через мутацию `options` (исправленной версии в карточке нет) | [GHSA PyJWT](https://github.com/jpadilla/pyjwt/security/advisories), API 2026-10-08 | библиотеку JWT не брать: поверхность атаки — разбор ключей и выбор алгоритма, которые нам не нужны |
| `cryptography` 50.0.2 (2026-09-30, Apache-2.0/BSD) — `Ed25519PublicKey.verify`; в 2026 — уязвимости в PKCS#7, X.509 и в собранном OpenSSL, не в Ed25519 | PyPI; [GHSA cryptography](https://github.com/pyca/cryptography/security/advisories) | своя проверка JWS compact (~60 строк): фиксированный `alg`, один открытый ключ на инсталляцию по `kid`, без JWK и HMAC, `aud`/`exp`/`nbf` с допуском часов; подпись — `cryptography` |
| BCP по JWT (RFC 8725bis) — черновик rev 10 (2026-08-31) | [Datatracker](https://datatracker.ietf.org/doc/draft-ietf-oauth-rfc8725bis/) | сверить проверку токена с текущей редакцией при написании спеки |

### Q5. Встраивание в зрелых системах
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Metabase (v0.64): modular embedding — web components (`<metabase-dashboard>`), скрипт `embed.js` с адреса Metabase, без сборки у хоста; guest embeds — JWT от сервера хоста, срок в примерах 10 мин; «не вставляйте фиксированный JWT в HTML»; `guestEmbedProviderUri` — компонент сам просит свежий токен у бэкенда хоста; CORS — список origin в админке | [Metabase: modular](https://www.metabase.com/docs/latest/embedding/modular-embedding); [guest](https://www.metabase.com/docs/latest/embedding/guest-embedding) | форма `<neral-report>` + `tokenProvider` совпадает с отраслевой; список origin — в конфиге инсталляции |
| Superset: guest token, срок по умолчанию 5 мин; SDK вызывает `fetchGuestToken` хоста по таймеру и передаёт токен в iframe через `MessageChannel`; Allowed Domains сверяются с `Referer`; `frame-ancestors` | [Superset embedding](https://superset.apache.org/user-docs/using-superset/embedding) | продление токена iframe — `postMessage` по таймеру до `exp`, как в спецификации 3.12; `Referer` как проверку не используем (`no-referrer`) |
| Chrome сохранил сторонние cookie (решение 04.2025), Privacy Sandbox свёрнут (10.2025), CHIPS оставлен | [Engadget](https://engadget.com/cybersecurity/google-has-killed-privacy-sandbox-130029899.html); [CookieYes](https://www.cookieyes.com/knowledge-base/privacy-tech/is-google-ending-privacy-sandbox/) — вторичные | сессия в iframe без cookie (токен в памяти) — верно независимо от политики браузеров; Safari/Firefox блокируют сторонние cookie (знание модели) |

### Q6. Web component
| Что есть | Источник (BCD 8.1.4, 2026-10-01) | Для нас |
| --- | --- | --- |
| `attachShadow` — Chrome 53, Firefox 63, Safari 10; Declarative Shadow DOM — 111 / 123 / 16.4 | MDN BCD | Shadow DOM и CSS-переменные — без полифилов |
| Scoped custom element registries — Chrome 146, Safari 26, Firefox — preview | MDN BCD | не опираться; имя `neral-report` в глобальном реестре, повторная регистрация — проверка `customElements.get` |
| Lit 3.3.3 (2026-05-14, BSD-3) | npm | не нужен: один элемент, без реактивных шаблонов; ES-модуль на чистом DOM |

### Q7. Страница отчёта
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Поля `@page` (16 margin boxes) — Chrome 131+; Firefox и Safari — **нет** (`version_added: false`); `@page size` — Chrome 15, Firefox 95, Safari 18.2 | MDN BCD 8.1.4; [Chrome blog](https://developer.chrome.com/blog/print-margins) | pixel-perfect печать гарантируется только в Chromium (как в F5); в Firefox/Safari колонтитулы — запасной вывод в теле листа или предупреждение |
| Paged.js 0.4.3 (2023-07, заброшен); Vivliostyle 2.45.2 (2026-09) — **AGPL-3.0** | npm | не брать оба: листы A4 — свой расчёт разбиения (уже есть в `render/page.js`) |
| Tiptap 3.31.4 (2026-09-30, MIT), ProseMirror model 1.25.12; jsondiffpatch 0.7.6 (MIT) | npm | правка блоков документа решается без редактора: текстовый блок — `contenteditable`, число/KPI/таблица — поле; журнал — серверная разница по `block_id` (спецификация F6); Tiptap — только если понадобится форматирование внутри абзаца |

### Q8. Поставка пакетов в сервис (В9)
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Grafana: Git Sync — рекомендованный способ, GA в Cloud/OSS/Enterprise; провижининг из локального каталога — ресурсы правятся только в файлах | [Grafana: provisioned dashboards](https://grafana.com/docs/grafana/latest/as-code/observability-as-code/provision-resources/provisioned-dashboards/) | каталог на сервере — признанная простая форма |
| Lightdash: «BI as code», `lightdash deploy` из CI после влива (рекомендуют CI, а не ноутбук), `preview` для PR, `validate` | [Lightdash deploy](https://docs.lightdash.com/guides/cli/how-to-use-lightdash-deploy); [BI as code](https://www.lightdash.com/bi-as-code) | загрузка через API из CI после проверки — тоже норма |
| Metabase: сериализация YAML, импорт — `POST /api/ee/serialization/import` архивом `.tgz` (суперпользователь); Remote Sync из git | [Metabase serialization](https://www.metabase.com/docs/latest/installation-and-operation/serialization) | архив пакета + права администратора инсталляции |

### Q9. Образ
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Python 3.14 (выпуск 2025-10-07, поддержка до 2030-10), 3.13 — до 2029-10; `python:3.14-slim` amd64 ≈ 44 МБ сжатый (обновлён 2026-10-06) | [endoflife.date](https://endoflife.date/python); Docker Hub | база `python:3.14-slim`, установка из колёс `--require-hashes` (как `requirements.lock`); Chromium в образ не входит (В5) |
| Postgres 18.6 — поддержка до 2030-11 | [endoflife.date](https://endoflife.date/postgresql) | та же версия, что у шлюза (`infra-deploy` В6) |

### Q10. Ключ OpenRouter на сервере
| Что есть | Источник | Для нас |
| --- | --- | --- |
| У ключа — `limit`, `limit_reset` (`daily` / `weekly` / `monthly` / `null`, полночь UTC), `expires_at`; `GET /api/v1/key` → `limit_remaining`; исчерпан — `402`, `error.metadata.limit_source = openrouter_key_limit`; ключи выпускает management-ключ, он сам моделей не вызывает | [OpenRouter: limits](https://openrouter.ai/docs/api/reference/limits); [create keys](https://openrouter.ai/docs/api/api-reference/api-keys/create-keys.md) | отдельный ключ сервиса с `limit` + `daily`/`monthly` и `expires_at`; `402` с `openrouter_key_limit` — отдельный код ошибки прогона, не повтор |

## Выводы для спеки
- **В1. Проверка токена — своя, на `cryptography`, без библиотеки JWT;** `alg: "Ed25519"` по RFC 9864, белый список из
  одного алгоритма, ключ по `kid` из конфига инсталляции, без JWK/HMAC. → Решения, контракт токена, модульные тесты на
  подмену `alg`, `none`, чужой `kid`, истёкший `exp`, неверный `aud`. Основание: 10 CVE PyJWT за 09.2026 (Q4).
- **В2. HTTP-стек — `uvicorn` + `starlette`** (+6 чистых пакетов в `requirements.lock`); `http.server` — нет. →
  Зависимости сервиса, SSE прогона. Основание: Q2.
- **В3. Контракт — OpenAPI 3.2, события прогона — `text/event-stream` в нём же;** ошибки — Problem Details;
  идемпотентность — хэш запуска, `Idempotency-Key` необязателен. → Шаг 0. Основание: Q1.
- **В4. Очередь — своя таблица по спецификации 3.4, пробуждение опросом;** библиотеки очередей не брать. Основание: Q3.
- **В5. Виджет — ES-модуль на чистом DOM, Shadow DOM, `tokenProvider` по образцу Metabase; продление токена iframe —
  по таймеру до `exp`, как в Superset.** → Контракт `<neral-report>`, приёмка продления. Основание: Q5, Q6.
- **В6. Страница отчёта без сторонних редакторов и движков вёрстки:** свои листы A4 (`render/page.js`), правка —
  `contenteditable`/поля, журнал — серверный diff по блокам; печать с колонтитулами — гарантия только Chromium, в
  остальных — предупреждение. Основание: Q7.
- **В7 (к открытому В9). Рекомендация — оба пути над одним хранилищем:** пакет попадает в сервис загрузкой архива
  через API администратора инсталляции (`POST` пакета, сервис сам делает `validate` и хранит версию пакета), а каталог
  из конфига — как способ первичной загрузки при старте. Источник истины для прогона — опубликованная версия в базе
  сервиса (воспроизводимость: `run` ссылается на версию пакета). Основание: Q8 (Lightdash/Metabase — загрузка из CI,
  Grafana — каталог). **Решение — за владельцем.**
- **В8. Ключ модели на сервере — отдельный ключ OpenRouter с лимитом и сроком;** `402 openrouter_key_limit` — код
  ошибки прогона. Основание: Q10.
- **В9. Образ — `python:3.14-slim`, колёса по хэшам, без Chromium.** Основание: Q9.

## Не подтверждено
- RFC 9457 как текущая редакция Problem Details — знание модели, не перепроверено.
- Рендерит ли `embed.js` Metabase содержимое в iframe или прямо в странице — документация не говорит.
- Блокировка сторонних cookie в Safari/Firefox на 10.2026 — знание модели; для нас не критично (cookie не используем).
- Исправленная версия PyJWT для GHSA-gvp8-978c-rx2q не указана — на вывод В1 не влияет.
- Числа «DBOS ~2,9 тыс./с» — из вторичного пересказа; на вывод не влияют (наша нагрузка на порядки ниже).

## Источники
- [OpenAPI 3.2.0](https://www.openapis.org/?p=4078); [Swagger 3.2](https://swagger.io/blog/swagger-launches-support-for-openapi-3-2-0/) — 2026-10-08
- [draft-ietf-httpapi-idempotency-key-header](https://datatracker.ietf.org/doc/draft-ietf-httpapi-idempotency-key-header/) — 2026-10-08
- [RFC 9864](https://www.rfc-editor.org/rfc/rfc9864.html); [draft-ietf-oauth-rfc8725bis](https://datatracker.ietf.org/doc/draft-ietf-oauth-rfc8725bis/) — 2026-10-08
- [PyJWT advisories](https://github.com/jpadilla/pyjwt/security/advisories); [cryptography advisories](https://github.com/pyca/cryptography/security/advisories) — 2026-10-08
- [Python http.server](https://docs.python.org/3/library/http.server.html); PyPI (`uvicorn`, `starlette`, `granian`, `litestar`, `procrastinate`, `pgqueuer`, `psycopg`, `PyJWT`, `cryptography`) — 2026-10-08
- [Recall.ai: LISTEN/NOTIFY](https://recall.ai/blog/postgres-listen-notify-does-not-scale); [DBOS](https://dbos.dev/blog/postgres-listen-notify-scalability); [Simon Willison](https://simonwillison.net/b/8826) — 2026-10-08
- [Metabase modular embedding](https://www.metabase.com/docs/latest/embedding/modular-embedding); [guest embeds](https://www.metabase.com/docs/latest/embedding/guest-embedding); [serialization](https://www.metabase.com/docs/latest/installation-and-operation/serialization) — 2026-10-08
- [Superset embedding](https://superset.apache.org/user-docs/using-superset/embedding) — 2026-10-08
- [Engadget: Privacy Sandbox](https://engadget.com/cybersecurity/google-has-killed-privacy-sandbox-130029899.html); [CookieYes](https://www.cookieyes.com/knowledge-base/privacy-tech/is-google-ending-privacy-sandbox/) — 2026-10-08
- [MDN browser-compat-data 8.1.4](https://github.com/mdn/browser-compat-data); [Chrome: print margins](https://developer.chrome.com/blog/print-margins); npm (`lit`, `@tiptap/core`, `prosemirror-model`, `jsondiffpatch`, `pagedjs`, `@vivliostyle/core`) — 2026-10-08
- [Grafana provisioning](https://grafana.com/docs/grafana/latest/as-code/observability-as-code/provision-resources/provisioned-dashboards/); [Lightdash deploy](https://docs.lightdash.com/guides/cli/how-to-use-lightdash-deploy); [Lightdash BI as code](https://www.lightdash.com/bi-as-code) — 2026-10-08
- [endoflife.date: Python](https://endoflife.date/python), [PostgreSQL](https://endoflife.date/postgresql); Docker Hub `python` — 2026-10-08
- [OpenRouter limits](https://openrouter.ai/docs/api/reference/limits); [OpenRouter create keys](https://openrouter.ai/docs/api/api-reference/api-keys/create-keys.md) — 2026-10-08
