# neral-devops — инфраструктура Neral platform

Машины, облако, DNS и общий вход, на которые выкатываются проекты `neral-demo`, `neral-reports` и
`neral-reports-llm`. Код и выкатка самих сервисов — в их репозиториях.

| Машина | Назначение | Паспорт |
| --- | --- | --- |
| A2 Cloud, демо-машина | демо-стенд: demo, reports, шлюз | `servers/a2-demo/README.md` |

## Договорённости для проектов на демо-машине

| Проект | Домен | Порт на 127.0.0.1 | Каталог данных |
| --- | --- | --- | --- |
| demo | `demo.neral.tech` | 8080 | `/srv/demo` |
| reports | `reports.neral.tech` | 8090 | `/srv/reports` |
| шлюз | `gw.neral.tech` | 8100 | `/srv/gateway` |

TLS и порты 80/443 держит общий Caddy (`neral-edge`); сервис публикует свой порт только на `127.0.0.1` и своего Caddy
на сервере не поднимает.

Первый запуск в клоне: `git config core.hooksPath .githooks`; данные окружения машины — `servers/<машина>/inventory.env`
по шаблону `inventory.env.example` (не в git, значения — у владельца).
