> Требование кандидатской выдачи — ADR-041: отдельное имя задания, публично доверенный HTTPS
> и автопродление. Ниже описан также исторический тестовый вход с самоподписанным TLS;
> это не целевая выдача кандидату. Lifecycle закрывает tunnel/entry, но не автоматизирует
> создание/удаление DNS и ACME. DNS убирается адресно отдельно и не заменяет revoke.

# Внешний HTTPS-вход задания на `lab_ctl` (#37 блок 2c)

Один внешний origin задания: `https://<адрес lab_ctl>:<8443–8452>/`. За ним — существующие страница
задания, `/clickhouse/` (и `/play`), `/airflow/`, `/bi/`; отдельных сервисов и второго auth-слоя нет.

~~~text
кандидат ── https ──▶ lab_ctl:8443  Caddy входа (TLS, самоподписанный на тестовом этапе)
                             │
                             └─ 127.0.0.1:18443 ── ssh-туннель (ключ и pin host key ВМ задания)
                                                        │
                                                        ▼ 127.0.0.1:8080 ВМ задания
                                              Caddy ВМ: basic-auth страницы, /clickhouse, /airflow, /bi
~~~

Почему так: Caddy ВМ задания публикует порты только на `127.0.0.1` и не открыт в интернет; наружу у
`lab_ctl` открыт диапазон `8443–8452` (группа безопасности `lab-ctl`). Туннель — доверенный процесс
`ssh` на `lab_ctl` с тем же ключом и закреплённым host key, что и доставка решения; agent forwarding,
X11 и remote-команды выключены, `LocalForward` слушает только loopback. TLS терминирует Caddy входа;
пароль страницы проверяет существующий Caddy ВМ — auth на двух слоях не дублируется. Это стендовый,
обратимый вариант входа, **не** гостевой 443 с закреплённым TLS исходного C1-контракта.

| Файл | Роль |
| --- | --- |
| `lab/scripts/install_entry.py` | `install`: проверка private state, рендер ssh/Caddy конфигурации, установка юнитов; `stop`: закрыть юниты задания; `install-stop-rights`: root-owned sudoers drop-in на `systemctl stop` точных юнитов |
| `lab/deploy/neral-lab-tunnel@.service` | `ssh -F …/ssh_config -N lab-tunnel`, перезапуск systemd, exit-on-forward-failure |
| `lab/deploy/neral-lab-entry@.service` | Caddy входа (платформенный образ, тот же тег, что runtime ВМ) на порту задания |

## Подготовка `lab_ctl`

Пользователь `lab` на `lab_ctl` уже существует (паспорт `devops/servers/lab-ctl/README.md`,
`setup.sh`); повторно его не создавать и чужие права не менять. Нужны только каталоги private state
(владелец `lab`, 0700) и файлы 0600:

~~~bash
sudo install -d -m 0700 -o lab -g lab /var/lib/neral-lab/entry/larch-01/tls
sudo -u lab install -m 0600 /dev/null /var/lib/neral-lab/entry/larch-01/entry.json
~~~

Конфигурация входа `/var/lib/neral-lab/entry/larch-01/entry.json` (0600, ровно эти шесть полей —
остальные пути выводятся из них, чтобы юниты и конфигурация не разошлись):

~~~json
{
  "assignment_id": "larch-01",
  "entry_host": "lab-ctl.example.internal",
  "entry_port": 8443,
  "assignment_state": "/var/lib/neral-lab/a3/larch-01.json",
  "ssh_key": "/var/lib/neral-lab/ssh/larch-01",
  "known_hosts": "/var/lib/neral-lab/ssh/known_hosts"
}
~~~

`entry_host` — **публичный host `lab_ctl`** (имя или IPv4, без схемы, порта, пути и credentials): из
него строится `entry_url` и SAN сертификата. Адрес ВМ задания берётся только из `assignment_state`
и идёт в `HostName` туннеля: в `entry_host` он не годится (сервис слушает на `lab_ctl`, а не в
госте), и установка отказывает, если значения совпали.
`assignment_state` и `ssh_key`/`known_hosts` — те же, что у автодеплоя (`lab/deploy/README.md`);
`known_hosts` обязан содержать закреплённый host key этой ВМ, иначе установка отказывает до рендера.
Порт — только из диапазона `8443–8452`. **Один внешний порт — одно задание**: два задания на одном
порту входа на одном `lab_ctl` столкнутся (второй Caddy не займёт порт). Порт туннеля на loopback =
порт входа + 10000 (`18443`) — это производное значение, чтобы forward не совпал с портом входа на
том же хосте; наружу туннельный порт не открывается.

