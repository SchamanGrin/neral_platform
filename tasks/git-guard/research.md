# git-guard — актуальная практика

Собрано 2026-10-09 (WebSearch, WebFetch, `gh api`, локальная проверка репозиториев). Для спеки
`tasks/git-guard/spec.md`.

Постановка ресерча: скилл `dev-pr-check` — проверка перед PR/вливом, что не утекает лишнее: чужие коммиты,
запрещённые файлы, крупные блобы, секреты **без внешних инструментов** (значения из локальных `.env`, шаблоны ключей,
IP, id облака).

## Вопросы

- Q1. Даёт ли GitHub (приватные репозитории, бесплатный тариф) хоть какую-то защиту от секретов?
- Q2. Как зрелые сканеры ищут секреты и какие у них пороги?
- Q3. Форматы ключей провайдеров, с которыми работает платформа (OpenRouter, Anthropic, OpenAI, GitHub, AWS, PEM, Yandex Cloud).
- Q4. Как выглядят идентификаторы облака Yandex Cloud (cloud / folder id)?
- Q5. Есть ли практика поиска известных значений из локальных конфигов?
- Q6. Какие IP считать безопасными в репозитории?
- Q7. Какие пороги размера файла приняты?
- Q8. Какой диапазон коммитов проверять и как выявлять «чужие» коммиты?
- Q9. Где исполняется проверка и как её обходят (git-хук, хук агента, скилл)?
- Q10. Состояние `gitleaks` — если позже решат ставить внешний инструмент.
- Q11. Как выводить находки, не раскрывая секрет?

## Ответы

### Q1. Защита на стороне GitHub

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Secret scanning для приватных — только у репозиториев организаций на Team/Enterprise Cloud с GitHub Secret Protection; у личных репозиториев — только Enterprise Cloud с EMU | GitHub Docs, About secret scanning (2026-10) | у нас нет |
| Push protection «для пользователей» включена по умолчанию, но только для **публичных** репозиториев; push protection уровня репозитория требует Secret Protection | GitHub Docs, Push protection for users (2026-10) | у нас нет |
| Аудит задачи: API отвечает 403 «Upgrade to GitHub Pro» на защиту веток | `journal.md`, 2026-10-09 | защита — только локальная |

### Q2. Как ищут секреты зрелые сканеры

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `gitleaks`: правило = regex + `keywords` (быстрый предфильтр) + необязательная `entropy`; у провайдерских правил — префикс, у `generic-api-key` — имя переменной (`key`, `secret`, `token`, `passw(or)d`…) и энтропия 3.5 | `gitleaks/config/gitleaks.toml`, v8.30.1 | та же схема переносима в скрипт: префиксные шаблоны — блок; «имя + энтропия» — предупреждение |
| `gitleaks` исключает по пути изображения, шрифты, lock-файлы, `node_modules`, `vendor`, `*.dist-info` | там же, глобальный allowlist | список исключений путей для скрипта |
| `detect-secrets`: энтропия base64 > 4.5, hex > 3.0 (по умолчанию) | обзоры и зеркала README `detect-secrets` (вторичные) | ориентир порога, если делать энтропийный слой |

### Q3. Форматы ключей провайдеров

| Провайдер | Шаблон | Источник (дата / версия) |
| --- | --- | --- |
| OpenRouter | `sk-or-v1-` + 64 hex в нижнем регистре (ключи API и управляющие — один префикс) | OpenRouter Docs, Guardrails → Secret formats (2026-10) |
| Anthropic | `sk-ant-api03-` / `sk-ant-admin01-` + тело, оканчивается на `AA` (в `gitleaks` — 93 символа + `AA`) | OpenRouter Secret formats; `gitleaks.toml` v8.30.1 |
| OpenAI | `sk-proj-` / `sk-svcacct-` / `sk-admin-`, маркер `T3BlbkFJ` | там же |
| GitHub | `ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_` + 36; `github_pat_` + 82 | там же |
| AWS | `AKIA`/`ASIA`/`ABIA`/`ACCA`/`A3T` + 16 `[A-Z2-7]` | там же |
| PEM | `-----BEGIN … PRIVATE KEY-----` | там же |
| Yandex Cloud, IAM-токен | `t1\.[A-Z0-9a-z_-]+[=]{0,2}\.[A-Z0-9a-z_-]{86}[=]{0,2}` | Yandex Cloud Docs, «Поиск секретов» (обновлено 2026-07-16) |
| Yandex Cloud, API-ключ | `AQVN[A-Za-z0-9_\-]{35,38}` | там же |
| Yandex Cloud, статический ключ | `YC[a-zA-Z0-9_\-]{38}` | там же |
| Yandex OAuth | `y[0-6]_[-_A-Za-z0-9]{55,199}` | там же |
| Yandex refresh / cookie / OIDC | `rt1\.…`, `c1\.…`, `yccs__[0-9a-f]{64}_[0-9a-f]{8}` | там же |

