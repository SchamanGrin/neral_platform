# workflow-tune — актуальная практика

Собрано 2026-10-10 (WebSearch/WebFetch, два субагента; Claude Code 2.1.296 на машине). Для спеки
`tasks/workflow-tune/spec.md`; диагноз — `analysis.md`. Прошлый ресерч `tasks/token-economy/research.md` (цена длинной
сессии, `/clear`, окно автосжатия) переиспользован, не повторяется.

## Вопросы
- Q1. Handoff между сессиями: progress-файл, «следующий шаг», индекс задач, `SessionStart`-хук.
- Q2. Контекст для больших документов: чтение по разделам, progressive disclosure, субагенты; измеренный эффект.
- Q3. Учёт токенов без участия модели: хуки, OpenTelemetry, `ccusage`.
- Q4. Git worktrees для параллельных сессий: где, именование, очистка, ловушки.
- Q5. Правила хуками и permissions вместо текста инструкций.
- Q6. Чек-лист принципов для спек и сверка до показа.
- Q7. Удалённый прогон тестов по ssh: прогресс, таймауты, фон вместо `sleep`.
- Q8. Секреты в транскриптах: как не допустить значений `.env` в вывод.

## Ответы

### Q1. Handoff
| Что есть | Источник (дата / версия) | Для нас |
| --- | --- | --- |
| Для long-running agents: `claude-progress.txt` (читается в начале, обновляется в конце сессии), список фич в JSON со статусом `passes` (JSON модель портит реже Markdown), `git log` в начале сессии | [Anthropic, Effective harnesses](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents) (2025-11-26) | карточка с «Следующим шагом» — то же самое; индекс задач — аналог feature list |
| Сессия 2 с заметками сессии 1: 4 чтения файлов вместо 8, пик контекста 172K вместо 334K (одиночные прогоны, Sonnet 4.6) | [Cookbook, context engineering tools](https://platform.claude.com/cookbook/tool-use-context-engineering-context-engineering-tools) (2026-03-20) | единственная цифра по эффекту handoff; вендорская, порядок совпадает с нашей П1 |
| `SessionStart` (matcher `startup`/`resume`/`clear`/`compact`/`fork`) инжектирует контекст: stdout или `hookSpecificOutput.additionalContext`, лимит 10 000 символов, больше — в файл без уведомления модели | [Hooks](https://code.claude.com/docs/en/hooks) (2026-10) | индекс активных задач можно подавать хуком на `startup`/`clear`, без поиска агентом; держать <10 тыс. символов |
| Auto memory машинно-локальна, грузится первые 200 строк / 25 КБ `MEMORY.md`, в субагенты не попадает; CLAUDE.md переживает `/compact` | [Memory](https://code.claude.com/docs/en/memory) | правила из памяти не видят Codex, субагенты и другая машина — их место в репозитории |
| Сообщество: стандарта `HANDOFF.md` нет; общий шаблон — состояние, решения с причинами, блокеры, один «immediate next step», ссылки вместо пересказа | [every.to ce-handoff](https://every.to/compound-engineering/guides/ce-handoff/) (2026) | формат строки «Следующий шаг» — одно действие + ссылка |
| Backlog.md (задача = Markdown-файл, MIT), Task Master (`next_task`, MIT + Commons Clause) | [Backlog.md](https://github.com/MrLesk/Backlog.md), [Task Master](https://github.com/eyaltoledano/claude-task-master) (2026-10) | зависимость не нужна: индекс — один файл |
| Codex: `codex resume [--last]`, `/compact` | [Codex CLI commands](https://learn.chatgpt.com/docs/developer-commands?surface=cli) (2026-10) | для ревью Codex handoff — те же файлы задачи |

### Q2. Контекст для больших документов
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Приёмы: just-in-time загрузка по ссылкам, structured note-taking, субагенты, compaction, очистка результатов тулов | [Effective context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) (2025-09-29) | «оглавление → раздел» = just-in-time |
| Context editing: −84% токенов на 100-ходовом eval; с memory tool +39% качества | [Context management](https://claude.com/blog/context-management) (2025-09-29) | вендорская цифра API, не Claude Code |
| Скиллы: в контексте только `description` (до 1 536 символов), тело — при вызове; `SKILL.md` ≤500 строк, детали — во вспомогательных файлах | [Skills](https://code.claude.com/docs/en/skills) (2026-10) | длинные скиллы `dev-*` резать на тело + справочные файлы |
| Субагент возвращает итог (обычно 1–2 тыс. токенов), но тратит свои токены | [Sub-agents](https://code.claude.com/docs/en/sub-agents) | субагент для чтения спеки 80 КБ оправдан только при разовом чтении |
| Codex склеивает `AGENTS.md` от корня к cwd, лимит `project_doc_max_bytes` 32 KiB — остальное отбрасывается | [Codex AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md) (2026-10) | рост корневого `AGENTS.md` ограничен для Codex; правила — в скиллы |

### Q3. Учёт токенов без модели
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Все хуки получают `session_id`, `transcript_path`, `cwd`; `SubagentStop` — ещё `agent_transcript_path` | [Hooks](https://code.claude.com/docs/en/hooks) | `tokens.py --append` можно звать из хука, модель в учёте не участвует |
| `SessionEnd` (`reason`: `clear`, `resume`, `logout`, `prompt_input_exit`, `other`), бюджет 1,5 с, меняется `CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS` | там же | `/clear` между этапами = `SessionEnd` → естественная точка записи лога; разбор большого транскрипта может не уложиться — поднять таймаут или писать в фоне |
| OpenTelemetry: `CLAUDE_CODE_ENABLE_TELEMETRY=1`, метрики `claude_code.token.usage` (input/output/cacheRead/cacheCreation), `claude_code.cost.usage`; стоимость — оценка по прайсу | [Monitoring](https://code.claude.com/docs/en/monitoring-usage) | нужен коллектор — лишняя инфраструктура для одного владельца |
| statusline получает `cost.total_cost_usd`, `context_window.*` | [Statusline](https://code.claude.com/docs/en/statusline) | владелец видит размер контекста без запроса к модели |
| `ccusage` — MIT, сторонний, v20.0.28 от 2026-10-10 | [ccusage](https://github.com/ryoppippi/ccusage) | альтернатива `tokens.py`, но новая зависимость (npm); привязки к задаче нет |

### Q4. Git worktrees
| Что есть | Источник | Для нас |
| --- | --- | --- |
| `claude -w <name>` → `.claude/worktrees/<name>/`, ветка `worktree-<name>`; советуют в `.gitignore`; `EnterWorktree` на путь вне `.claude/worktrees/` — с подтверждением | [Worktrees](https://code.claude.com/docs/en/worktrees) (2026-10) | решение владельца `wt/` расходится со встроенным путём; цена — подтверждение при `EnterWorktree(path)`. Ветка `worktree-<name>` не совпадает с нашим `docs/<задача>` |
| `.worktreeinclude` копирует игнорируемые файлы (`.env` по умолчанию не копируется); хуки `WorktreeCreate`/`WorktreeRemove` заменяют логику git | там же | `.env` в рабочие копии не копировать — меньше мест утечки |
| `${CLAUDE_PROJECT_DIR}` в хуках указывает на основной checkout, `cwd` — на worktree; «don't ask again» пишется в `settings.local.json` основного | там же | хуки задачи писать через `cwd`, а не `CLAUDE_PROJECT_DIR` |
| Codex app: деревья в `$CODEX_HOME/worktrees`, хранит 15 последних, ветку нельзя выбрать в двух местах | [Codex worktrees](https://learn.chatgpt.com/docs/environments/git-worktrees) (2026-10) | Codex-ревью читает наш `wt/` как обычный каталог |
| Git 2.56: `refs/` (в т.ч. `refs/stash`) и config общие, `HEAD` своё; очистка `git worktree remove`, `prune`, `lock --reason`, `repair` после переноса | [git-worktree](https://git-scm.com/docs/git-worktree), [git-stash](https://git-scm.com/docs/git-stash) (2.56.0) | stash общий — подтверждено; правило «без голого `git stash`» — в `AGENTS.md`; `prune` — в чистку |
| У нас `core.hooksPath=.githooks` — относительный, разрешается в каталоге каждого дерева; хук `pre-commit` работает в `wt/` из закоммиченной копии | проверено `git rev-parse --git-path hooks` (2026-10-10) | защита `main` действует и в рабочих копиях |
| Ловушки: общие порты и БД, `git checkout main` в дереве падает | [Upsun](https://developer.upsun.com/posts/ai/git-worktrees-for-parallel-ai-coding-agents), [OpenReplay](https://blog.openreplay.com/git-worktrees-ai-agents/) (2026) | правило «в рабочей копии оставайся на её ветке» |

### Q5. Принуждение вместо текста
| Что есть | Источник | Для нас |
| --- | --- | --- |
| CLAUDE.md — «context, not enforced configuration»; промпт формирует намерение, но не меняет, что разрешено | [Permissions](https://code.claude.com/docs/en/permissions), [Memory](https://code.claude.com/docs/en/memory) | объясняет П6: правило в `AGENTS.md` нарушается — нужен запрет в настройках |
| `deny` по имени тула без аргументов убирает тул из контекста модели; порядок deny → ask → allow, deny из любого scope перекрывает allow | [Permissions](https://code.claude.com/docs/en/permissions) | `"deny": ["AskUserQuestion"]` в корневом `.claude/settings.json` — П6 закрывается конфигом |
| Шаблоны Bash с аргументами — «fragile»; для запретов по содержимому команды — `PreToolUse`-хук (exit 2 или `permissionDecision: deny` с причиной, которую видит модель) или sandbox | там же; [Hooks](https://code.claude.com/docs/en/hooks) | запрет подгрузки `.env` — хуком, не шаблоном `Bash(...)` |
| Решение хука «allow» не обходит deny правил | [Permissions](https://code.claude.com/docs/en/permissions) | хуки и deny сочетаются без конфликтов |

### Q6. Чек-лист принципов для спек
| Что есть | Источник | Для нас |
| --- | --- | --- |
| spec-kit (v1.1.3, 2026-10-09, MIT): в шаблоне плана раздел `Constitution Check` — «GATE: Must pass before Phase 0 research. Re-check after Phase 1 design» | [plan-template](https://raw.githubusercontent.com/github/spec-kit/main/templates/plan-template.md) | раздел «Сверка с принципами» в шаблоне спеки, ворота до показа владельцу |
| `/analyze` — только чтение; нарушение MUST из constitution всегда CRITICAL; правится спека, не принцип; смена принципа — отдельное решение | [analyze.md](https://raw.githubusercontent.com/github/spec-kit/main/templates/commands/analyze.md) | принцип меняет только владелец; агент правит спеку |
| `/checklist` — «unit tests for requirements writing»: полнота, однозначность, измеримость | [checklist.md](https://raw.githubusercontent.com/github/spec-kit/main/templates/commands/checklist.md) | пункты чек-листа — проверяемые вопросы «есть ли в спеке X», не пожелания |
| Kiro: steering-файлы в `.kiro/steering/`, режимы `always`/`fileMatch`/`manual`/`auto` | [Kiro steering](https://kiro.dev/docs/steering/) (без даты) | чек-лист принципов грузить по требованию из `dev-spec`, не постоянно |

### Q7. Удалённый прогон по ssh
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Bash `run_in_background` даёт ID; по таймауту команда уходит в фон, кроме начинающихся с `sleep`; `Monitor` присылает строки вывода событием, без опроса | [Tools reference](https://code.claude.com/docs/en/tools-reference), [Interactive mode](https://code.claude.com/docs/en/interactive-mode) (2026-10) | ожидание прогона — фон + `Monitor` по логу; `sleep`-опрос не использовать (в `analysis.md` — 4 ошибки) |
| `BASH_DEFAULT_TIMEOUT_MS` 120 000, `BASH_MAX_TIMEOUT_MS` 600 000 | [Env vars](https://code.claude.com/docs/en/env-vars) | прогон >10 мин — только фоном |
| Паттерн: `tmux new-session -d` / `nohup` с логом в файл, потом `tail` / `capture-pane` | блоги 2026 ([agentsroom](https://agentsroom.dev/vi/blog/keep-a-coding-agent-running-on-a-server-after-ssh-disconnects)) | прогон на A2 переживает обрыв ssh; лог на A2 — источник для отчёта |
| ssh: `ServerAliveInterval` по умолчанию 0; при 15 с и `CountMax` 3 обрыв ловится за ~45 с; `ControlMaster auto` + `ControlPersist` переиспользуют соединение, `ControlPath` с `%C` | [ssh_config](https://man.openbsd.org/ssh_config) | опции в `~/.ssh/config` хоста A2 (вне git); ускоряет серии ssh-команд |
| pytest: `-v`, `-rA` (сводка по всем исходам), `--durations=10` | [pytest output](https://docs.pytest.org/en/stable/how-to/output.html) (9.x) | стандартные флаги прогона в `dev-test-fix` |

### Q8. Секреты в транскриптах
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Официальный пример `deny`: `Read(./.env)`, `Read(./.env.*)`; запрет только для file tools — Bash его обходит | [Settings](https://code.claude.com/docs/en/settings), [Permissions](https://code.claude.com/docs/en/permissions) | deny Read нужен, но недостаточен |
| Sandbox ограничивает только shell; `credentials.envVars` с `mode: mask`/`deny` и `credentials.files` с `mask` (с v2.1.221) — единственный встроенный механизм скрыть значение от команды; встроенной редакции вывода нет | [Sandboxing](https://code.claude.com/docs/en/sandboxing) | у нас 2.1.296 — доступно; применимость к ssh/`yc` проверить в спеке |
| Knostic: Claude Code подгружал переменные из `.env` проекта; советы — deny, `.env` вне проекта, vault | [Knostic](https://www.knostic.ai/blog/claude-cursor-env-file-secret-leakage) (2025-12-16) | `.env` облака уже вне репозитория — правильно |
| `op run`: в окружении ссылки `op://…`, значения — только дочернему процессу | [1Password CLI](https://www.1password.dev/cli/secrets-environment-variables/) | паттерн «секрет только в процесс»; сам 1Password — новая зависимость |
| Codex `shell_environment_policy` по умолчанию вычищает переменные с KEY/SECRET/TOKEN, но чтению `.env` как текста не мешает | коммиты и блоги, не официальная дока | для ревью Codex (только чтение) риск ниже |
| gitleaks v8.30.1 (2026-03-21, MIT, «feature complete»); trufflehog v3.99.2 (2026-10-08, AGPL-3.0) | [gitleaks](https://github.com/gitleaks/gitleaks), [trufflehog](https://github.com/trufflesecurity/trufflehog) | ловят секреты в коммитах, не в транскрипте; `dev-pr-check` уже покрывает |

## Выводы для спеки
- **В1. Handoff — файл + хук, а не поиск.** Индекс активных задач (одна строка на задачу: репозиторий, этап, ветка,
  рабочая копия, следующий шаг) подаётся хуком `SessionStart` на `startup`/`clear` (≤10 тыс. символов). Меняет
  предложение 1: агент не ищет задачу — она в контексте с первого ответа. Основание: Hooks; Effective harnesses;
  cookbook (вдвое меньше чтений и пика).
- **В2. Учёт — хуком `SessionEnd`/`Stop`, без модели.** `tokens.py --append` вызывается хуком по `transcript_path`;
  задача — по `cwd` (рабочая копия `wt/<репо>-<задача>`) или по индексу. Меняет предложение 2: из этапов уходят чтения
  `model-log.md` (87 за два дня). Риск: бюджет `SessionEnd` 1,5 с — запуск в фоне или поднятый таймаут. OTel и
  `ccusage` — не брать (инфраструктура / новая зависимость). Основание: Hooks; Monitoring; ccusage.
- **В3. Запреты — конфигом, не текстом.** `deny: ["AskUserQuestion"]`, `Read(./.env)`, `Read(./.env.*)` в корневом
  `.claude/settings.json`; `PreToolUse`-хук на Bash, отклоняющий `source`/`.`/`set -a` и `cat` файлов `.env` с
  причиной для модели. Меняет предложения 4 и 6: из «правило в `AGENTS.md`» в «запрет в настройках». Основание:
  Permissions («context, not enforced configuration»; Bash-шаблоны fragile); Hooks.
- **В4. Чек-лист принципов — ворота в шаблоне спеки.** Файл принципов-запретов в репозитории (не в памяти агента:
  она машинно-локальна и не видна субагентам и Codex); в спеке раздел «Сверка с принципами» с отметкой по каждому
  пункту до показа; нарушение — правится спека, принцип меняет владелец. Меняет предложение 5: принципы из памяти
  переносятся в файл. Основание: spec-kit plan-template, analyze; Memory.
- **В5. Рабочие копии `wt/` — с правилами git.** Решение владельца (`wt/`) расходится со встроенным
  `.claude/worktrees/` — допустимо, цена: подтверждение при `EnterWorktree(path)`. В `AGENTS.md`: оставаться на ветке
  своей копии, не голый `git stash` (stash общий), `.env` не копировать, чистка `git worktree remove` + `prune`;
  хуки — через `cwd`, не `CLAUDE_PROJECT_DIR`. Защита `main` работает в `wt/` (проверено). Основание: Worktrees;
  git-worktree 2.56.
- **В6. Чтение по разделам и короткие скиллы.** Спеки 50–80 КБ — оглавление и `Read` по диапазону; `SKILL.md` ≤500
  строк, справочное — отдельными файлами. Рост `AGENTS.md` ограничен 32 KiB у Codex. Меняет предложение 3: добавить
  требование к размеру скиллов. Основание: Skills; Codex AGENTS.md; context engineering.
- **В7. Прогон на A2 — фоном с логом.** Тесты на A2 в `tmux`/`nohup` с логом в файл; у агента — `run_in_background`
  + `Monitor` по хвосту лога, не `sleep`; pytest `-v -rA --durations=10`; ssh `ServerAliveInterval=15`,
  `ControlMaster`/`ControlPersist` в `~/.ssh/config` (вне git). Дополняет предложение 4. Основание: Tools reference;
  ssh_config; pytest.
- **В8. Секреты — значения только в процесс.** Подгрузка `.env` — не `source` в общую оболочку, а `--env-file` (Docker Compose) или
  обёртка, передающая значения только дочернему процессу, без эха; запрет хуком (В3); проверить `credentials.envVars mask` sandbox для ключей облака.
  Встроенной редакции вывода нет — защита только до вывода. Основание: Sandboxing; Knostic; 1Password CLI.

## Не подтверждено
- Независимых измерений эффекта handoff/progress-файлов нет — только вендорские цифры Anthropic и одиночные прогоны
  cookbook. Ожидаемое снижение П1 — гипотеза, проверять по `tokens.py` после внедрения.
- Отстаёт ли запись транскрипта от момента `Stop`/`SessionEnd` (полнота последних строк для `tokens.py`) — формулировки
  доков расходятся; проверить на живой сессии.
- `deny: ["AskUserQuestion"]` — по тексту доков работает для любого тула по имени; на этом туле отдельно не проверено.
- Работает ли `credentials.envVars mask` для ssh-сессий и CLI `yc` — не проверено.
- Блокировка команд, начинающихся с `sleep`, как отдельное правило в доках не описана — известна по ошибкам в
  транскриптах (`analysis.md`, раздел 3).
- Утечки `.env` через агентов в эксплуатации — только вторичные источники; номер issue в `anthropics/claude-code` не
  найден.

## Источники
Обращение 2026-10-10.
- [Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents)
- [Effective context engineering for AI agents](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)
- [Context management](https://claude.com/blog/context-management)
- [Cookbook: context engineering tools](https://platform.claude.com/cookbook/tool-use-context-engineering-context-engineering-tools)
- Claude Code docs: [hooks](https://code.claude.com/docs/en/hooks), [memory](https://code.claude.com/docs/en/memory),
  [skills](https://code.claude.com/docs/en/skills), [sub-agents](https://code.claude.com/docs/en/sub-agents),
  [worktrees](https://code.claude.com/docs/en/worktrees), [permissions](https://code.claude.com/docs/en/permissions),
  [settings](https://code.claude.com/docs/en/settings), [sandboxing](https://code.claude.com/docs/en/sandboxing),
  [monitoring-usage](https://code.claude.com/docs/en/monitoring-usage), [statusline](https://code.claude.com/docs/en/statusline),
  [tools-reference](https://code.claude.com/docs/en/tools-reference), [env-vars](https://code.claude.com/docs/en/env-vars),
  [interactive-mode](https://code.claude.com/docs/en/interactive-mode)
- Codex: [AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md),
  [skills](https://learn.chatgpt.com/docs/build-skills), [worktrees](https://learn.chatgpt.com/docs/environments/git-worktrees),
  [CLI commands](https://learn.chatgpt.com/docs/developer-commands?surface=cli)
- [GitHub spec-kit](https://github.com/github/spec-kit) — шаблоны `plan-template.md`, `commands/analyze.md`, `commands/checklist.md`
- [Kiro steering](https://kiro.dev/docs/steering/), [agents.md](https://agents.md/)
- [git-worktree](https://git-scm.com/docs/git-worktree), [git-stash](https://git-scm.com/docs/git-stash), [ssh_config](https://man.openbsd.org/ssh_config), [pytest output](https://docs.pytest.org/en/stable/how-to/output.html)
- [ccusage](https://github.com/ryoppippi/ccusage), [Backlog.md](https://github.com/MrLesk/Backlog.md), [Task Master](https://github.com/eyaltoledano/claude-task-master)
- [Knostic: .env leakage](https://www.knostic.ai/blog/claude-cursor-env-file-secret-leakage), [1Password CLI](https://www.1password.dev/cli/secrets-environment-variables/), [gitleaks](https://github.com/gitleaks/gitleaks), [trufflehog](https://github.com/trufflesecurity/trufflehog)
- Блоги о worktrees: [Upsun](https://developer.upsun.com/posts/ai/git-worktrees-for-parallel-ai-coding-agents), [OpenReplay](https://blog.openreplay.com/git-worktrees-ai-agents/); handoff: [every.to](https://every.to/compound-engineering/guides/ce-handoff/)
