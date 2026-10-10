# author-workspace — актуальная практика

Собрано 2026-10-10 (WebSearch, WebFetch по официальной документации; локальная проверка `uv 0.9.8`, размер
`chrome-headless-shell`). Для спеки `tasks/author-workspace/spec.md`. Переиспользовано и не повторено:
`tasks/reports-service/research.md` — Q4 (токен встраивания, Ed25519), Q5 (встраивание у Metabase и Superset),
Q8 (поставка пакетов: Grafana provisioning, Lightdash deploy, Metabase serialization).

## Вопросы

- Q1. Как зрелые BI-as-code и notebook-системы разделяют черновик, превью и публикацию; что у них «версия» и
  стабильна ли ссылка черновика между итерациями.
- Q2. Режим разработки против боевого (Looker, dbt Cloud, Metabase): где живут черновые правки, кто вправе
  публиковать.
- Q3. Какие фрагменты встраивания продукт выдаёт после публикации и в какой форме.
- Q4. CLI «отправить файлы → получить ссылку превью»: одноразовая ссылка на версию против стабильного псевдонима;
  отдельная команда продвижения в боевую.
- Q5. Аутентификация CLI: вход через браузер / device code против ключа (personal access token); ключ CI отдельно;
  область и срок ключа; хранение на машине автора.
- Q6. Безопасность ссылки на черновик: неугадываемость, срок, отзыв, доступ только автору, утечки через `Referer`.
- Q7. Контролируемое рабочее пространство агента: скиллы (Agent Skills), `AGENTS.md`, MCP против CLI; как не дать
  агенту лишнего на машине автора.
- Q8. Поставка CLI и скилла без клона репозитория при медленной сети: колесо, `uv tool`, офлайн-установка; где
  делать PNG листов.

## Ответы

