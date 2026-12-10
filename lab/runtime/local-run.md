# Локальный прогон runtime и starter Larch Valley (#37, блок L1)

Это рецепт **частичной** локальной приёмки платформенного runtime ВМ задания на машине владельца:
страница задания, ClickHouse `larch_valley`, интерактивный вход Airflow, BI starter `SELECT 1` и
смена видимого маркера. Полный путь `push → Gitea poller → SSH-доставка → activate` локально **не
воспроизводится** (нужны Gitea и ВМ задания). Он проверялся отдельным живым блоком L (`0ea6393`,
feature-ветка); локальная приёмка ниже остаётся честно частичной.

Рецепт не создаёт новый оркестратор: он использует `lab/runtime/lab.sh`, тот же compose, ту же
активацию `bi-deploy` и тот же кандидатский комплект. Все команды выполняются в копии платформы;
`demo/` и другие компоненты не меняются.

## Состояние приёмки (2026-12-08)

- **L2 internal принят** на `d8576b4` (коммит вошёл в `main` через merge `08eff0d`). Оба browser-прогона
  прошли на внутреннем origin `http://caddy:8080`: страница + `deployed_sha`, ClickHouse `fact_sale`
  260317, интерактивный Airflow login, BI `SELECT 1` + маркер; счётчики ошибок 0. Первичные логи
  сохранены (`browser-l2-run1.log`/`browser-l2-run2.log`), URL/baseURL в них нет — это internal.
- **E0 external — режим с доверенным CA** на `06c9ad6` (ветка `feature/lab-autodeploy-live`;
  в `main` этого коммита нет): `test_runtime` 147 OK; образ с `libnss3-tools` и подхват NSS
  Chromium впервые проверены живьём в R.
- **E1 external browser не выполнен** на том же `06c9ad6` (датированная запись): `vm_browser.sh` не
  загрузился, первичного external-лога нет; тогда 4 PASS/RESULT PASS не заявлялись, cleanup
  `larch-03` не был подтверждён. Старый SSH-блокер и возможный остаток сняты сверкой R.
- **R принят** на коде `06c9ad6` (ветка HEAD `bba0624`): внешний HTTPS browser-прогон — 4 PASS,
  0 console/page/network/HTTP-ошибок, `RESULT PASS`, rc=0; реальный push `27a0c91…` → таймер →
  тот же `deployed_sha` за ≈42 с; cleanup API тем же SA/folder 0/0/0. L2 internal при этом остаётся
  internal и внешнюю приёмку не заменяет. Полная изоляция/C6 и внешний пилот не приняты.
  Поэтому внешняя браузерная приёмка была **OPEN** до R; сейчас принят внешний путь одного задания.

## Что именно проверяется

| Шаг | Проверка | Чем |
| --- | --- | --- |
| страница | 401 без auth, 200 с auth, текст задания, `deployed_sha`, нет платформенных секретов | `curl` без реквизитов + `local_acceptance.py check-page` на хосте + браузер |
| ClickHouse | `SELECT count() FROM larch_valley.fact_sale` через `/clickhouse/` | `lab.sh sql` + браузерный fetch |
| Airflow | исходная форма `/airflow/login`, ввод кандидатских логина/пароля, реальный submit, authenticated UI | браузер |
| BI | `SELECT 1` отвечает, виден маркер starter; нет `TypeError`/`fail` | браузер |
| смена маркера | копия starter с новым маркером после `bi-deploy` видна в браузере | `bi-deploy` + браузер |
| внешний вход | тот же браузерный прогон по https внешнего входа: CA входа в NSS-базе, без обхода проверки TLS | браузер `--route-class external` + `check-page --ca-file` |

Пароль страницы передаётся браузеру обычным basic-auth challenge (`http_credentials` контекста), не
подставляется в URL и не передаётся аргументом ни одной хост-команды. Ссылки на странице относительные,
поэтому один origin `http://caddy:8080` внутри сети compose покрывает страницу, `/clickhouse/`,
`/airflow/` и `/bi/`.

## Отдельные ресурсы и state