Yandex предупреждает: формат может меняться раньше документации. В `gitleaks` правила Yandex срабатывают только рядом
со словом `yandex` — мы используем шаблоны Yandex без этого условия (они достаточно специфичны).

### Q4. Идентификаторы облака

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Примеры cloud id и folder id начинаются с `b1g`, видимая часть 12 символов + 8 замаскированных (итого 20); у организации — `bpf…` | Yandex Cloud Docs, get-id облака и каталога (2026-10) | шаблон `\bb1g[a-z0-9]{17}\b` — **выведен по примерам**, формально не описан |
| Максимальная длина id ресурса — 50 символов, генерируется сервисом | Yandex Cloud API design guide, standard fields | точный формат не гарантирован → находка — предупреждение с подтверждением, не жёсткий блок |

### Q5. Поиск известных значений из локальных конфигов

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `detect-aws-credentials` (pre-commit-hooks) читает локальные файлы ключей и переменные окружения, берёт **только секретные поля** (`aws_secret_access_key`, `…_token`) и ищет их как точную подстроку; печатает первые 4 символа | `pre_commit_hooks/detect_aws_credentials.py`, `main` (2026-10) | прямой образец для слоя «значения из `.env`» |
| Локальные `.env` содержат и несекретное (`PGHOST`, `PGPORT`, `PGUSER`, `COMPOSE_PROJECT_NAME`, `WEB_PORT`) | проверка `demo`, `reports`, `reports-llm`, 2026-10-09 | брать только переменные с именами `*PASSWORD*`, `*TOKEN*`, `*KEY*`, `*SECRET*`; значения короче 8 символов и совпадающие с `.env.example` — пропускать, иначе ложные срабатывания |

### Q6. IP-адреса

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Частные сети: `10/8`, `172.16/12`, `192.168/16` (RFC 1918); для документации — `192.0.2/24`, `198.51.100/24`, `203.0.113/24` (RFC 5737) | RFC 1918, RFC 5737 | безопасные; плюс `127/8`, `0.0.0.0`, `169.254/16`, `100.64/10` (не проверялось отдельно — стандартные специальные диапазоны) |
| IP сервера и ssh-пользователь уже есть в `origin/main` `neral-reports` (`tasks/reports-service/README.md`, `journal.md`, коммит `a7adaa4`) | локальная проверка, 2026-10-09 | проверять только **добавляемые** строки, иначе проверка вечно красная; уже отправленное — отдельный вопрос владельцу |

### Q7. Крупные файлы

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| GitHub: предупреждение > 50 MiB, блок > 100 MiB; репозиторий желательно < 1 ГБ, строго < 5 ГБ | GitHub Docs, About large files (2026-10) | GitHub остановит только явный мусор — порог нужен свой |
| `check-added-large-files`: по умолчанию 500 КБ | pre-commit-hooks README (2026-10) | разумный порог; кэш OSM `demo` (файлы до 4,2 МБ) — в список разрешённых путей |
| Размер объектов: `git cat-file --batch-check='%(objecttype) %(objectname) %(objectsize) %(rest)'` на вход `git rev-list --objects <диапазон>` | git-cat-file docs (git 2.43 у нас) | проверяет блобы **всех** новых коммитов, а не только итогового дерева |

