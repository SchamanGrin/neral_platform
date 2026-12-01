# Neral demo platform

Платформа для демо-дашбордов на синтетических данных: одна инфраструктура (PostgreSQL, сервис показа `web`,
генератор `gen`) и подключаемые демосценарии `scenarios/<id>/`. У каждого сценария свои схемы в базе —
`<id>_raw` (сырые данные) и `<id>_mart` (витрины) — и свой адрес `http://host/<slug>/`; на `/` — список сценариев.

> Все данные демосценариев синтетические и созданы исключительно для демонстрационных целей.

Проект платформы — [docs/platform-design.md](docs/platform-design.md); правила для AI-агентов — [AGENTS.md](AGENTS.md);
сквозное создание сценария агентом — скилл [create-demo-scenario](.agents/skills/create-demo-scenario/SKILL.md).

| Сценарий | Адрес | Что показывает |
| --- | --- | --- |
| [Ауревия](scenarios/aurevia/README.md) | `/aurevia/` | косметический бренд: Commercial Director и Commercial Excellence, карта РФ с drill-down до точек |
| [_template](scenarios/_template/README.md) | — | скелет для `neral new`: мини-сеть магазинов без карты (таблица), собирается за секунды |

## Быстрый старт

Нужны только Docker и Docker Compose v2 — Python, Node и venv на хосте не нужны.

```bash
git clone <репозиторий> && cd demo
./deploy.sh                 # .env с паролями → образы → Postgres → сборка сценариев без данных → web → smoke
./deploy.sh aurevia --regen # пересобрать данные одного сценария
```