### Q1. Черновик, превью, публикация

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Evidence: `publish` переносит изменения в published branch; **неудачная публикация не трогает зрителей** — остаётся прежняя; история публикаций (автор, коммит, итог), откат на любую успешную, повтор неудачной; превью — ссылка на развёрнутую ветку в комментарии PR | [Evidence: Publishing](https://docs.evidence.dev/publishing.md) (без даты, 2026-10-10) | версия = публикация с автором и итогом; сбой `publish` не меняет боевую; откат = переключение на прежнюю версию |
| Hex: правки живут в проекте, зрители App видят только последнюю опубликованную; «Publish preview» — живое превью и diff с прошлой опубликованной; «каждая публикация — новая версия», таймлайн, восстановление, именованные версии | [Hex: Publish and share apps](https://learn.hex.tech/docs/share-insights/apps/publish-and-share-apps); [Hex: History and versions](https://learn.hex.tech/docs/explore-data/projects/history-and-versions) (без даты) | ссылка черновика (последняя версия) отдельно от ссылки боевой; перед `publish` полезен diff с боевой |
| Observable Framework: хостинг data apps в Observable Cloud **закрыт** — новые деплои запрещены с 2025-05-15, сборка и деплой прекращены 2025-10-15; рекомендация — любой статический хостинг | [Observable release note 2025-04-15](https://observablehq.com/release-notes/2025-04-15-deprecating-observable-cloud) | как образец не брать |
| Streamlit Community Cloud: деплой из repo/ветки/файла, правка после push видна сразу; версий и превью нет | [Streamlit: Edit your app](https://docs.streamlit.io/deploy/streamlit-community-cloud/manage-your-app/edit-your-app) (без даты) | анти-образец: без черновика правка сразу у зрителей |

### Q2. Разработка против боевого, права

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Looker: в Production Mode файлы только для чтения; Development Mode — личная git-ветка, правки не в проде до деплоя; личную ветку другие видят только на чтение | [Looker: Dev vs prod mode](https://docs.cloud.google.com/looker/docs/dev-mode-prod-mode) (обн. 2026-10-06); [Version control and deploying](https://docs.cloud.google.com/looker/docs/version-control-and-deploying-changes) | черновик — личный у автора, боевая неизменна до `publish` |
| Looker: право `develop` — правки без выкладки; `deploy` — выкладка для всех, требует `develop` | [Looker: Roles](https://docs.cloud.google.com/looker/docs/admin-panel-users-roles) (обн. 2026-10-08) | права ключа: `draft` и `publish` раздельно, `publish` ⊃ `draft` |
| dbt platform: одна среда разработки с личными учётными данными (схема `dbt_alice`); среды деплоя Production / Staging / General; CI-прогон PR — во временной схеме, удаляется при закрытии/вливе PR | [dbt: Environments](https://docs.getdbt.com/docs/dbt-platform-environments) (обн. 2026-09-29); [dbt: CI](https://docs.getdbt.com/docs/deploy/continuous-integration) (обн. 2026-10-07) | черновики без публикации — чистить по сроку |
| Metabase v0.64: черновиков нет; Remote sync (Pro/Enterprise) — экземпляр read-write на ветке, PR в main, read-only прод подтягивает ~раз в 5 мин; ветками управляют админы; запись в репозиторий = права админа | [Metabase: Remote sync](https://www.metabase.com/docs/latest/installation-and-operation/remote-sync) (v0.64) | нынешний наш `sync` из `packages_dir` — того же класса (git/каталог → прод), черновика не даёт |
| Hex: публикует роль Can Edit и выше; Evidence: отдельной роли публикации нет (Developer / Admin) | Hex, Evidence — см. Q1 | у нас публикацию стоит отделить (как Looker) — агент с ключом черновика не публикует сам |

### Q3. Фрагменты встраивания после публикации

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Metabase guest embed: мастер Share › Embed выдаёт **две части** — клиентскую (script, `window.metabaseConfig`, `<metabase-dashboard>`) и серверную (подпись JWT: `resource`, `params`, `exp`, в примере 10 мин); параметр — Disabled / Editable / Locked (Locked задан в JWT); Publish / Unpublish встраивания | [Metabase: Guest embedding](https://www.metabase.com/docs/latest/embedding/guest-embedding) (v0.64) | `publish` возвращает: тег `<neral-report>`, iframe, ссылку и — для `signed` — пример серверной выдачи токена; параметры делить на заданные сервером и редактируемые |
| Metabase modular: сниппет из трёх частей — библиотека, `defineMetabaseConfig()`, теги `<metabase-question>` и т. п. | [Metabase: Modular embedding](https://www.metabase.com/docs/latest/embedding/modular-embedding) (v0.64) | форма совпадает с нашим web component (`reports-service` Q5) |
| Hex: Share › Embedding — копировать iframe App или ячейки, входы в `src`; signed embedding — одноразовая presigned URL через Embed API, атрибуты пользователя для RLS | [Hex: Embedding](https://learn.hex.tech/docs/share-insights/embedding/public-and-private-embedding); [Hex: Signed embedding](https://learn.hex.tech/docs/share-insights/signed-embedding) (changelog 2026-05-21) | iframe + параметры в URL — минимальный фрагмент; секретов во фрагменте нет |
| Looker: «Get embed URL» в меню дашборда; signed URL (HMAC-SHA1), не открыт за 5 мин — истёк, через API — одноразовый; Embed SDK | [Looker: Signed embedding](https://docs.cloud.google.com/looker/docs/signed-embedding) (обн. 2026-10-08) | кнопка «получить код» у объекта — норма |
| Evidence: только iframe; nonce одноразовый на 2 мин, `ttl` по умолчанию 3600 с (макс. 604800) | [Evidence: Embedded analytics](https://docs.evidence.dev/features/embedded-analytics.md) (без даты) | — |
| Общее: встраивание ссылается на **боевую** версию объекта, а не на снимок | вывод по Metabase, Hex, Looker | фрагмент не меняется при новой публикации; в фрагменте `report="<id>"`, без номера версии |

### Q4. CLI: отправка → ссылка превью → продвижение

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Vercel: `vercel` без `--prod` — превью, `--prod` — боевая; у превью **два вида ссылок**: на ветку (всегда последняя версия ветки) и на коммит (ровно эта сборка); «staged production» — сборка проверяется по своей ссылке, затем `promote` назначает боевые домены **без пересборки**; продвижение обычного *preview* может вызвать новую production-сборку (уточнено ревью Codex, [Vercel: Promoting a deployment](https://vercel.com/docs/deployments/promoting-a-deployment)) | [Vercel: Environments](https://vercel.com/docs/deployments/environments) (обн. 2026-09-17) | ровно наша пара: стабильная ссылка черновика (последняя версия) + ссылка на конкретную версию; `publish` = продвижение уже проверенной версии, без повторной сборки/прогона — аналог именно *staged production*, не обычного превью |
| Netlify: `netlify deploy` по умолчанию — **черновик** на случайном поддомене; `--alias=<имя>` — стабильный адрес черновика; `--prod` — боевая | [Netlify CLI: get started](https://docs.netlify.com/cli/get-started/) (обн. 2026-10-03) | `report draft` по умолчанию; стабильная ссылка — по имени отчёта (псевдоним), а не случайная на каждую итерацию |
| Cloudflare Workers: `wrangler versions upload` — новая версия + Version URL; `--preview-alias staging` — псевдоним; хранятся 1000 последних псевдонимов; продвижение — отдельной командой развёртывания версии | [Cloudflare: Preview URLs](https://developers.cloudflare.com/workers/configuration/previews/) (обн. 2026-09-22) | «загрузка версии» и «развёртывание версии» — разные операции; у черновиков нужен предел хранения |
| Lightdash: `lightdash preview` — временный проект для проверки, `deploy` — в боевой, рекомендуют из CI | [Lightdash deploy](https://docs.lightdash.com/guides/cli/how-to-use-lightdash-deploy) (см. `reports-service` Q8) | превью BI-as-code через CLI — устоявшаяся форма |

### Q5. Аутентификация CLI и ключ автора

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Netlify: локально `netlify login` (браузер, токен в `~/.config/netlify/config.json`), в CI — personal access token в `NETLIFY_AUTH_TOKEN`; токен показывается один раз | [Netlify CLI](https://docs.netlify.com/cli/get-started/) (2026-10-03) | два входа: человек — `report login`, CI — переменная окружения; ключ выдаётся один раз |
| `gh auth login`: по умолчанию браузер; токен — в системном хранилище учётных данных, без него — открытый файл (`--insecure-storage` явно); `--with-token` из stdin; `GH_TOKEN` для автоматизации | [gh auth login](https://cli.github.com/manual/gh_auth_login) | ключ не в каталоге пакета (агент его не прочитает как файл отчёта); приоритет `REPORT_TOKEN` → файл конфига `0600` вне рабочего каталога |
| Lightdash: при SSO — personal access token, `lightdash login <url> --token`; в CI `LIGHTDASH_API_KEY`; у токенов есть срок | [Lightdash: CLI auth](https://docs.lightdash.com/guides/cli/cli-authentication) | ближайший аналог: BI с CLI для авторов живёт на PAT, не на device flow |
| Grafana: API-ключи **полностью упразднены** (2025-02), заменены токенами сервисных учёток с ролью (RBAC) и сроком; несколько токенов на учётку — ротация без простоя; по умолчанию бессрочные | [Grafana: API keys deprecated](https://grafana.com/whats-new/2025-02-10-api-keys-fully-deprecated-and-automatically-migrated-to-service-accounts/) (2025-02-10) | ключ = субъект + роль + срок, несколько ключей на субъект; бессрочный по умолчанию — не повторять |
| GitHub fine-grained PAT: права по ресурсам, срок задаётся, владелец организации может ограничить максимальный срок и требовать одобрения | [GitHub Docs: PAT](https://docs.github.com/en/enterprise-server@3.20/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) | права ключа автора — по действиям (`draft`, `publish`) и по отчётам; срок обязателен |
| RFC 8628 (device authorization grant) — штатный вход CLI через браузер; в 2025–2026 — волна фишинга кодом устройства (Storm-2372 02.2025, TA2723 10.2025, набор EvilTokens 02.2026, 340+ организаций M365) | [WorkOS: device grant](https://workos.com/blog/oauth-device-authorization-grant); [Huntress](https://www.huntress.com/blog/tradecraft-tuesday-device-code-phishing-explained); [CSA note 2026-03](https://labs.cloudsecurityalliance.org/research/csa-research-note-oauth-device-code-phishing-m365-20260325-c/) (вторичные, CSA — без официального ревью) | device flow требует сервера авторизации и сессий в браузере, которых у сервиса нет; на MVP (автор — владелец) — ключ, выданный админом инсталляции; device flow — когда появятся внешние авторы и учётки |

### Q6. Безопасность ссылки на черновик

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| W3C TAG «Capability URLs»: ≥ 120 бит случайности (UUIDv4 достаточно, последовательные id — нет); ссылки **должны истекать**; отзыв тем, кто выдал; отдельная ссылка на получателя; только HTTPS; без сторонних ссылок и скриптов на странице (`Referer`, чтение URL скриптом); фрагмент `#` снижает утечку через `Referer`, но не от скриптов; ограничение частоты против перебора; `GET` без побочных эффектов; для ценных систем — сначала доступ по учётке | [W3C TAG: Good Practices for Capability URLs](https://w3ctag.github.io/capability-urls/) (living TAG finding) | черновик видит данные инсталляции — не публичная ссылка: секрет ссылки + срок + отзыв; в `reports-service` уже есть одноразовые коды и `no-referrer` — переиспользовать |
| Vercel Deployment Protection: «Standard Protection» (рекомендуемая, все планы) закрывает **всё, кроме боевых доменов**; способы — вход своим аккаунтом, пароль, IP; обход для автоматизации — секрет в заголовке; превью по умолчанию не индексируются (`noindex`) | [Vercel: Deployment Protection](https://vercel.com/docs/deployment-protection) (обн. 2026-09-15) | норма отрасли: превью закрыто по умолчанию, публичная — только боевая; агенту — отдельный путь доступа (наш ключ автора в заголовке) |
| Cloudflare: Version URL публичен, если включён; закрыть — Cloudflare Access | [Cloudflare: Preview URLs](https://developers.cloudflare.com/workers/configuration/previews/) (2026-09-22) | открытая ссылка превью — известный риск, закрывается отдельным слоем |

### Q7. Рабочее пространство агента

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Agent Skills — открытый формат: каталог с `SKILL.md` (`name` ≤ 64, `description` ≤ 1024 — обязательны; `compatibility`, `allowed-tools` — эксперим.), `scripts/`, `references/`, `assets/`; постепенная загрузка: метаданные ~100 токенов, тело < 5000 токенов, < 500 строк; валидатор `skills-ref` | [agentskills.io: Specification](https://agentskills.io/specification) | скилл `create-ai-report` уже в этом формате; в рабочем пространстве — переписать на команды без DSN (`draft`, `publish`) |
| Claude Code: скиллы — `~/.claude/skills/`, `.claude/skills/` проекта, плагины; следует Agent Skills; `${CLAUDE_SKILL_DIR}` для скриптов; `allowed-tools` только **предразрешает**, не запрещает остальное | [Claude Code: Skills](https://code.claude.com/docs/en/skills) (v2.1.290) | `report init` кладёт скилл в `.claude/skills/` рабочего каталога; ограничение доступа — не скиллом |
| Codex: скиллы — `.agents/skills` (от рабочего каталога до корня репозитория), `~/.agents/skills`, `/etc/codex/skills`; одноимённые не сливаются; «инструкции лучше скриптов, если не нужна детерминированность» | [Codex: Build skills](https://learn.chatgpt.com/docs/build-skills.md) (дата не указана) | тот же `SKILL.md` — в `.agents/skills/` (симлинк или копия) |
| `AGENTS.md` — открытый формат, Agentic AI Foundation (Linux Foundation); Codex, Cursor, Copilot agent, Gemini CLI, Junie и др.; ближайший файл по дереву главнее | [agents.md](https://agents.md/) (дата не указана) | `report init` кладёт короткий `AGENTS.md` (правила: правишь только файлы пакета; команды `report`) + `CLAUDE.md` со ссылкой |
| Claude Code sandbox (Bash): по умолчанию **выключен**; при включении — запись только в рабочий каталог и temp, сеть — через прокси по списку доменов (по умолчанию пуст), чтение — почти всё, включая `~/.ssh`, пока не задан `denyRead`; Read/WebFetch подчиняются правилам permissions, не sandbox | [Claude Code: Sandboxing](https://code.claude.com/docs/en/sandboxing) | изоляцию агента на машине автора гарантирует не наш модуль; наша гарантия — серверная: у автора физически нет DSN и ключа модели, ключ автора даёт только `draft`/`publish` своих отчётов |
| MCP против CLI: замеры вендоров — CLI в 4–32 раза экономнее по токенам (схемы MCP-сервера GitHub ~23–55 тыс. токенов против ~200 у скилла «используй `gh`»); возражение — в 2026 MCP-клиенты грузят схемы лениво, разрыв сузился; у MCP преимущество в OAuth и многопользовательских правах | [Checkly](https://www.checklyhq.com/blog/mcp-vs-cli-token-efficiency/); [Noqta](https://noqta.tn/en/blog/mcp-vs-cli-ai-agents-tool-protocol-comparison-2026); [PubNub](https://www.pubnub.com/blog/mcp-vs-cli-context-window-cost-blocks-ai) (2026, вторичные, вендорские замеры) | CLI + скилл: один автор, `--json` уже есть, работает и в Claude Code, и в Codex; MCP — не на MVP |

### Q8. Поставка CLI и PNG листов

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `uv tool install` — изолированное окружение на инструмент, исполняемые файлы в `PATH`; `uvx` = `uv tool run`, кэш | [uv: Tools](https://docs.astral.sh/uv/concepts/tools/) (обн. 2025-11-24) | установка `report` одной командой без клона и без порчи системного Python |
| `uv tool install` (0.9.8 локально): `--find-links`, `--no-index`, `--offline` есть | `uv tool install --help`, uv 0.9.8 | офлайн-поставка: колесо `neral-reports` + колёса зависимостей в каталоге → `uv tool install --no-index --find-links <каталог> neral-reports`; установка колеса по https-URL в документации не нашлась |
| Колесо CLI сейчас: зависимости `PyYAML`, `jsonschema` (последний тянет свои); исходники пакета ~1,2 МБ (со шрифтами и JS рендера) | `pyproject.toml`, локально | CLI автора не нуждается в `psycopg`, `starlette`, `cryptography`; можно отказаться и от `jsonschema` на клиенте — валидирует сервис |
| PNG листов сейчас делает CLI локально через `chrome-headless-shell` (Playwright); его каталог ~260 МБ | `neral_reports/browser.py`; `du` локально | на медленной сети браузер у автора — дорого; образ сервиса Chromium не включает (`reports-service` В5) — развилка для спеки |

## Выводы для спеки

- **В1 — версия черновика неизменна, ссылка черновика стабильна, `publish` — переключение указателя.** Каждый
  `report draft` создаёт неизменяемую `package_version` (файлы + хэш + прогон + итог проверок) со статусом
  `draft`; ссылка черновика отчёта у автора одна и показывает последнюю версию, у каждой версии — ещё своя ссылка.
  `publish` переводит `package.version_id` на уже проверенную версию **без повторной валидации и прогона**;
  неудача `publish` боевую не меняет; откат — `publish --version <прежняя>`. → R «Версии и ссылки», A «откат»,
  A «сбой publish не трогает зрителей». Основание: Vercel (promote без пересборки), Netlify (`--alias`), Cloudflare
  (upload ≠ deploy), Evidence, Hex.
- **В2 — права ключа автора: `draft` и `publish` раздельно, `publish` ⊃ `draft`; ключ CI — отдельный субъект.**
  Ключ = субъект + права + перечень отчётов (или префикс) + срок (обязателен, не бессрочный) + отзыв; несколько
  ключей на субъект — ротация. Ключ показывается один раз, на сервере — хэш. Вход: `report login` (ключ из stdin
  в файл конфига `0600` вне каталога пакета) и `REPORT_TOKEN` для CI. Device flow (RFC 8628) — не на MVP: нужен
  сервер авторизации и учётки, плюс актуальная волна фишинга кодом устройства; вернуться вместе с B3. → R «Ключ
  автора», раздел «Решения и альтернативы». Основание: Looker `develop`/`deploy`, Grafana service accounts,
  GitHub fine-grained PAT, Netlify, `gh`.
- **В3 — ссылка черновика не публичная.** Черновик показывает данные инсталляции, поэтому: доступ по ключу автора
  (CLI и агент — заголовком) и в браузере — по одноразовому коду, обмененному на сессию (механизм кодов
  `reports-service`), ≥ 120 бит случайности, срок жизни черновика (например, 30 дней без публикации — удаление,
  как PR-схемы dbt), `no-referrer`, `noindex`, без сторонних скриптов; публичной бывает только боевая версия у
  инсталляции `public`. → R «Доступ к черновику», A «чужой ключ / без кода — 404», «истёкший — 410». Основание:
  W3C TAG Capability URLs, Vercel Standard Protection, Hex («ссылки не дают доступа»), Looker.
- **В4 — фрагменты встраивания из ответа `publish` ссылаются на отчёт, а не на версию.** Ответ: `<neral-report
  report="<id>" …>` + `tokenProvider` (для `signed`) и пример серверной выдачи токена, iframe, ссылка; параметры —
  заданные хостом (в токене / атрибутах) и редактируемые. Повторная публикация фрагмент не меняет. → R
  «Встраивание после publish». Основание: Metabase guest / modular, Hex, Looker.
- **В5 — рабочее пространство: CLI + скилл + `AGENTS.md`, без MCP.** `report init` / `pull` кладёт файлы пакета,
  `AGENTS.md` (правишь только файлы пакета; команды `report … --json`), `CLAUDE.md` со ссылкой, скилл
  `create-ai-report` в `.claude/skills/` и `.agents/skills/` (один `SKILL.md` по Agent Skills). Скилл
  переписывается под `draft` / `publish` без DSN; `report new --table` требует каталога базы — переносится в
  сервис (описание таблицы источника по ключу автора). Изоляцию агента на машине автора модуль не обещает
  (sandbox Claude Code по умолчанию выключен и читает `~/.ssh`); гарантия — серверная: DSN и ключа модели у автора
  нет. → R «Рабочее пространство», «Вне задачи». Основание: agentskills.io, Claude Code / Codex skills, agents.md,
  Claude Code sandboxing; MCP против CLI — вендорские замеры.
- **В6 — поставка CLI: тонкое колесо автора.** Колесо с CLI без `psycopg`, `starlette`, `cryptography` (и, по
  возможности, без `jsonschema` — валидирует сервис); установка `uv tool install` или `pip install --user` из
  каталога колёс (`--no-index --find-links`), колёса и скилл — артефакт инсталляции (скачать с сервиса одной
  командой). → R «Поставка», порог «размер поставки», A «установка без сети к PyPI». Основание: uv tools, `uv tool
  install --help` 0.9.8, `pyproject.toml`.
- **В7 — PNG листов — развилка для спеки (решить владельцу).** (а) сервис рендерит PNG — нужен Chromium в образе
  сервиса или отдельный рендерер (+сотни МБ на сервере, против `reports-service` В5); (б) CLI рендерит локально из
  HTML черновика — у автора `chrome-headless-shell` ~260 МБ (на медленной сети — первое скачивание дорого);
  (в) агент смотрит страницу черновика своим браузером. Рекомендация ресерча — (б) как сейчас, браузер у автора
  необязателен (без него — только `lint`), ссылку черновика открывает человек. Основание: `browser.py`, `du`.

## Не подтверждено

- Принимает ли `uv tool install` колесо по https-URL — в документации не найдено; надёжный путь — локальный
  каталог колёс (`--find-links`).
- Срок жизни превью у Evidence и кто его видит — документация не пишет.
- Цифры «CLI в 4–32 раза дешевле MCP» — вендорские замеры, без независимой проверки; вывод В5 на них не опирается.
- Масштаб фишинга кодом устройства (340+ организаций) — заметка CSA, сгенерирована с участием ИИ и без
  официального ревью; использована только как довод отложить device flow.
- Даты страниц Codex skills, agents.md, Hex, Evidence, Streamlit не указаны — проверены 2026-10-10.
- Срок черновика (30 дней) и предел числа версий черновика — гипотеза для спеки, источника-нормы нет.

## Источники

Все — дата обращения 2026-10-10.
- [Vercel: Environments](https://vercel.com/docs/deployments/environments)
- [Vercel: Deployment Protection](https://vercel.com/docs/deployment-protection)
- [Netlify CLI: Get started](https://docs.netlify.com/cli/get-started/)
- [Cloudflare Workers: Preview URLs](https://developers.cloudflare.com/workers/configuration/previews/)
- [Lightdash: CLI authentication](https://docs.lightdash.com/guides/cli/cli-authentication)
- [Grafana: API keys deprecated](https://grafana.com/whats-new/2025-02-10-api-keys-fully-deprecated-and-automatically-migrated-to-service-accounts/)
- [GitHub Docs: personal access tokens](https://docs.github.com/en/enterprise-server@3.20/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
- [gh auth login](https://cli.github.com/manual/gh_auth_login)
- [WorkOS: device authorization grant](https://workos.com/blog/oauth-device-authorization-grant); [Huntress: device code phishing](https://www.huntress.com/blog/tradecraft-tuesday-device-code-phishing-explained); [CSA research note 2026-03](https://labs.cloudsecurityalliance.org/research/csa-research-note-oauth-device-code-phishing-m365-20260325-c/)
- [W3C TAG: Good Practices for Capability URLs](https://w3ctag.github.io/capability-urls/)
- [Agent Skills: Specification](https://agentskills.io/specification)
- [Claude Code: Skills](https://code.claude.com/docs/en/skills); [Claude Code: Sandboxing](https://code.claude.com/docs/en/sandboxing)
- [Codex: Build skills](https://learn.chatgpt.com/docs/build-skills.md)
- [AGENTS.md](https://agents.md/)
- [Checkly: MCP vs CLI](https://www.checklyhq.com/blog/mcp-vs-cli-token-efficiency/); [Noqta](https://noqta.tn/en/blog/mcp-vs-cli-ai-agents-tool-protocol-comparison-2026); [PubNub](https://www.pubnub.com/blog/mcp-vs-cli-context-window-cost-blocks-ai)
- [uv: Tools](https://docs.astral.sh/uv/concepts/tools/)
- [Evidence: Publishing](https://docs.evidence.dev/publishing.md); [Evidence: Version control](https://docs.evidence.dev/features/version-control.md); [Evidence: Embedded analytics](https://docs.evidence.dev/features/embedded-analytics.md)
- [Observable: deprecating Observable Cloud](https://observablehq.com/release-notes/2025-04-15-deprecating-observable-cloud); [Observable: embeds](https://observablehq.com/documentation/embeds/)
- [Hex: Publish and share apps](https://learn.hex.tech/docs/share-insights/apps/publish-and-share-apps); [Hex: History and versions](https://learn.hex.tech/docs/explore-data/projects/history-and-versions); [Hex: Embedding](https://learn.hex.tech/docs/share-insights/embedding/public-and-private-embedding); [Hex: Signed embedding](https://learn.hex.tech/docs/share-insights/signed-embedding)
- [Streamlit CC: Edit your app](https://docs.streamlit.io/deploy/streamlit-community-cloud/manage-your-app/edit-your-app); [Share your app](https://docs.streamlit.io/deploy/streamlit-community-cloud/share-your-app)
- [Looker: Dev and prod mode](https://docs.cloud.google.com/looker/docs/dev-mode-prod-mode); [Version control and deploying](https://docs.cloud.google.com/looker/docs/version-control-and-deploying-changes); [Roles](https://docs.cloud.google.com/looker/docs/admin-panel-users-roles); [Signed embedding](https://docs.cloud.google.com/looker/docs/signed-embedding)
- [dbt: Environments](https://docs.getdbt.com/docs/dbt-platform-environments); [dbt: CI](https://docs.getdbt.com/docs/deploy/continuous-integration)
- [Metabase: Remote sync](https://www.metabase.com/docs/latest/installation-and-operation/remote-sync); [Guest embedding](https://www.metabase.com/docs/latest/embedding/guest-embedding); [Modular embedding](https://www.metabase.com/docs/latest/embedding/modular-embedding)