Локальный прогон не должен задеть `neral-demo-web`, `neral-demo-postgres`, чужие тома и порты.
Поэтому у него свой compose project, свои хост-порты и state вне git:

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo
export LAB_LOCAL_ID=local37
export LAB_COMPOSE_PROJECT="neral-lab-$LAB_LOCAL_ID"   # только a-z, 0-9, - и _
export LAB_LOCAL_ROOT="/tmp/neral-lab-$LAB_LOCAL_ID"
export LAB_STATE="$LAB_LOCAL_ROOT/state"               # state вне git (платформенные секреты)
export BROWSER_INPUT="$LAB_LOCAL_ROOT/browser-input"   # отдельный каталог: только кандидатские реквизиты
export LAB_HTTP_PORT=18080                            # свободные loopback-порты; 8080 занят demo
export LAB_AIRFLOW_RESERVE_PORT=18081
# Airflow строит абсолютные редиректы от base_url; браузер приёмки ходит в сеть compose по имени caddy.
export AIRFLOW_BASE_URL="http://caddy:8080/airflow"
# Ревизия исходников для provenance набора: в контейнер идёт только allowlist исходников без .git.
export LAB_SOURCE_REVISION=$(git -C /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo rev-parse HEAD)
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
# браузер приёмки: пакет playwright и Chromium ставятся НА СТАДИИ СБОРКИ (images/Dockerfile.browser)
docker build -t neral-lab/browser-acceptance:1 -f runtime/images/Dockerfile.browser .
~~~

Это несколько сборок, а не одно скачивание: `bi`/`bi-builder` тянут `node:22-alpine` и npm-зависимости
по lockfile; `dbt`/`loader` ставят закреплённые pip-пакеты при сборке; `browser-acceptance` ставит
pip-пакет playwright и качает соответствующий ему Chromium с системными зависимостями, а также
`libnss3-tools` (`certutil`): им приёмка внешнего входа доверяет CA входа пользовательской NSS-базе
Chromium. `pip`/`npm`/`apt` запускаются только на стадии сборки образов; в рантайме установок нет.

Готовый образ `mcr.microsoft.com/playwright/python` не используется: в нём лежат браузеры и системные
зависимости, но версия Python-пакета `playwright` этим репозиторием не закреплена, а «браузеры есть —
значит пакет есть» неверно (пакет ставится отдельно). Его тег в этом репозитории не проверялся.
В `images/Dockerfile.browser` версия пакета и сборка браузера связаны одним `pip install`
(`playwright install` качает Chromium той же версии), поэтому разойтись они не могут; версия пакета
совпадает с npm `@playwright/test` 1.63.0 из `demo/core/e2e`, а сборка Chromium `chromium-1234` уже
лежит в хост-кэше Playwright.

### Подготовка raw Larch Valley (зависимости demo, сеть в одноразовом контейнере)

`lab/gen/larch_valley.py` использует `model.calibrate` demo и требует pandas/numpy/PyYAML. Хост не
засоряется: генерация идёт в одноразовом `python:3.12-slim`, результат — в state. В контейнер
монтируется **не вся копия платформы**, а staging-каталог с allowlist исходников (demo-сценарий,
`demo/requirements.txt`, `lab/gen/larch_valley.py`, `lab/gen/schema.py`) — без `.git`, state, CI и
прочих файлов копии:

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo
GEN_SRC="$LAB_LOCAL_ROOT/gen-src"
rm -rf "$GEN_SRC"
mkdir -p "$GEN_SRC/lab/gen" "$GEN_SRC/demo/scenarios/larch_valley"
cp -a lab/gen/larch_valley.py lab/gen/schema.py "$GEN_SRC/lab/gen/"
cp -a demo/requirements.txt "$GEN_SRC/demo/"
cp -a demo/scenarios/larch_valley/config.yaml demo/scenarios/larch_valley/generator \
  "$GEN_SRC/demo/scenarios/larch_valley/"
mkdir -p "$LAB_STATE/dataset-larch-valley"
docker run --rm --network bridge \
  -v "$GEN_SRC:/src:ro" -v "$LAB_STATE/dataset-larch-valley:/out" \
  python:3.12-slim sh -c '
    set -eu
    python3 -m pip install --no-cache-dir -q --target /tmp/deps -r /src/demo/requirements.txt
    PYTHONPATH=/tmp/deps python3 /src/lab/gen/larch_valley.py --seed 42 \
      --source-revision '"${LAB_SOURCE_REVISION}"' --out /out
    chown -R '"$(id -u):$(id -g)"' /out'
