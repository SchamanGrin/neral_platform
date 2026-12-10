# Архитектура MVP v0.3

Статус: согласованный стек и решения владельца 2026-12-01 (эпик [neral_platform#1](https://github.com/SchamanGrin/neral_platform/issues/1)); выбор BI — открытый вопрос. Sandbox — в Яндекс Облаке, каталог `neral-sanbox` (решение 2026-12-01, [sandbox.md](sandbox.md)).

## Место в Neral Platform

BI Lab отвечает за предметный жизненный цикл задания, а не за универсальное управление инфраструктурой. `devops/` — облако, сети, паспорта машин; `e2e/` — стенд `e2e/stand/a2` и проверки; `demo/` — сценарии и генераторы; `lab/` — задания, шаблоны, платформенный runtime задания, методика и результаты. Контракт границы: [Sandbox](sandbox.md).

Lifecycle ВМ — клиент поверх API Яндекс Облака с командами `a2.py` (для Trusted-стенда A2 `a2.py` сохраняется); provisioning не копируется в `lab/`, стенд целиком не переписывается.

## Контуры

~~~mermaid
flowchart TD
  subgraph Test["Neral_test (Trusted, тестовый этап)"]
    C["lab-ctl: CLI lab, state, опрос Gitea, deploy, проверки, reaper, архив"]
    T["Шаблоны, приватные памятки интервьюера"]
    G["Gitea (отдельная ВМ)"]
    T --> C
  end
  subgraph Sandbox["Яндекс Облако, каталог neral-sanbox (Untrusted)"]
    subgraph V["ВМ задания: preemptible, compose платформы"]
      P["Caddy: страница задания, /airflow, /bi, ClickHouse HTTP"]
      R[ClickHouse raw] --> D[dbt marts] --> B[BI]
      F[Airflow] --> D
    end
  end
  U[Кандидат: IDE и AI] -->|push main| G
  U -->|https + пароль страницы| C
  C -->|опрос SHA main, статус коммита| G
  C -->|API Яндекс Облака: create / start / destroy| V
  C -->|ssh 22: каталоги решения на точном SHA, страница| V
  C -->|https 443: прокси страницы задания, проверки извне| P
~~~

Control plane (`lab-ctl`): CLI и state, опрос Gitea, деплой, генерация страницы задания, проверки, reaper, архивы, приватные памятки интервьюера. Входящих портов, кроме ssh владельца и https реверс-прокси страниц заданий, нет; публичный адрес постоянный. Ключ SA Яндекс Облака (роли только на каталог `neral-sanbox`), admin-токен Gitea и ssh-ключ ВМ заданий — только здесь, вне git.

Runtime: отдельная ВМ Intel Ice Lake 2 vCPU / 8 ГБ на задание (ADR-039; потолок 4/8) в каталоге `neral-sanbox` Яндекс Облака, прерываемая, без сервисного аккаунта, с динамическим публичным IP, открытым только для `lab-ctl` (ssh и https). Платформенный Docker Compose с закреплёнными образами: ClickHouse, Airflow (LocalExecutor + PostgreSQL), dbt Core, BI, Caddy. Кандидат видит только сервисы через `lab-ctl`-прокси по паролю; ssh, Docker и compose ему недоступны. Сетевые правила — [sandbox.md](sandbox.md), «Сети: Яндекс Облако».

На этапе пилота `lab-ctl` и Gitea переносятся на ВМ в `Neral_analytics`; ВМ заданий остаются в каталоге `neral-sanbox`.

## Стек

| Слой | Инструмент | Статус |
|---|---|---|
| Git | Gitea self-hosted, REST API, без webhooks и Actions | принят |
| DWH | ClickHouse | принят |
| Оркестрация | Apache Airflow, LocalExecutor, PostgreSQL метаданных | принят |
| Трансформации | dbt Core + dbt-clickhouse | принят |
| Runtime | Docker Compose платформы, ВМ на задание в Яндекс Облаке (каталог `neral-sanbox`), preemptible 2/8 | принят 2026-12-01, размер уточнён 2026-12-02 (ADR-039); сеть — авто-`default` каталога + группа `task-vm` ([sandbox.md](sandbox.md)) |
| Deploy | опрос Gitea раз в 30 с с `lab-ctl`, выгрузка каталогов решения по ssh | принят |
| Вход кандидата | Отдельное имя `<assignment-id>.lab.neral.tech` → `lab-ctl` → Caddy ВМ задания, страница под паролем | ADR-041: A-запись на задание и публично доверенный HTTPS с автопродлением; в #40 проверено одно общее имя, уникальные имена/lifecycle ещё не реализованы |
| CLI | Python, `lab` поверх `a2.py` и скриптов `lab/scripts` | предложение |
| State | SQLite на `lab-ctl` | предложение |
| BI | FastAPI + React + TypeScript, платформенный образ `lab/runtime/bi` (ADR-014); публикуется Caddy по префиксу `/bi/`, отдельный внешний origin — контракт C1 | принято в B2 (код), живая проверка на A2 — следующий блок |
| Данные | генератор `lab/gen` → CSV + `manifest.json` → ClickHouse raw (детерминированный seed, полная замена загрузчиком) | принято в B1 (retail_small, ADR-040) |
| Источники | FastAPI (после raw-пилота) | позже |
| Проверка | pytest/SQL на `lab-ctl`, dbt tests, Playwright в одноразовом контейнере | предложение |
| Архив | каталог на `lab-ctl` + резервная копия; S3 позже | предложение |

Версии компонентов фиксируются по результатам B2.

## Git и жизненный цикл

Gitea: org assignments, локальные аккаунты кандидатов, регистрация отключена, кандидат — write только своего репозитория. Admin-токен — только на `lab-ctl`. Репозиторий кандидата создаётся из версии шаблона.

Сроки managed `review-retained`: `candidate_deadline` — окончание работы кандидата (таймер на `lab-ctl` вызывает `finish`); автоматического удаления нет, сохранённые диски оплачиваются до ручного `destroy`. Только legacy A3/A4 используют `vm_deadline` для удаления reaper'ом.

Состояния: provisioning → ready → deploying → ready/deploy_failed → finishing → finished (ВМ awaiting_review/STOPPED) → review_running → destroyed; provision_failed и cleanup_failed сохраняют идентификаторы ресурсов. Идентификатор задания связывает кандидата (псевдоним), репозиторий, ВМ, сроки, версию шаблона, seed, deployed SHA и отчёты.

CLI: `lab create --candidate ID --template retail --role fullstack --level middle --duration 72h`; `lab list/status/deploy/report/finish/review-start/destroy`. `finish` (#42): фиксация сдачи (сданный SHA и отдельно deployed SHA, повтор не перезаписывает) → закрытие автодеплоя задания → immutable архив кода и репозиторных материалов вне ВМ с integrity verify → отзыв доступа Gitea и остановка входа/туннеля → `awaiting_review` и STOPPED с сохранением дисков; удаление ВМ — отдельная ручная `destroy`, доступ кандидата не возвращается; повтор безопасен. `review-start` запускает среду только по подтверждённой сдаче (ВМ STOPPED, revoke и закрытие входа подтверждены), а сдачу по `candidate_deadline` доводит per-assignment systemd timer `neral-lab-lifecycle@` на `lab_ctl` (тот же `lab_lifecycle.py finish`, без удаления); отдельного входа проверяющего в MVP нет — проверка идёт операторским доступом в sandbox. Ручной разбор и защита у интервьюера — вне lifecycle: архивирование не ждёт интервьюера, но удаление retained ВМ выполняется вручную (C4, [neral_platform#14](https://github.com/SchamanGrin/neral_platform/issues/14)). Предметного evaluator и автоматических предметных баллов нет (ADR-040). Пароль страницы задания записывается в файл 600 на `lab-ctl`, владелец передаёт его кандидату сам.

## Деплой

1. Опрос: раз в 30 с `lab-ctl` читает SHA `main` каждого активного задания через API Gitea. Новый SHA и деплой не идёт — запуск; во время деплоя новые SHA ждут, затем разворачивается последний.
2. `lab-ctl` выгружает каталоги решения (`airflow/dags/`, `dbt/`, `bi/`) на точном SHA по allowlist и передаёт по ssh. Остальные файлы репозитория (в т. ч. свой compose/Dockerfile) на ВМ не попадают.
3. На ВМ каталоги заменяются в смонтированных томах, перезапускаются затронутые сервисы, запускается DAG (load raw → `dbt build` → обновление BI). Код решения не собирается в образы; пакеты — только из образов платформы.
4. Статус `ready`/`deploy_failed` с хвостом лога: в state, статус коммита в Gitea, страница задания.
5. Оценка — ручное ревью и обсуждение развёрнутого результата (открытая методология, ADR-040): эталона, скрытых наборов и автоматических предметных баллов нет; проверяется работоспособность деплоя и открытые технические проверки, выводы и аргументация оценивает интервьюер с приватной памяткой.

## Структура (план)

- `lab/runtime/` — платформа ВМ задания: compose, Dockerfile'ы, конфиги ClickHouse/Airflow/Caddy, загрузка данных и пересчёт.
- `lab/template/` — шаблон кандидата; `lab/private/` — закрытые проверки (структура).
- `lab/scripts/` — provision, deploy, gitea_api, build_template; `lab/gitea/` — compose и README Gitea.
- `lab/docs/experiments/` — отчёты опытов.
- Lifecycle и reaper — клиент Яндекс Облака рядом с `e2e/stand/a2/` (точное место — задача A3); паспорта машин и каталога — `devops/servers/{lab-ctl,neral-sanbox}/`.

Шаблон кандидата (`lab/template/larch_valley/`, #37): `README.md` (задание), `AGENTS.md` (правила и AI-агенты),
`docs/raw.md` (словарь raw-слоя), `bi/` (минимальный starter: `api/main.py`, `frontend/index.html`, `frontend/src/**`).
`airflow/dags/` и `dbt/` кандидат добавляет сам, если они нужны: обязательного конвейера нет. Без `docker-compose.yml`: кандидат работает со своей ВМ через страницу задания, локальный стек не нужен. Конфигурация платформы, секреты и приватные памятки интервьюера в шаблон не попадают; готовых витрин, формул ROMI, DAG и дашборда решения в среде нет (B2, [neral_platform#9](https://github.com/SchamanGrin/neral_platform/issues/9)).

Отдельный минимальный комплект B3 для retail_small (`lab/template/README.md`, `AGENTS.md`, `assignment/`, `dataset/`) описан в [handout-b3.md](handout-b3.md). Это не замена шаблона Larch Valley; CSV выдаются отдельно оператором, приватные материалы и генератор кандидату не передаются.

## Открытые вопросы

Выбор BI, вынос браузерных проверок на отдельную ВМ, длительность задания и рубрика, политика хранения. Проверяются в задачах эпика, не считаются решёнными.
