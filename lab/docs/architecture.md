# Архитектура MVP v0.1

Статус: согласованный базовый стек; способ деплоя, изоляция и BI — рабочие гипотезы.

## Контуры

```mermaid
flowchart TD
  A[Admin CLI] --> C[Controller and state]
  C --> G[Gitea]
  C --> P[Compute provider]
  U[Candidate IDE and AI] -->|push main| G
  G -->|signed webhook| W[Deploy controller]
  W -->|checkout exact SHA and deploy| V[Dedicated candidate VM]
  P --> V
  subgraph Runtime
    V --> R[ClickHouse raw]
    R --> D[dbt core and marts]
    D --> B[BI app]
    F[Airflow] --> D
    F --> I[Python ingestion]
    I --> R
    S[Optional FastAPI sources] --> I
  end
  E[Trusted evaluator] -->|external checks| B
  E -->|read outputs| D
  E --> O[Results and archive]
```

Control plane: Gitea, Python controller/CLI, SQLite, webhook receiver, evaluator, Caddy. Хранит шаблоны и эталоны, состояние, ссылки на артефакты. Секреты отдельно от репозитория. Control plane никогда не импортирует или исполняет кандидатский код.

Runtime (гипотеза E03): отдельная временная VM на задание, Docker Compose. ClickHouse, Airflow с LocalExecutor и PostgreSQL, dbt Core с адаптером dbt-clickhouse, Evidence, Python; FastAPI источники на следующем этапе. Сеть и учётные данные изолированы. VM — не абсолютная гарантия; обязательны firewall, запрет доступа к metadata и control plane, ограничения egress/ресурсов, отсутствие общих секретов и проверка негативных сценариев.

## Стек

| Слой | Инструмент | Статус |
|---|---|---|
| Git | Gitea self-hosted, REST API | принят |
| DWH | ClickHouse | принят |
| Оркестрация | Apache Airflow | принят |
| Трансформации | dbt Core + dbt-clickhouse | принят |
| Runtime | Docker Compose, VM на задание | гипотеза |
| Deploy | подписанный webhook, Python deployment script/SSH | предложение |
| CLI | Python + Typer | предложение |
| State | SQLite | предложение |
| TLS/Proxy | Caddy | предложение |
| Airflow metadata | PostgreSQL, LocalExecutor | предложение |
| BI | Evidence; Superset позже | гипотеза |
| Данные | Python + Faker, raw ClickHouse | предложение |
| Источники | FastAPI (после raw пилота) | предложение |
| Проверка | dbt tests, Pytest, SQL assertions | предложение |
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
5. Evaluator извне проверяет именно развернутую версию. Не считать кандидатские логи/статус тестов доказательством корректности. Скрытые входы и эталонные выходы формируются отдельно.

## Структура (план)

controller/, providers/gitea.py, providers/compute.py, webhooks/, infrastructure/control-plane/, infrastructure/candidate-runtime/, templates/retail/, synthetic_data/, evaluator/, tests/, config/, docs/.

Шаблон кандидата: README.md, AGENTS.md, assignment.yaml, airflow/dags/, dbt/models/{staging,core,marts}/, dbt/tests/, bi/, ingestion/ (по роли), tests/, docker-compose.yml (для локального запуска). Инфраструктурная конфигурация и секреты управляющего сервера никогда не копируются в шаблон.

## Открытые вопросы

Провайдер VM с оплатой из РФ, размер VM и стоимость, версия Airflow/dbt/адаптера, доступность Evidence и подход к live/static BI, внешний доступ к Airflow и ClickHouse, политика хранения и восстановления, точный интерфейс evaluator. Все проверить экспериментами, не считать реализованными.
