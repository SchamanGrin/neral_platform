# neral-devops — инфраструктура Neral platform

Машины, облако, DNS и общий вход, на которые выкатываются проекты `neral-demo`, `neral-reports` и
`neral-gw`. Код и выкатка самих сервисов — в их репозиториях.

| Машина | Назначение | Паспорт |
| --- | --- | --- |
| A2 Cloud, демо-машина | демо-стенд: demo, reports, шлюз | `servers/a2-demo/README.md` |

## Договорённости для проектов на демо-машине

Значения полей контракта (`contract.md`) для каждого сервиса машины. Это договорённость между проектами — в git;
меняется по `contract.md`, раздел 5.

| Проект | Домен | Порт на 127.0.0.1 | Каталог данных | Проект compose | Публичные пути | Путь здоровья | Порт источника | Контракт |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| demo | `demo.neral.tech` | 8080 | — (тома `neral-demo_*`) | `neral-demo` | `/*` | `/api/health` | `<HOST_PRIVATE_IP>:5433` (Postgres, для reports) | — (приведение — своей задачей) |
| reports | `reports.neral.tech` | `8090` | `/srv/reports` | `neral-reports` | `/health` `/v1/*` `/widget/*` `/embed/*` `/r/*` `/documents/*` `/static/*` `/author/*` | `/health` | — | `1.0.0` |
| шлюз | `gw.neral.tech` | 8100 | `/srv/gateway` | `neral-gw` | `/health` `/v1/*` | `/health` | — | — (приведение — своей задачей) |

TLS и порты 80/443 держит общий Caddy (`neral-edge`, `servers/a2-demo/edge/Caddyfile`) — он пропускает к сервису только
его публичные пути; сервис публикует свой порт только на `127.0.0.1` и своего Caddy на сервере не поднимает.

Первый запуск в клоне: `git config core.hooksPath .githooks`; данные окружения машины — `servers/<машина>/inventory.env`
по шаблону `inventory.env.example` (не в git, значения — у владельца).