~~~

`--source-revision` обязателен: в staging нет `.git`, и без явной ревизии генерация останавливается
(manifest с provenance-ревизией «unknown» не пишется). Ожидаемо: 23 таблицы, `fact_sale` 260317,
`manifest.json` с seed 42 и provenance. Генерация останавливается, если не прошли `model.checks`.
Хост-python в этом шаге не участвует, `pip` выполняется только внутри одноразового контейнера.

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

## Страница задания и хост-проверки

До `render-page` корень отдаёт 404 (под basic-auth — 401) — это явное состояние «страницы ещё нет».
Страница собирается из **синтетического** локального state задания (это не Gitea fake: репозиторий и
poller не подменяются, страница нужна только для локальной проверки входа и текста):

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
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

Хост-проверки **после** `render-page` (до него 200 не будет):

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
curl -sS -o /dev/null -w 'page без auth: %{http_code}\n' http://127.0.0.1:"$LAB_HTTP_PORT"/   # ожидаемо 401
python3 local_acceptance.py check-page --state "$LAB_STATE" --base-url http://127.0.0.1:"$LAB_HTTP_PORT"
~~~

`check-page` — доверенная сторона: читает реквизиты из state, шлёт basic-auth **в заголовке**
(пароля нет ни в argv, ни в URL), требует HTTP 200, текст задания и отсутствие значений платформенных
секретов на странице. Страница при этом не исполняется: HTML проверяется как текст. Хост-python для
этого шага — только стандартная библиотека (argparse/urllib), `pip`/`apt` на хосте не нужны; если
нужен нестандартный интерпретатор, берётся `.venv` рабочей копии задачи.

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

`bi-deploy` в `lab.sh` — самостоятельная платформенная активация каталога: allowlist-проверка решения,
offline-сборка frontend, снимок `api + static`, переключение `current/previous` и restart `bi`.
Скрипт `lab/scripts/activate_solution.py` в этом пути **не вызывается**: он относится к Git-пути
(`deploy_assignment` → `lab_dispatch deploy`), и подменять одно другим нельзя. Прямой `bi-deploy`
не доказывает `push → poller → deploy`: Git-путь проверяется отдельным живым блоком.

## Браузерная приёмка в ограниченном контейнере

Скрипт `lab/runtime/local_acceptance.py` (режим `browser`) открывает страницу, проходит basic-auth
обычным challenge (`http_credentials`), проверяет текст/`deployed_sha`, выполняет ClickHouse
`SELECT count()` через браузерный fetch, входит в Airflow (форма → submit → подтверждённый
authenticated UI) и проверяет BI `SELECT 1` + маркер. Консоль и сеть печатаются только как счётчики,
статусы и схема/хост с фиксированным классом маршрута (`/clickhouse/`, `/airflow/`, `/bi/`, `/`);
query, userinfo и сам путь (он контролируется страницей) не выводятся, текст страницы и значения
секретов не печатаются.

В контейнер монтируется **не** `$LAB_STATE`, а отдельный каталог `browser-input`, который собирается
из state с allowlist кандидатских полей (basic-auth пароль страницы, логин/пароль Airflow, пароль
ClickHouse candidate); loader/Postgres/Fernet/bcrypt туда не попадают:

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
python3 local_acceptance.py prepare-input --state "$LAB_STATE" --out "$BROWSER_INPUT"
ls -l "$BROWSER_INPUT"   # candidate.env и page-password, 0600, владелец — пользователь хоста

docker run --rm --network "${LAB_COMPOSE_PROJECT}_default" \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
  --memory 1g --shm-size 1g \
  --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$BROWSER_INPUT:/input:ro" \
  neral-lab/browser-acceptance:1 \
  --input /input --base-url http://caddy:8080 \
    --deployed-sha 2222222222222222222222222222222222222222 --marker larch-valley-starter-1
# после смены маркера — тот же запуск с --marker larch-valley-starter-2-local
# (deployed_sha на синтетической странице не меняется; реальный SHA — у Gitea-пути)
~~~