`deploy.sh` создаёт `.env` из `.env.example` (пароли базы и роли `web` генерируются), собирает образы, поднимает
Postgres (порт 5433), собирает сценарии, у которых ещё нет данных (Ауревия ~12 минут, пик памяти около 1 ГБ),
выдаёт права роли `web`, поднимает дашборд (http://localhost:8080) и прогоняет дымовую проверку страниц.
Он же включает git-хуки репозитория (`core.hooksPath=.githooks`): прямой коммит в `main` запрещён — изменения
делаются в ветке и попадают в `main` слиянием. Повторный запуск безопасен. Порты и прочее — в `.env` (все значения, кроме паролей, необязательны).

## Команды платформы

Генератор `gen` запускается только по требованию; `core/` и `scenarios/` монтируются в него из репозитория —
правки не требуют пересборки образа (`docker compose build gen` — только при смене `requirements.txt`).

```bash
docker compose run --rm gen neral list                        # сценарии
docker compose run --rm gen neral new <id> [название]         # scenarios/<id>/ из scenarios/_template
docker compose run --rm gen neral build <id> [--seed N]       # staging → проверки → атомарная подмена → реестр
docker compose run --rm gen neral build <id> --reuse-raw      # без генерации: витрины, файлы и проверки (Ауревия 7 мин)
docker compose run --rm gen neral verify <id>                 # проверки платформы и сценария по рабочим схемам
docker compose run --rm gen neral smoke <id>|--all            # через работающий web: страница, конфиг, образцы вызовов; время — в отчёт
docker compose run --rm gen neral checksum <id> --compare     # данные = эталон scenarios/<id>/tests/baseline.json
docker compose run --rm gen neral drop <id>                   # снять сценарий с показа: данные, реестр (код остаётся)
docker compose run --rm gen neral remove <id> [--yes]         # удалить сценарий целиком, с каталогом кода
docker compose run --rm gen neral grant --all                 # права роли web (build выдаёт сам)
docker compose run --rm gen python -m pytest -q               # тесты платформы и сценариев
```

Сборка не трогает то, что видят зрители, пока все проверки не пройдены на staging; при провале рабочая версия
остаётся, в реестре `platform.scenario` — статус `failed`. После успешной сборки `web` подхватывает новые данные
сам, перезапуск не нужен.

Версии библиотек зафиксированы в `requirements.txt`: от numpy, SciPy и scikit-learn зависит, что seed даёт тот же
датасет. Без сети к PyPI образ собирается из локальных колёс: положить их в `docker/wheels` (или указать папку
в `GEN_WHEELS_DIR`).

## Удаление сценария

Для агентов и администраторов — кнопки в интерфейсе нет. Порядок действий — скилл
[remove-demo-scenario](.agents/skills/remove-demo-scenario/SKILL.md).

| Способ | Что удаляется |
| --- | --- |
| `docker compose run --rm gen neral drop <id>` | данные, запись реестра, файлы выгрузки; код остаётся — `neral build <id>` вернёт |
| `docker compose run --rm gen neral remove <id> --yes` | то же + каталог `scenarios/<id>/` (без `--yes` — только показывает, что удалит) |
| `DELETE /api/admin/scenarios/<id>`, заголовок `X-Admin-Token` | как `drop`; ручка включена, только если в `.env` задан `NERAL_ADMIN_TOKEN` |

Удаление делает функция `platform.drop_scenario` в базе — роль `web` может вызвать только её, других прав на
запись у неё нет. Каждое удаление через ручку пишется в лог `web`.

## Браузерные тесты (Playwright)

`core/e2e/` — тесты платформы для всех развёрнутых сценариев: список, ручка удаления (неразрушающе), страница
сценария открывается, дисклеймер виден, тема применена только к ней, в консоли нет ошибок. Содержимое страницы —
тесты сценария `scenarios/<id>/tests/e2e/*.spec.ts` (импорт из `core/e2e/lib/fixtures`) со скриншотами-эталонами
`scenarios/<id>/tests/visual/*.png` (у Ауревии холст карты и подписи маскируются).

```bash
docker compose --profile tools build e2e          # один раз: образ mcr.microsoft.com/playwright:v1.63.0 (~1,5 ГБ)
docker compose run --rm e2e                       # все тесты; отчёт — core/e2e/results/report/index.html
docker compose run --rm e2e -g aurevia            # только тесты с «aurevia» в названии
docker compose run --rm e2e --update-snapshots    # принять изменения внешнего вида как новые эталоны
```

Нет эталона — первый прогон записывает его и падает, повторный проходит (посмотрите записанный скриншот глазами); эталон, изменившийся не по задаче, — регрессия.
Эталоны коммитятся вместе с изменением, которое их меняет. Тесты и сценарии монтируются в контейнер —
правки без пересборки образа.

## Сервис визуализации (`web/`)

Один контейнер на все сценарии: FastAPI (`web/api`) и фронтенд (`web/frontend`: React, TypeScript). Платформа
отдаёт список сценариев, конфиг, функции витрины сценария (`/api/<slug>/fn/<имя>`) и файлы его выгрузки; страницу
рисует сам сценарий — `scenarios/<id>/web/`:

| Что | Файл | Пересборка `web` |
| --- | --- | --- |
| Страница сценария (у Ауревии — карта, фильтры, KPI) | `index.tsx` (+ свои модули и стили в слое `page`) | да |
| Тема: цвета, шрифты, скругления | `theme.json` (токены W3C DTCG → CSS-переменные) | нет |
| Точечные правки стилей | `overrides.css` (слой `scenario`) | нет |

```bash
docker compose build web          # нужна при изменении web/ или страницы сценария (scenarios/<id>/web/*.tsx)
docker compose up -d web          # http://localhost:8080 (порт — WEB_PORT); Postgres не перезапускается
```

`web` ходит в базу ролью `neral_web` только на чтение реестра и витрин (`WEB_PGUSER`/`WEB_PGPASSWORD` в `.env`).
Локальная разработка: API — `cd web && uvicorn api.main:app --port 8091` (переменные базы и роли web из `.env`),
фронтенд — `cd web/frontend && npm install && npm run dev` (http://localhost:5180, `/api` проксируется на 8091).

## Состав

- `core/e2e/` — браузерные тесты платформы (Playwright): `specs/` — общие, `lib/` — фикстуры для тестов сценариев.
- `core/neral_core/` — платформа: сценарий и схемы (`scenario`), база (`db`), конвейер сборки (`pipeline`),
  `dashboard.yaml` (`dashboard`, `schema/`), функции страницы (`api`), проверки (`checks`), дымовая проверка (`smoke`), контрольные суммы (`checksum`), администрирование (`admin`), CLI `neral`.
- `scenarios/<id>/` — демосценарий: `scenario.yaml`, `dashboard.yaml`, `config.yaml`, `generator/` (`hooks.py` —
  код для платформы), `sql/`, `web/` (страница), `tests/`, `README.md`.
- `web/` — API, фронтенд (список сценариев, хост страницы, `src/platform` — SDK страниц сценариев), Dockerfile.
- `docker-compose.yml` — PostgreSQL, `web`, `gen`; `Dockerfile` — образ генератора; `deploy.sh` — развёртывание
  с нуля; `.env.example` — шаблон настроек (`.env` в git не хранится).
- `AGENTS.md`, `.agents/skills/` — инструкции и скиллы для AI-агентов (`CLAUDE.md`, `.claude/` — адаптер среды).
