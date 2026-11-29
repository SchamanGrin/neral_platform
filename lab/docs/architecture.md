# Архитектура MVP v0.2

Статус: согласованный базовый стек; способ деплоя, изоляция и BI — рабочие гипотезы.

## Место в Neral Platform

BI Lab отвечает за предметный жизненный цикл задания, а не за универсальное управление инфраструктурой. neral-devops владеет общим слоем облака, сетей, политик и lifecycle VM; neral-e2e — тестами и существующим стендом Trusted; neral-demo — сценариями и генераторами; BI Lab — Gitea, шаблонами, эталонами, методикой и результатами. Подробный контракт: [Sandbox](sandbox.md).

Предлагается использовать A2 и наработки neral-e2e `stand/a2` (`a2.py`, `stand.sh`, recipes); точка выделения общего кода определяется после E03. Не копировать provisioning в BI Lab и не переписывать существующий стенд целиком. Trusted/Untrusted — разные профили и границы доверия, не флаг на одной VM/сети.

## Контуры

~~~mermaid
flowchart TD
  subgraph Trusted["Доверенный контур Neral Platform"]
    A[Lab CLI / assignment state] --> C[Lab controller]
    C --> P[Shared compute lifecycle / devops]
    E[Trusted evaluator / neral-e2e] --> O[Results and archive]
    T[Templates and reference data / BI Lab]
    T --> E
  end
  subgraph Sandbox["Untrusted cloud boundary"]
    G[Dedicated external Gitea]
    subgraph V["VM per assignment"]
      R[ClickHouse raw] --> D[dbt marts] --> B[BI / API]
      F[Airflow] --> D
      S[Optional source emulators] --> R
    end
  end
  U[Candidate IDE and AI] -->|push main| G
  G -->|signed event via restricted endpoint| C
  P -->|provision and destroy| V
  C -->|deploy exact SHA| V
  E -->|restricted external checks| B
  E -->|read outputs| D
~~~

Control plane: доверенное управление заданиями, шаблоны, эталоны, состояние, ограниченный приём событий и архивы. Gitea для внешних пользователей размещается отдельно от управляющего контура и VM. Ключи облачного API, административные токены и скрытые тесты никогда не попадают в VM. SQLite/Python CLI — возможный минимум, только если существующих средств недостаточно.

Runtime: отдельная временная VM на задание (обязательная граница MVP; конкретная реализация E03), Docker Compose, ClickHouse, Airflow с LocalExecutor и PostgreSQL, dbt Core, BI, Python; FastAPI источники позже. Отдельный облачный контур, сетевой default deny, запрет доступа к metadata и внутренним сервисам, внешние квоты/TTL/удаление. Предлагаемый a2-sandbox отделён от a2-demo и a2-test; при недостаточной изоляции внутри тенанта — отдельный тенант или иной провайдер. Не считать изоляцию доказанной до E03.

## Стек

| Слой | Инструмент | Статус |
|---|---|---|
| Git | Gitea self-hosted, REST API | принят |
| DWH | ClickHouse | принят |
| Оркестрация | Apache Airflow | принят |
| Трансформации | dbt Core + dbt-clickhouse | принят |
| Runtime | Docker Compose, VM на задание, Untrusted | граница принята; реализация E03 |
| Deploy | подписанный webhook, Python deployment script/SSH | предложение |
| CLI | минимальный адаптер существующего стенда; Python/Typer при необходимости | предложение |
| State | SQLite | предложение |
| TLS/Proxy | выделенный внешний вход Sandbox, Caddy — кандидат | предложение |
| Airflow metadata | PostgreSQL, LocalExecutor | предложение |
| BI | существующий FastAPI/React/TypeScript или Evidence; Superset позже | гипотеза, reuse-first |
| Данные | адаптация neral-demo, raw ClickHouse | предложение |
| Источники | FastAPI (после raw пилота) | предложение |
| Проверка | neral-e2e/Pytest/SQL assertions, dbt tests, изолированный Playwright | предложение |
| Архив | защищённое локальное хранилище + backup; S3 позже | предложение |

Не используем встроенные Gitea Actions для исполнения недоверенного кода на общем runner. Coolify — альтернатива скрипту деплоя, не обязательная зависимость. Версии компонентов зафиксировать после проверки совместимости.

## Git и жизненный цикл

Gitea private org assignments, локальные аккаунты кандидатов. Техническая идентичность для создания аккаунтов (admin API) и отдельные ограниченные токены для репозиториев и чтения на деплое, если поддерживается выбранной версией. Отключить самостоятельную регистрацию; кандидат — write только своего репозитория, не admin. Сгенерировать одноразовые реквизиты безопасно; проверить отзыв сессий/ключей. GitHub-репозиторий платформы не является Gitea runtime.

Состояния: provisioning → ready → deploying → ready/deploy_failed → finishing → archived → destroyed; provision_failed и cleanup_failed сохраняют идентификаторы ресурсов для повторной очистки. Идентификатор задания связывает пользователя, репозиторий, VM, срок, версию шаблона, seed, deployed SHA и отчёты.

CLI: lab create --candidate ID --template retail --role fullstack --level middle --ttl 72h; lab list/status/deploy/evaluate/report/finish/destroy. Finish блокирует новые деплои, отзывает доступ, архивирует результат; destroy удаляет runtime после успешного сохранения (или явного административного решения). TTL проверяется периодически.

## Деплой

1. Webhook: проверить подпись, repository ID, ref refs/heads/main, commit SHA, состояние задания. Не доверять URL из тела события.
2. Записать событие/задачу, дедуплицировать; сериализовать по assignment ID.
3. По доверенной конфигурации получить код на VM с repo-scoped read-only доступом; не передавать admin/cloud credentials. Сборка и запуск только на VM.
4. Compose обновляет приложения; данные и конфигурация сохраняются в рамках задания. Airflow запускает DAG, dbt build, затем сборку/обновление BI по контракту. Healthcheck и статус с SHA.
5. Evaluator извне проверяет именно развернутую версию; не исполняет кандидатский код в доверенном процессе. Браузер/парсеры недоверенных ответов запускаются в ограниченной одноразовой среде без привилегированных секретов. Не считать кандидатские логи/статус тестов доказательством корректности. Скрытые входы и эталонные выходы формируются отдельно.

## Структура (план)

controller/, providers/gitea.py, webhooks/, infrastructure/candidate-runtime/, templates/, evaluator/, tests/, config/, docs/. Общий облачный адаптер и lifecycle принадлежат neral-devops; BI Lab вызывает минимальный контракт, не содержит собственного providers/compute.py. Сценарии/генераторы адаптировать из neral-demo; движок тестов — neral-e2e. Конкретная структура уточняется после E03/E01.

Шаблон кандидата: README.md, AGENTS.md, assignment.yaml, airflow/dags/, dbt/models/{staging,core,marts}/, dbt/tests/, bi/, ingestion/ (по роли), tests/, docker-compose.yml (для локального запуска). Инфраструктурная конфигурация и секреты управляющего сервера никогда не копируются в шаблон.

## Открытые вопросы

A2 Cloud — первый кандидат (существующие наработки); проверить изоляцию сети/тенанта, права API, внешние TTL/квоты и очистку, размер VM и стоимость. Также проверить версии Airflow/dbt, выбор BI (reuse neral-demo vs Evidence), внешний доступ к Airflow и ClickHouse, политику хранения/восстановления, точный интерфейс evaluator. Все проверить экспериментами, не считать реализованными.