Контейнер получает только кандидатские реквизиты (`/input:ro`) и сеть задания: без docker socket,
privileged, host network, административных реквизитов и без каталога копии платформы — скрипт входит в
образ. `--user "$(id -u):$(id -g)"` нужен, чтобы 0600-файлы `browser-input` были читаемы; пароль
страницы не попадает в URL. Наличие платформенных секретов на странице проверяет `check-page` на хосте
(у браузерного контейнера их нет по построению). `--no-sandbox` внутри этого одноразового контейнера —
граница изоляции здесь контейнер, а не sandbox Chromium.

Если шаг `BI SELECT 1` падает с `TypeError`/`fail`, это воспроизведение прошлого дефекта методики, а не
доказанный дефект приложения: смотрите сводку `console errors`/`failed requests`/`HTTP >= 400`,
которую скрипт печатает в `finally` и при падении.

### Внешний HTTPS-вход задания: доверенный CA, а не отключение проверки TLS

Прогон выше ходит по `http://caddy:8080` в сети compose — это класс маршрута `internal` (значение по
умолчанию, команда не меняется). Приёмка **внешнего** входа — отдельный явный режим
`--route-class external`, и внутренним он не подменяется: скрипт отказывает, если origin не `https`,
если это композ-сервис `caddy` или loopback, если не передан CA входа или не передан полный
ожидаемый `--deployed-sha`.

Сертификат входа берётся из доверенного источника (сертификат внешнего входа задания, сверенный с
известным отпечатком, а не TOFU из проверяемого соединения) и монтируется в контейнер только для
чтения. Файл должен быть обычным PEM: не ссылка и не writable для группы/других.

~~~bash
export EXTERNAL_CA="$LAB_LOCAL_ROOT/external-entry.crt"   # вне git, 0444, из доверенного источника
chmod 444 "$EXTERNAL_CA"
sha256sum "$EXTERNAL_CA"                                  # сверить с известным отпечатком входа
~~~

В образе приёмки есть `certutil` (см. `images/Dockerfile.browser`): скрипт импортирует CA входа в
пользовательскую NSS-базу Chromium (`$HOME/.pki/nssdb`, поэтому в контейнере нужен `-e HOME=/tmp`) и
подтверждает импорт read-back'ом `certutil -L`. Chromium при этом полноценно проверяет цепочку, срок
и имя хоста; `-k`, `--ignore-certificate-errors` и `ignore_https_errors` не используются, а любая
ошибка импорта — отказ, а не прогон без доверия (`FAIL: ...`). Внешний вход должен быть доступен из
сети контейнера приёмки; недоступность — блокер, а не повод переключиться на internal.

Шапка лога печатается до прогона и содержит только класс маршрута, время UTC и ожидаемый SHA:
`EVIDENCE route_class=external captured_at=<UTC> expected_sha=<40 hex> scheme=https tls_trust=nss-ca`.
URL, хост, реквизиты и поля сертификата не печатаются; в сводке сети внешний хост скрыт
(`https://<origin>/bi/`). Хост-проверки внешнего входа — с тем же CA, а не с `-k`:

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
curl -sS -o /dev/null -w 'page без auth: %{http_code}\n' --cacert "$EXTERNAL_CA" "$EXTERNAL_URL/"  # 401
python3 local_acceptance.py check-page --state "$LAB_STATE" \
  --base-url "$EXTERNAL_URL" --ca-file "$EXTERNAL_CA"                                               # 200
~~~

Лог прогона сохраняется на хосте **до** уборки стенда: шапка, `PASS`-строки, счётчики
(`console errors`, `page errors`, `failed requests`, `HTTP >= 400`), `RESULT PASS` или
`FAIL: <причина>` и код возврата.