### Q8. Диапазон и «чужие» коммиты

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| pre-push получает на stdin `<local-ref> <local-sha> <remote-ref> <remote-sha>`; новая ветка — нулевой `remote-sha`, удаление — `(delete)` и нулевой `local-sha` | githooks docs (2026-10) | разбор входа в хуке |
| Стандартный пример `pre-push.sample` для новой ветки обходит **всю** историю | git `templates/hooks--pre-push.sample` | для нас неверно; диапазон — `git rev-list <tip> --not --remotes=origin` (только неотправленное), после `git fetch` |
| Удалённые ссылки отражают состояние на момент последнего `fetch` | git-rev-list (общая семантика, вторично) | `fetch` обязателен перед проверкой; при сбое сети — предупреждение, не молчаливый проход |
| Аудит: локальный `main` в `demo`, `reports` впереди `origin/main` (локальные вливы docs-веток) | `journal.md`, 2026-10-09 | «чужие» = коммиты диапазона, достижимые из локального `main`, но не из `origin/main`, и коммиты слияний чужих веток; показывать список, блокировать первые |

### Q9. Где исполняется проверка и как её обходят

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Ненулевой выход pre-push отменяет push целиком | githooks docs | хук = жёсткий барьер для людей и агентов |
| `git push --no-verify` отключает pre-push полностью | git-push docs | хук не защищает от намеренного обхода — правило в `AGENTS.md` |
| Claude Code: хук `PreToolUse` с `"if": "Bash(git push *)"` блокирует вызов при `exit 2`; `if` — «best-effort», тайм-аут хука **пропускает** вызов | Claude Code Docs, Hooks (2026-10) | дополнительный рубеж для агента (ловит и `gh pr create`), но не замена pre-push |
| Скилл — инструкция агенту, ничего не блокирует | — (свойство механизма) | скилл = ручной запуск и разбор находок; исполняет общий скрипт |

### Q10. `gitleaks` (на случай решения ставить внешний инструмент)

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Последний релиз v8.30.1 (2026-03-21), MIT, бинарник linux_x64 ~8,2 МБ; README: «feature complete», дальше только исправления безопасности; автор переходит на Betterleaks | `gh api`, README gitleaks (2026-10-09) | новые форматы ключей туда не попадут |
| Betterleaks v1.9.0 (2026-09-29), MIT, активен (push 2026-10-08), бинарник ~9,9 МБ | `gh api` (2026-10-09) | кандидат на будущее, если своих шаблонов станет мало; сейчас не нужен |

### Q11. Вывод находок

| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| `gitleaks --redact` (по умолчанию 100 %); `detect-aws-credentials` — первые 4 символа + `*` | README gitleaks; исходник detect-aws-credentials | вывод: файл, строка, коммит, правило, значение замаскировано (≤ 4 символов) |

## Выводы для спеки

- **В1. Барьер — локальный, в два слоя.** Один скрипт (`scripts/git-guard.sh` или аналог) + git-хук `pre-push` во всех
  репозиториях; скилл `dev-pr-check` вызывает тот же скрипт перед PR/вливом и разбирает находки. Хук `PreToolUse`
  Claude Code — по желанию владельца, только дополнение. → Решения и альтернативы спеки → основание: Q1, Q9.
- **В2. Проверяется только неотправленное и построчно по коммитам.** Диапазон `rev-list <tip> --not --remotes=origin`
  после `fetch`; секреты ищутся в добавленных строках **каждого** коммита (секрет, добавленный и удалённый в
  ветке, всё равно уйдёт в историю), а не в итоговом диффе. Ранее отправленное (IP сервера в `neral-reports`) не
  блокирует — это отдельный вопрос владельцу. → требование и критерий приёмки → Q6, Q8.
- **В3. Секреты без внешних инструментов — три слоя.** (а) точные значения секретных переменных локальных `.env*`
  (фильтр по имени, длина ≥ 8, без совпадений с `.env.example`) — блок; (б) префиксные шаблоны провайдеров из Q3 —
  блок; (в) «имя-ключ + высокая энтропия» — предупреждение. `gitleaks` не нужен: его ценность для нас — те же
  шаблоны, а он заморожен. → ответ на открытый вопрос 2 карточки → Q2, Q3, Q5, Q10.
