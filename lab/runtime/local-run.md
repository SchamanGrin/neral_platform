# Локальный прогон runtime и starter Larch Valley (#37, блок L1)

Это рецепт **частичной** локальной приёмки платформенного runtime ВМ задания на машине владельца:
страница задания, ClickHouse `larch_valley`, интерактивный вход Airflow, BI starter `SELECT 1` и
смена видимого маркера. Полный путь `push → Gitea poller → SSH-доставка → activate` локально **не
воспроизводится** (нужны Gitea и ВМ задания); его граница и следующий блок названы в конце.

Рецепт не создаёт новый оркестратор: он использует `lab/runtime/lab.sh`, тот же compose, тот же
`bi-deploy` и тот же кандидатский комплект. Все команды выполняются в копии платформы; `demo/` и
другие компоненты не меняются.

## Что именно проверяется

| Шаг | Проверка | Чем |
| --- | --- | --- |
| страница | 401 без auth, 200 с auth, текст задания, `deployed_sha`, нет платформенных секретов | `curl` + браузер |
| ClickHouse | `SELECT count() FROM larch_valley.fact_sale` через `/clickhouse/` | `lab.sh sql` + браузерный fetch |
| Airflow | форма `/airflow/login`, ввод кандидатских логина/пароля, завершение входа | браузер |
| BI | `SELECT 1` отвечает, виден маркер starter; нет `TypeError`/`fail` | браузер |
| смена маркера | копия starter с новым маркером после `bi-deploy` видна в браузере | `bi-deploy` + браузер |

Пароль страницы передаётся браузеру обычным basic-auth challenge (`http_credentials` контекста), не
подставляется в URL. Ссылки на странице относительные, поэтому один origin `http://caddy:8080`
внутри сети compose покрывает страницу, `/clickhouse/`, `/airflow/` и `/bi/`.

## Отдельные ресурсы и state

Локальный прогон не должен задеть `neral-demo-web`, `neral-demo-postgres`, чужие тома и порты.
Поэтому у него свой compose project, свои хост-порты и state вне git:

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo
export LAB_LOCAL_ID=local37
export LAB_COMPOSE_PROJECT="neral-lab-$LAB_LOCAL_ID"   # только a-z, 0-9, - и _
export LAB_LOCAL_ROOT="/tmp/neral-lab-$LAB_LOCAL_ID"
export LAB_STATE="$LAB_LOCAL_ROOT/state"               # state вне git
export LAB_HTTP_PORT=18080                            # свободные loopback-порты; 8080 занят demo
export LAB_AIRFLOW_RESERVE_PORT=18081
# Airflow строит абсолютные редиректы от base_url; браузер приёмки ходит в сеть compose по имени caddy.
export AIRFLOW_BASE_URL="http://caddy:8080/airflow"
mkdir -p "$LAB_STATE"
chmod 700 "$LAB_LOCAL_ROOT" "$LAB_STATE"
for port in "$LAB_HTTP_PORT" "$LAB_AIRFLOW_RESERVE_PORT"; do
  ss -ltn | grep -Eq "[:.]${port}[[:space:]]" && { echo "порт $port занят"; exit 1; }
done
~~~

`lab.sh` передаёт project в `docker compose -p` и использует сеть `${LAB_COMPOSE_PROJECT}_default`
для одноразовых контейнеров загрузчика/SQL. `destroy` с теми же переменными удаляет только контейнеры,
тома и state этого project.

## Скачивания и сборки (L2, отдельный допуск)

В L1 **не запускались Docker-команды**: ни build, ни pull, ни контейнеры. Для L2 нужны:

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab
# сторонние образы (postgres:16/python:3.12-slim на хосте уже есть)
docker pull clickhouse/clickhouse-server:24.8
docker pull apache/airflow:2.9.3-python3.11
docker pull caddy:2.8
# платформенные образы: теги совпадают с runtime/.env.example
docker build -t neral-lab/loader:1 -f runtime/images/Dockerfile.loader .
docker build -t neral-lab/dbt:1.8.4 -f runtime/images/Dockerfile.dbt .
docker build -t neral-lab/bi-builder:1 --target builder -f runtime/bi/Dockerfile .
docker build -t neral-lab/bi:1 --target runtime -f runtime/bi/Dockerfile .
# браузер приёмки: Playwright Python уже содержит Chromium и libs (образ ~1.5–2 ГБ)
docker pull mcr.microsoft.com/playwright/python:v1.63.0-noble
~~~