Сертификат TLS тестового этапа (ADR-032) создаёт оператор на `lab_ctl`; ключ остаётся 0600 `lab`, в
чат и логи не попадает. SAN обязан содержать `entry_host`, иначе клиент с проверкой CA не дойдёт до
страницы (`DNS:` для имени, `IP:` для IPv4):

~~~bash
sudo -u lab openssl req -x509 -newkey rsa:2048 -sha256 -days 30 -nodes \
  -subj "/CN=lab-candidate-entry" \
  -addext "subjectAltName=DNS:lab-ctl.example.internal" \
  -keyout /var/lib/neral-lab/entry/larch-01/tls/key.pem \
  -out /var/lib/neral-lab/entry/larch-01/tls/cert.pem
# entry_host — IPv4: в -addext и в проверке вместо DNS: указывается IP:203.0.113.10
sudo chmod 0600 /var/lib/neral-lab/entry/larch-01/tls/key.pem
# сертификат лежит в 0700-каталоге lab: читать его можно только от lab (владелец) или от root
sudo -u lab openssl x509 -in /var/lib/neral-lab/entry/larch-01/tls/cert.pem -noout \
  -checkhost lab-ctl.example.internal     # имя: "Hostname … does match certificate"
sudo -u lab openssl x509 -in /var/lib/neral-lab/entry/larch-01/tls/cert.pem -noout \
  -checkip 203.0.113.10                   # IPv4: "IP 203.0.113.10 does match certificate"
~~~

Установка и запуск (на `lab_ctl`, от root; из checkout платформы):

~~~bash
sudo python3 -I lab/scripts/install_entry.py install \
  --config /var/lib/neral-lab/entry/larch-01/entry.json
# stdout: entry_url (публичный host lab_ctl), отпечаток сертификата, пути; ключи/пароли не печатаются
# --start: сначала `systemctl daemon-reload` (иначе только что записанные юниты не видны systemd),
# затем `enable --now` обоих юнитов; отказ любой из команд — код 2 без запуска
sudo python3 -I lab/scripts/install_entry.py install \
  --config /var/lib/neral-lab/entry/larch-01/entry.json --start
systemctl status neral-lab-tunnel@larch-01.service neral-lab-entry@larch-01.service
journalctl -u neral-lab-tunnel@larch-01 -u neral-lab-entry@larch-01 -n 50
ss -ltnp | grep -E ':(8443|18443)\b'    # 8443 — все интерфейсы, 18443 — только 127.0.0.1
~~~

