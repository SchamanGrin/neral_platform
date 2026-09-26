# Neral demo platform

Платформа для демо-дашбордов на синтетических данных: одна инфраструктура (PostgreSQL, сервис показа `web`,
генератор `gen`) и подключаемые демосценарии `scenarios/<id>/`. У каждого сценария свои схемы в базе —
`<id>_raw` (сырые данные) и `<id>_mart` (витрины дашборда).

> Все данные демосценариев синтетические и созданы исключительно для демонстрационных целей.

Проект платформы — [docs/platform-design.md](docs/platform-design.md); правила для AI-агентов — [AGENTS.md](AGENTS.md).
Платформа в миграции: пока `web` показывает один сценарий — «Ауревию» ([scenarios/aurevia](scenarios/aurevia/README.md)).

## Быстрый старт

Нужны только Docker и Docker Compose v2 — Python, Node и venv на хосте не нужны.

```bash
git clone <репозиторий> && cd demo
./deploy.sh                          # .env с паролем → сборка → Postgres + web → данные, витрины, карта
```

`deploy.sh` создаёт `.env` из `.env.example` (пароль базы генерируется), собирает образы, поднимает
Postgres (порт 5433) и дашборд (http://localhost:8080) и, если данных ещё нет, собирает сценарий (~8 минут,
пик памяти около 1 ГБ). Повторный запуск безопасен; `./deploy.sh --regen` — пересборка данных.
Порты, имя базы и прочее — в `.env` (все значения, кроме пароля, необязательны).

## Команды платформы

Генератор `gen` запускается только по требованию; сценарии монтируются в него из репозитория, поэтому
правка сценария не требует пересборки образа (`docker compose build gen` — только при смене `requirements.txt`
или `core/`).

```bash
docker compose run --rm gen neral list                        # сценарии
docker compose run --rm gen neral build <id> [--seed N]       # полный прогон: шаги pipeline из scenario.yaml
docker compose run --rm gen neral verify <id>                 # шаги verify из scenario.yaml
docker compose run --rm gen neral run <id> <шаг> [аргументы]  # один модуль генератора сценария
docker compose run --rm gen neral checksum <id> --compare     # данные совпадают с эталоном scenarios/<id>/tests/baseline.json
docker compose run --rm gen python -m pytest -q               # тесты платформы и сценариев
docker compose restart web                                    # после пересборки: API кэширует справочники
```

Версии библиотек зафиксированы в `requirements.txt`: от numpy, SciPy и scikit-learn зависит, что seed даёт тот же
датасет. Без сети к PyPI образ собирается из локальных колёс: положить их в `docker/wheels` (или указать папку
в `GEN_WHEELS_DIR`).

## Сервис визуализации (`web/`)

Один контейнер: FastAPI (`web/api`) и собранный фронтенд (`web/frontend`: React, TypeScript, MapLibre GL).
Геометрию карты пишет генератор в том `geodata`, `web` читает его только на чтение.

```bash
docker compose build web          # образ: npm ci + vite build, pip install
docker compose up -d web          # http://localhost:8080 (порт — WEB_PORT); Postgres не перезапускается
```

Локальная разработка: API — `cd web && NERAL_MART_SCHEMA=aurevia_mart uvicorn api.main:app --port 8091`
(переменные из `.env`), фронтенд — `cd web/frontend && npm install && npm run dev` (http://localhost:5180,
`/api` проксируется на 8091).

## Состав

- `core/neral_core/` — платформа: манифест и схемы сценария (`scenario`), база (`db`: подключение, SQL, COPY,
  атомарная подмена схем), контрольные суммы (`checksum`), CLI `neral` (`__main__`).
- `scenarios/<id>/` — демосценарий: `scenario.yaml`, `config.yaml`, `generator/`, `sql/`, `tests/`, `cache/`, `README.md`.
- `web/` — API, фронтенд, Dockerfile.
- `docker-compose.yml` — PostgreSQL, `web`, `gen`; `Dockerfile` — образ генератора; `deploy.sh` — развёртывание
  с нуля; `.env.example` — шаблон настроек (`.env` в git не хранится).
- `AGENTS.md`, `CLAUDE.md`, `.claude/skills/` — инструкции и скиллы для AI-агентов.