Сборка `bi-builder`/`bi` сама скачает `node:22-alpine` и npm-зависимости по lockfile; `dbt`/`loader`
ставят закреплённые pip-пакеты при сборке образа. Это единственные сетевые установки; в рантайме
установок нет.

### Подготовка raw Larch Valley (зависимости demo, сеть в одноразовом контейнере)

`lab/gen/larch_valley.py` использует `model.calibrate` demo и требует pandas/numpy/PyYAML. Хост не
засоряется: генерация идёт в одноразовом `python:3.12-slim`, результат — в state:

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo
mkdir -p "$LAB_STATE/dataset-larch-valley"
docker run --rm --network bridge \
  -v "$PWD:/repo:ro" -v "$LAB_STATE/dataset-larch-valley:/out" \
  python:3.12-slim sh -c '
    set -eu
    apt-get update >/dev/null && apt-get install -y --no-install-recommends git >/dev/null
    python3 -m pip install --no-cache-dir -q --target /tmp/deps -r /repo/demo/requirements.txt
    PYTHONPATH=/tmp/deps python3 /repo/lab/gen/larch_valley.py --seed 42 --out /out
    chown -R '"$(id -u):$(id -g)"' /out'
~~~

Ожидаемо: 23 таблицы, `fact_sale` 260317, `manifest.json` с seed 42 и provenance. Генерация
останавливается, если не прошли `model.checks`.

## Запуск runtime

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
./lab.sh init                 # state, page-password, retail-набор; секреты не печатаются
tail -n 20 "$LAB_STATE/lab.log"
./lab.sh start
./lab.sh health               # 6 сервисов healthy
./lab.sh reset-raw --yes --case larch_valley
./lab.sh sql "SELECT count() FROM larch_valley.fact_sale"   # ожидаемо 260317
~~~

`init` при первом запуске создаёт и retail-набор (seed 42) — это штатное поведение, Larch его не
заменяет. Все команды пишут журнал в `$LAB_STATE/lab.log`; значения секретов маскируются.

Хост-проверки без браузера:

~~~bash
curl -sS -o /dev/null -w 'page без auth: %{http_code}\n' http://127.0.0.1:"$LAB_HTTP_PORT"/
curl -sS -u candidate:"$(cat "$LAB_STATE/page-password")" \
  http://127.0.0.1:"$LAB_HTTP_PORT"/ | grep -F 'маркетинговые источники'
~~~

До `render-page` корень отдаёт 404 — это явное состояние «страницы ещё нет». Страница собирается
из **синтетического** локального state задания (это не Gitea fake: репозиторий и poller не
подменяются, страница нужна только для локальной проверки входа и текста):

~~~bash
cat >"$LAB_STATE/local-gitea.json" <<'JSON'
{"assignment": "larch-local", "user": "candidate", "password": "local-candidate-pass", "phase": "ready"}
JSON
cat >"$LAB_STATE/local-deploy.json" <<'JSON'
{"attempted_sha": "1111111111111111111111111111111111111111",
 "deployed_sha": "2222222222222222222222222222222222222222",
 "status": "success", "step": "activated",
 "attempted_at": "2026-01-01T00:00:00Z", "deployed_at": "2026-01-01T00:00:01Z"}
JSON
chmod 600 "$LAB_STATE/local-gitea.json" "$LAB_STATE/local-deploy.json"
./lab.sh render-page --task ../template/larch_valley/README.md \
  --gitea-state "$LAB_STATE/local-gitea.json" \
  --gitea-url https://gitea.local.invalid \
  --deploy-status "$LAB_STATE/local-deploy.json"
~~~

`render-page` печатает только путь/статус; на странице нет loader/Postgres/Fernet/bcrypt и пароля
самой страницы. Синтетические реквизиты кандидата видны на странице — это локальная проверка, а не
выдача задания.

## BI starter и смена маркера

Деплоится **только** содержимое `bi/` комплекта (README/AGENTS/docs в корне решения не allowlist):

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
rm -rf "$LAB_STATE/local-solution"
mkdir -p "$LAB_STATE/local-solution"
cp -a ../template/larch_valley/bi/. "$LAB_STATE/local-solution/"
./lab.sh bi-deploy "$LAB_STATE/local-solution"   # offline builder, переключение API+frontend, restart bi
~~~

Первый маркер — `larch-valley-starter-1`. Смена маркера — правка локальной копии (не шаблона) и
повторный деплой:

~~~bash
sed -i 's/larch-valley-starter-1/larch-valley-starter-2-local/' \
  "$LAB_STATE/local-solution/frontend/src/App.tsx"
./lab.sh bi-deploy "$LAB_STATE/local-solution"
~~~

`bi-deploy` — это платформенная активация подготовленного каталога. Она **не** доказывает
`push → poller → deploy`: Git-путь проверяется отдельным живым блоком.

## Браузерная приёмка в ограниченном контейнере

Скрипт `lab/runtime/local_acceptance.py` открывает страницу, проходит basic-auth обычным challenge
(`http_credentials`), проверяет текст/`deployed_sha`, выполняет ClickHouse `SELECT count()` через
браузерный fetch, входит в Airflow формой и проверяет BI `SELECT 1` + маркер. Консоль и сеть
печатаются только как URL/текст ошибки, без заголовков; значения секретов не выводятся.

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
docker run --rm --network "${LAB_COMPOSE_PROJECT}_default" \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
  --memory 1g --shm-size 1g \
  --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$LAB_STATE:/state:ro" -v "$PWD/local_acceptance.py:/check/local_acceptance.py:ro" \
  mcr.microsoft.com/playwright/python:v1.63.0-noble \
  python /check/local_acceptance.py --state /state --base-url http://caddy:8080 \
    --deployed-sha 2222222222222222222222222222222222222222 --marker larch-valley-starter-1
# после смены маркера — тот же запуск с --marker larch-valley-starter-2-local
# (deployed_sha на синтетической странице не меняется; реальный SHA — у Gitea-пути)
~~~

Контейнер браузера не получает docker socket, privileged, host network и административных
реквизитов; state монтируется read-only, пароль страницы не попадает в URL. `--no-sandbox` внутри
этого одноразового контейнера — граница изоляции здесь контейнер, а не sandbox Chromium.

Если шаг `BI SELECT 1` падает с `TypeError`/`fail`, это воспроизведение прошлого дефекта методики, а не
доказанный дефект приложения: смотрите `console errors`/URL запросов, которые печатает скрипт.

## Уборка только своих ресурсов

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
./lab.sh destroy --yes                    # compose down --volumes этого project + rm -rf state
rm -rf "$LAB_LOCAL_ROOT"
docker ps -a --filter "label=com.docker.compose.project=$LAB_COMPOSE_PROJECT" --format '{{.Names}}'
docker volume ls --filter "label=com.docker.compose.project=$LAB_COMPOSE_PROJECT" --format '{{.Name}}'
docker network ls --filter "label=com.docker.compose.project=$LAB_COMPOSE_PROJECT" --format '{{.Name}}'
~~~

Три последние команды должны быть пустыми. `neral-demo-*`, `ailink-vpn`, чужие образы, тома, сеть и
systemd не трогаются. Образы `neral-lab/*` и Playwright-образ остаются локальным кешем — это не
ресурсы задания; их удаление отдельное решение.

## Что можно переиспользовать локально, а что требует следующего блока

**Переиспользуется локально:** compose runtime и Caddy, `lab.sh init/start/health/reset-raw/sql/
bi-deploy/render-page`, шаблон `lab/template/larch_valley`, `activate_solution` (внутри
`bi-deploy`), `render_page` и браузерная проверка.

**Не воспроизводится локально без Gitea/SSH/VM:** `gitea_api create-assignment` и приватный repo,
`fetch_solution` (HTTPS Gitea + read-only deploy-токен), `deliver_solution` (ssh на ВМ задания),
`deploy_assignment poll-once` (таймер 30 с, commit status), `install_entry` (systemd на `lab_ctl`) и
внешний HTTPS-вход. Подменять Gitea fake и объявлять прямой `bi-deploy` доказательством
`push → deploy` нельзя. Это следующий блок; локальная приёмка выше — честно частичная.

## Известные ограничения рецепта

- Airflow в локальном прогоне имеет `base_url=http://caddy:8080/airflow` (origin браузера в сети
  compose). Публичный HTTPS-вход и его схема/редиректы здесь не проверяются.
- Синтетический state задания не заменяет Gitea: реквизиты кандидата локальные, репозиторий и
  poller отсутствуют.
- Прямой `bi-deploy` проверяет сборку и активацию, но не Git-путь.
- Образ Playwright и его тег — единственное внешнее скачивание браузерной части; при недоступном
  теге L2 фиксирует точный доступный тег, не подменяя проверку HTTP-запросом.