Остановка входа при сдаче задания (#42) выполняется пользователем `lab` (не root): строка sudoers
`/etc/sudoers.d/neral-lab-stop-<assignment>` (0440 root, ставится от root через
`install_entry.py install-stop-rights --config <entry.json>`, проверяется `visudo -cf` до публикации)
разрешает ровно `/usr/bin/systemctl stop neral-lab-tunnel@<assignment>.service
neral-lab-entry@<assignment>.service` — без wildcard, `disable`, `restart` и лишних аргументов.
Без файла входа `finish` доказывает отсутствие юнитов read-only `systemctl show` (`LoadState=not-found`);
установленный вход без `--entry-config`, как и неудачный `sudo -n`, — отказ сдачи, а не успех. При
уборке задания drop-in удаляется: `sudo rm -f /etc/sudoers.d/neral-lab-stop-<assignment>`.

Отпечаток сертификата (`sha256:…` в stdout установки) — открытое значение: его можно сверить при
первом открытии страницы. Сертификат самоподписанный (ADR-032): браузер без него покажет
предупреждение — это ожидаемое состояние тестового этапа, а не обход. Для `curl` нужен именно
`--cacert` с этим сертификатом (`-k` не используется): установка не проверяет SAN — она показывает
отпечаток, а соответствие SAN проверяют `openssl x509 -checkhost` (имя) / `-checkip` (IPv4) от `lab`
или root (выше) и сам `curl`.

Публичная часть (`cert.pem`) — не секрет: её копируют на машину клиента штатной доставкой
(`scp` по ключу владельца; передача сертификата кандидату — вне этой задачи).

Адрес ВМ в `assignment_state` фиксированный на время прогона. После прерывания/смены адреса ВМ
нужен обновлённый адрес (живой refresh A3 — следующий блок) и повторная установка входа: туннель
перечитывает `ssh_config` при перезапуске юнита.

### Публичный URL Airflow (`base.env` ВМ задания)

Внутри ВМ Airflow видит соединение Caddy как `http` и по умолчанию считает canonical URL
`http://127.0.0.1:8080/airflow`. Выданный вход — `https://<entry_host>:<entry_port>/airflow`,
поэтому публичный canonical URL задаётся штатной переменной runtime (`AIRFLOW_BASE_URL`, её уже читает
`lab/runtime/compose.yml`) в private `state/base.env` ВМ задания и применяется обычной командой
runtime — это нормальная настройка под выданный вход, а не ручное исправление после ошибки:

~~~bash
# на ВМ задания (runtime state принадлежит root платформы — см. lab/deploy/README.md)
# entry_host/entry_port — те же, что в entry.json
sudo sed -i '/^AIRFLOW_BASE_URL=/d' <runtime>/state/base.env
printf 'AIRFLOW_BASE_URL=https://<entry_host>:<entry_port>/airflow\n' \
  | sudo tee -a <runtime>/state/base.env >/dev/null
sudo <runtime>/lab.sh start    # compose up -d пересоздаёт airflow-webserver/scheduler с новым env
~~~

Внутренние прогоны e2e на `127.0.0.1:8080` этот шаг не трогают: без переменной действует default
compose (`http://127.0.0.1:8080/airflow`), а внешний HTTPS-сценарий использует свой `BASE_URL`.
После изменения переменной проверяется `airflow config get-value webserver base_url` в контейнере
webserver — это же проверяет healthcheck и `/airflow/health`.

## Живая приёмка (рецепт; L `0ea6393` — частично, R `06c9ad6` — внешний browser принят)

Статус на 2026-12-08: R (`06c9ad6`, ветка `feature/lab-autodeploy-live`, HEAD `bba0624`; в `main`
`08eff0d` этих коммитов нет) — внешний HTTPS-вход задания проверен вживую и принят по первичным
логам: CA входа импортирован в NSS Chromium (`tls_trust=nss-ca`), без `-k` и
`--ignore-certificate-errors`; `curl --cacert` — 401 без auth и 200 с auth; внешний browser-прогон —
4 PASS, 0 ошибок, `RESULT PASS`, rc=0. Candidate push `27a0c91…` → таймер → тот же `deployed_sha`
на странице и в Gitea; cleanup подтверждён API тем же SA/folder (0/0/0), revoke до удаления state.
По отчёту исполнителя L (`0ea6393`) вход поднимался, TLS SAN/`-checkip` сошлись, туннель и entry
active, но первичного лога L нет. E1 — датированная запись: тогда внешний browser не выполнился
(`vm_browser.sh` не загрузился), 4 PASS не заявлялись, cleanup `larch-03` не был подтверждён;
SSH-блокер и возможный остаток сняты сверкой R. L2 — internal (`http://caddy:8080`) и внешнюю
приёмку не заменяет.

Допуск на повторный живой прогон (облако, TTL, бюджет) даёт ведущий отдельно. Сценарий — команды
поверх готового стенда A2, без нового оркестратора. Непроверенные шаги ниже не заявляются
выполненными.

1. **Допуск и ресурсы.** Задание в Gitea создано из `lab/template/larch_valley`
   (`sudo -u lab … gitea_api.py create-assignment larch-01 --template-dir /opt/neral/lab/template/larch_valley`,
   состояние — `GITEA_STATE_DIR`), `assignment_state` содержит актуальный адрес ВМ, `known_hosts`
   закреплён, таймер `neral-lab-poll@larch-01.timer` пока выключен.
2. **Raw `larch_valley`** — только на ВМ задания/A2, существующей demo-моделью, без fake и без
   переноса паролей через чат. Закреплённые зависимости `demo/requirements.txt`:
   `python3 -m pip install --no-cache-dir -r demo/requirements.txt`, затем
   `python3 lab/gen/larch_valley.py --seed 42 --out <STATE>/dataset-larch-valley` и
   `lab/runtime/lab.sh reset-raw --yes --case larch_valley` (детали — `lab/docs/larch-dataset.md`).
3. **Исходный деплой до выдачи ссылки.** `deploy --sha <main SHA репозитория задания>` — страница и
   starter развёрнуты, `deploy.json` содержит `deployed_sha`.
4. **Вход.** `install_entry.py install … --start` (он сам делает `daemon-reload` перед стартом); с
   машины владельца — с публичным `cert.pem` в проверке CA (без `-k`):
   `curl --cacert cert.pem -sS -o /dev/null -w '%{http_code}\n' https://<entry_host>:8443/` → **401**
   (страница под паролем); тот же запрос с `-u <пользователь страницы>` → **200** (curl спрашивает
   пароль интерактивно, в argv его нет).
5. **ClickHouse.** Через вход `https://<entry_host>:8443/clickhouse/play` открывается (200 после
   basic-auth); `SELECT count() FROM larch_valley.fact_sale` и список таблиц проверяются штатным
   способом из `lab/runtime/README.md` («Доступ к ClickHouse через прокси», пароль из state, только
   в заголовках). Кандидат делает то же в Play по инструкции страницы.
6. **Airflow.** Сначала — публичный URL из шага выше (`AIRFLOW_BASE_URL` в `base.env` ВМ задания,
   `lab.sh start`). Затем `https://<entry_host>:8443/airflow/` → форма входа Airflow, вход реквизитами
   кандидата. Проверять именно `/airflow/`: на `/airflow/login` Airflow ВМ отвечает абсолютным `308`
   (redirect trailing slash строит Werkzeug из схемы и Host запроса). Для этого в блоке 2c включён
   штатный ProxyFix Airflow (`AIRFLOW__WEBSERVER__ENABLE_PROXY_FIX=True`, хоп схемы один — значение в
   заголовке одно) и **оба** Caddy передают схему: вход — `X-Forwarded-Proto: https` в туннель, Caddy
   ВМ — тот же заголовок в Airflow для запросов от входа (Caddyfile, `@airflow_via_entry`: выбор
   маршрута по path + входному заголовку, без IP-матчера — в контейнере пир соединения это bridge
   gateway, а не `127.0.0.1`); прямой запрос на `127.0.0.1:8080` (e2e, отладка) остаётся http.
   Поддержка этого ключа Airflow 2.9.3 и значения ProxyFix локально **не проверены** (образа нет):
   здесь проверяется браузером и `curl` на
   стенде — `Location` 308 обязан вести на тот же `https://<entry_host>:8443/airflow/…`. Если форма
   не достигается или `Location` уводит на `http://`/чужой адрес, вход неисправен и это блокер
   приёмки, а не повод для обхода через другой URL: снимается причина (заголовки/ProxyFix/base_url)
   и проверка повторяется.
7. **BI.** Одноразовая ВМ без привилегированных учётных данных, существующий chrome/CDP
   (`e2e/lib/chrome.py`): `https://<адрес>:8443/bi/` показывает нейтральный marker стартера.
8. **Кандидат.** `git clone https://<gitea>/assignments/larch-01`, правка видимого marker в
   `bi/frontend/src`, `git push origin main` — реквизитами кандидата со страницы.
9. **Автодеплой.** Таймер включён (`neral-lab-poll@larch-01.timer`), `journalctl -u
   neral-lab-poll@larch-01` показывает цикл; commit status в Gitea `pending` → `success`; страница
   показывает `deployed_sha` = pushed SHA; в браузере новый marker. Отказ деплоя — `failure`, не
   `success`.
10. **Уборка.** Только свои временные ресурсы и явными командами, без расчёта на расписание
    (подтверждённого reaper/TTL на стенде нет):

    ~~~bash
    # 1. автодеплой и вход этого задания — только его инстансы
    sudo systemctl disable --now neral-lab-poll@larch-01.timer
    sudo systemctl disable --now neral-lab-entry@larch-01.service neral-lab-tunnel@larch-01.service
    # 2. private state входа этого задания (конфиг, ssh_config, Caddyfile, TLS) — после остановки юнитов
    sudo rm -rf /var/lib/neral-lab/entry/larch-01
    # 3. временное задание в Gitea: блокировка аккаунта, PAT и SSH-ключи (текущий механизм C2)
    sudo bash -c 'set -a; . /etc/neral-lab/gitea.env; set +a; exec sudo -u lab --preserve-env \
      /usr/bin/python3 -I /opt/neral/lab/scripts/gitea_api.py revoke larch-01'
    # 4. платная ВМ приёмки — удалить и ПОДТВЕРДИТЬ удаление
    python3 e2e/stand/yc/yc_vm.py destroy larch-01
    python3 e2e/stand/yc/yc_vm.py list            # ВМ task-larch-01 в списке быть не должно
    ~~~

    `revoke` читает state задания (`GITEA_STATE_DIR/larch-01.json`), поэтому state Gitea удаляется
    только **после** revoke — иначе отзыв уже нечего доказывать. `GITEA_DEPLOY_TOKEN_FILE` и
    `GITEA_STATE_DIR/deploy-identity/` (identity state) — общая read-only deploy-идентичность всех
    заданий `lab_ctl` (`lab/deploy/README.md`): при уборке одного задания они не удаляются.

    Шаблонные unit-файлы `/etc/systemd/system/neral-lab-entry@.service` и
    `neral-lab-tunnel@.service` — **общие для всех заданий** на этом `lab_ctl` (`install_entry.py`
    пишет их для каждого `install`): при уборке одного задания они не удаляются и `daemon-reload`
    для их удаления не нужен — иначе сломаются работающие входы других заданий. Удаление шаблонов —
    уборка всего стенда, отдельное решение ведущего, а не шаг уборки задания.
    `destroy` сам проверяет, что ВМ исчезла (диски удаляются вместе с ней); отказ `destroy` — остаток,
    который нельзя закрыть обещанием расписания: повторить или удалить вручную и назвать ведущему.
    Статус TTL/reaper запрашивается от `lab`: `yc_vm.secure_state_dir` принимает каталог state только
    с владельцем = текущий uid (и закрытыми правами), поэтому от root команда отвергается на этой
    проверке владельца, хотя права root позволяют прочитать файл:
    `sudo -n -u lab env HOME=/home/lab python3 -I /opt/neral/e2e/stand/yc/reaper.py status`;
    отказ от root — ограничение валидатора state, а не признак отсутствия ВМ.
    Остаток, который этот рецепт не убирает: репозиторий задания в Gitea — механизма удаления в
    `gitea_api` нет (есть только `revoke`: аккаунт блокируется, PAT и SSH-ключи удаляются). Удаление
    репозитория — отдельное решение владельца, а не скрытая часть уборки.

## Границы

- По отчёту исполнителя L (`0ea6393`) — **самоотчёт, первичный лог не сохранён, для L независимо не
  принято**: Caddy входа в контейнере, SSH-туннель, самоподписанный TLS, `curl --cacert` (401/200),
  ClickHouse через вход, BI ping; `AIRFLOW_BASE_URL`/ProxyFix живым редиректом отдельно не
  подтверждены. Внешний браузерный прогон (форма Airflow, BI marker, страница с `deployed_sha`)
  **принят в R** (`06c9ad6`): 4 PASS/0 ошибок по внешнему HTTPS-входу; L2 был и остаётся internal и
  внешнюю приёмку не заменяет.
- Локально проверяется `lab/scripts/test_install_entry.py`: рендер ssh/Caddy конфигурации на
  синтетическом private state (loopback-only forward, pin host key, отсутствие agent forwarding),
  порты из диапазона `8443–8452`, `entry_url` от публичного host `lab_ctl` (не от адреса ВМ задания),
  `daemon-reload` перед `enable --now` (с подменой `subprocess`), отказ на незакреплённый host
  key/неприватный TLS-ключ, установка юнитов с фиксированными путями и закреплённым тегом Caddy.
  Флаг ProxyFix и передача схемы через оба Caddy — текстовые проверки `lab/runtime/test_runtime.py`
  (Caddy `validate` без Docker не запускается).
- E0 (`06c9ad6`, external browser с доверенным CA) добавлен только в feature-ветку; этот режим
  впервые проверен живьём в R. Не входит: живой refresh A3/адреса, reaper, оценка решения,
  production TLS/DNS (C1, ADR-032).