- **В4. IP и id облака — с подтверждением, а не жёсткий блок.** Публичный IPv4 вне RFC 1918/5737/служебных и строка
  вида `b1g` + 17 символов — находка, снимается записью в список разрешённого (файл в репозитории). Формат id
  выведен по примерам — ложные срабатывания возможны. → Q4, Q6.
- **В5. Блобы и запрещённые файлы.** Порог 500 КБ на новый блоб (как `check-added-large-files`) со списком
  разрешённых путей (кэш OSM `demo`); запрещённые пути — `.env*` кроме `.env.example`, `*.db`, `*.sqlite*`, `*.dump`,
  `*.sql.gz`, `*.log`, `*.pem`, `*.key`, `id_*`, архивы, `*.whl`. Вывод — с маскировкой значения (≤ 4 символов). → Q7,
  Q11.

## Не подтверждено

- Точный формат cloud/folder id Yandex Cloud (20 символов, `b1g`) — выведен по замаскированным примерам документации.
- Длина тела ключа Anthropic (93 + `AA`) — только по правилу `gitleaks`, у Anthropic не найдено.
- Пороги энтропии `detect-secrets` (4.5 / 3.0) — по вторичным источникам; первоисточник (README проекта) не открыт.
- Служебные диапазоны `127/8`, `169.254/16`, `100.64/10` — знание модели, RFC отдельно не открывались.
- Поведение `--not --remotes` — из общей семантики `rev-list`; конкретная страница документации не найдена, проверить
  на практике в приёмке.

## Источники

- [GitHub Docs — About secret scanning](https://docs.github.com/en/code-security/secret-scanning/introduction/about-secret-scanning) — 2026-10-09
- [GitHub Docs — Push protection for users](https://docs.github.com/en/code-security/how-tos/secure-your-secrets/prevent-future-leaks/push-protection-for-users) — 2026-10-09
- [GitHub Docs — About large files](https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github) — 2026-10-09
- [gitleaks — config/gitleaks.toml](https://github.com/gitleaks/gitleaks/blob/master/config/gitleaks.toml) — 2026-10-09
- [gitleaks — README](https://github.com/gitleaks/gitleaks) — 2026-10-09
- [Betterleaks](https://github.com/betterleaks/betterleaks) — 2026-10-09
- [OpenRouter — Secret formats](https://openrouter.ai/docs/guides/features/guardrails/secret-formats.md) — 2026-10-09
- [Yandex Cloud — Поиск секретов Yandex Cloud](https://yandex.cloud/en/docs/security/operations/search-secrets) — 2026-10-09
- [Yandex Cloud — Получение id облака](https://yandex.cloud/en/docs/resource-manager/operations/cloud/get-id) — 2026-10-09
- [Yandex Cloud — Standard fields (API design guide)](https://yandex.cloud/en/docs/api-design-guide/concepts/standard-fields) — 2026-10-09
- [pre-commit-hooks — README](https://github.com/pre-commit/pre-commit-hooks) и [detect_aws_credentials.py](https://github.com/pre-commit/pre-commit-hooks/blob/main/pre_commit_hooks/detect_aws_credentials.py) — 2026-10-09
- [git — githooks](https://git-scm.com/docs/githooks), [git-push](https://git-scm.com/docs/git-push), [git-cat-file](https://git-scm.com/docs/git-cat-file) — 2026-10-09
- [git — hooks--pre-push.sample](https://code.googlesource.com/git/+/6d67a993b2a7c3e1a9c3688c92f28b237144c2fd/templates/hooks--pre-push.sample) — 2026-10-09
- [Claude Code Docs — Hooks](https://code.claude.com/docs/en/hooks) — 2026-10-09
- [RFC 5737](https://www.rfc-editor.org/rfc/rfc5737), [RFC 1918](https://www.rfc-editor.org/rfc/rfc1918) — 2026-10-09