~~~bash
export EXTERNAL_URL='https://<внешний-адрес-входа>'   # https, не caddy/loopback, без userinfo/query
export EXPECTED_SHA=<deployed_sha из state задания>   # полный 40-символьный SHA
export LOG_DIR="/var/lib/neral-lab/deploy/$LAB_LOCAL_ID"
install -d -m 700 "$LOG_DIR"
umask 077
set -o pipefail
docker run --rm --network "${LAB_COMPOSE_PROJECT}_default" \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
  --memory 1g --shm-size 1g \
  --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$BROWSER_INPUT:/input:ro" -v "$EXTERNAL_CA:/ca/ca.crt:ro" \
  neral-lab/browser-acceptance:1 \
  --input /input --route-class external --base-url "$EXTERNAL_URL" \
    --ca-file /ca/ca.crt --deployed-sha "$EXPECTED_SHA" --marker larch-valley-starter-2-local \
  2>&1 | tee "$LOG_DIR/browser.log"; rc=${PIPESTATUS[0]}
echo "browser rc=$rc" >>"$LOG_DIR/browser.log"
~~~

`$LOG_DIR` — вне git; файл 0600 создаётся под `umask 077`. Внешний прогон живой (нужны внешний вход и
CA задания) и относится к блоку приёмки стенда, а не к локальному L2. На 2026-12-08 он впервые
выполнен в R (`06c9ad6`): 4 PASS/0 ошибок, `RESULT PASS`, rc=0; E1 до него не смог загрузить
`vm_browser.sh`. Команда выше — воспроизводимый рецепт для отдельного допуска.

## Уборка только своих ресурсов

~~~bash
cd /home/grin/project/Neral/neral_monorepo/wt/lab-candidate-demo/lab/runtime
./lab.sh destroy --yes                    # compose down --volumes этого project + rm -rf state
rm -rf "$LAB_LOCAL_ROOT"                  # state, browser-input, gen-src этого прогона
docker ps -a --filter "label=com.docker.compose.project=$LAB_COMPOSE_PROJECT" --format '{{.Names}}'
docker volume ls --filter "label=com.docker.compose.project=$LAB_COMPOSE_PROJECT" --format '{{.Name}}'
docker network ls --filter "label=com.docker.compose.project=$LAB_COMPOSE_PROJECT" --format '{{.Name}}'
~~~

Три последние команды должны быть пустыми. `neral-demo-*`, `ailink-vpn`, чужие образы, тома, сеть и
systemd не трогаются. Образы `neral-lab/*` (включая `browser-acceptance`) остаются локальным кешем —
это не ресурсы задания; их удаление отдельное решение.

## Что можно переиспользовать локально, а что требует следующего блока

**Переиспользуется локально:** compose runtime и Caddy, `lab.sh init/start/health/reset-raw/sql/
render-page/bi-deploy` (собственная активация каталога `bi/`), шаблон `lab/template/larch_valley`,
`lab/scripts/render_page.py` и браузерная проверка.

**Не воспроизводится локально без Gitea/SSH/VM:** `gitea_api create-assignment` и приватный repo,
`fetch_solution` (HTTPS Gitea + read-only deploy-токен), `deliver_solution` (ssh на ВМ задания),
`deploy_assignment poll-once` (таймер 30 с, commit status), `activate_solution` (активация release в
Git-пути), `install_entry` (systemd на `lab_ctl`) и внешний HTTPS-вход. Подменять Gitea fake и
объявлять прямой `bi-deploy` доказательством `push → deploy` нельзя. Этот путь проверялся живым
блоком L (`0ea6393`), а внешняя браузерная часть принята в R (`06c9ad6`); локальная приёмка выше
всё равно не воспроизводит Gitea/SSH-путь и остаётся честно частичной.

## Известные ограничения рецепта

- Airflow в локальном прогоне имеет `base_url=http://caddy:8080/airflow` (origin браузера в сети
  compose). Схема/редиректы внешнего HTTPS-входа проверяются отдельным режимом
  `--route-class external` (нужны CA и живой вход задания); этот режим проверен живьём в R
  (`06c9ad6`).
- Синтетический state задания не заменяет Gitea: реквизиты кандидата локальные, репозиторий и
  poller отсутствуют.
- Прямой `bi-deploy` проверяет сборку и активацию, но не Git-путь.
- `neral-lab/browser-acceptance:1` собирается по `images/Dockerfile.browser`; сам образ и версия
  пакета playwright в L1 не собирались и не проверялись — при сборке в L2 фиксируется фактический
  идентификатор образа, а недоступная версия пакета меняется явно, не подменяя проверку HTTP-запросом.
