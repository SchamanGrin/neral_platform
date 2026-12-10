# Автодеплой задания на `lab_ctl` (#37 блок 2b)

Доверенный опрос Gitea раз в 30 секунд и точный деплой одного задания: `push` в `main` →
`fetch_solution` (снимок точного SHA) → `deliver_solution` (SSH-доставка проверенного снимка) →
`lab_dispatch` на ВМ задания (активация release + обновление страницы) → commit status в Gitea.
Кандидатский код **на `lab_ctl` не исполняется и не импортируется**: в гость уходит release по
allowlist `bi/`, `airflow/dags/`, `dbt/` (там его исполняют контейнеры платформы), а на `lab_ctl`
остаются только исходный SHA, приватные ключи, candidate-only поля страницы и admin-токен Gitea.
Внешний HTTPS-вход задания — отдельно, `lab/deploy/entry.md` (блок 2c).

## Состояние проверки (2026-12-08)

Код и живой прогон L проверялись на `0ea6393`, R — на коде `06c9ad6` (ветка `feature/lab-autodeploy-live`,
HEAD `bba0624`); в `main` (`08eff0d`) этих коммитов нет — принятие feature-ветки не переносится на
`main`. Read-only deploy-идентичность появилась только в `c5bfe9c`/`0ea6393`, её нет в `main`.

Подтверждено первичными данными (`V`/журнал): Gitea statuses (pending→success, failure→fix→success),
не-admin `deploy-bot` с read ровно на repo, revoke и cleanup `larch-01` (юниты inactive,
порты 8443/18443 = 0, YC instances/disks/addresses = 0, reaper active), журнал таймера `e214127`.
Триггер таймера доказывает только этот журнал; poll-once тем же кодом (E1) доказательством
таймера не является.

R (2026-12-08, `06c9ad6`) — внешний путь одного задания **принят по первичным логам**:
candidate push `27a0c91…` 13:18:42Z → таймер сам обнаружил SHA 13:19:24Z (≈42 с) → Gitea
`pending`→`success`, страница показывает тот же `deployed_sha`, повторный цикл — `skipped`;
внешний HTTPS browser-прогон — 4 PASS, 0 console/page/network/HTTP-ошибок, `RESULT PASS`, rc=0;
cleanup подтверждён API тем же SA/folder (instances/disks/addresses 0/0/0), revoke до удаления
state, отказ Git rc=128. Оценка стоимости ≈2–3 ₽ по публичному тарифу (биллинг не читался).

По отчёту исполнителя L (`0ea6393`) — **самоотчёт, первичный лог не сохранён, для L независимо не
принято**: `prepare-deploy`, реальный `git push`, SSH-доставка, runtime/ClickHouse, внешний
HTTPS-вход (TLS/`curl`, 401/200). Значительная часть этого пути повторена вживую и принята в R
(`06c9ad6`). Не принято: полная изоляция/C6/ISO, второе задание, cookie-revoke, предметная оценка;
внешний пилот не начат. E1 остаётся датированной историей: тогда внешний browser-лог не сохранился,
а cleanup `larch-03` не был подтверждён; его SSH-блокер и возможный остаток сняты сверкой R.

| Файл | Роль |
| --- | --- |
| `lab/scripts/deploy_assignment.py` | `deploy --config <json> --sha <40hex>` и `poll-once --config <json>` |
| `lab/scripts/lab_dispatch.py` | entrypoint на ВМ задания (root через узкую строку sudoers): активация + страница |
| `lab/scripts/install_entry.py` | установка внешнего входа на `lab_ctl` (`lab/deploy/entry.md`) |
| `lab/scripts/examiner_review.py` | операторский туннель просмотра сданного решения после `review-start` (#49; `lab/scripts/README.md`, «Просмотр сданного решения») |
| `neral-lab-poll@.service`, `neral-lab-poll@.timer` | один цикл; экземпляр на задание (`%i` = assignment id) |
| `neral-lab-lifecycle@.service`, `neral-lab-lifecycle@.timer` | сдача по `candidate_deadline` (#42): проверка раз в 5 минут, после срока — полный `finish`; удаления нет |
| `/etc/sudoers.d/neral-lab-stop-<id>` | root-owned drop-in: `lab` может только `systemctl stop` точных юнитов этого задания |

## Стендовая подготовка (до включения таймера)

1. **`lab_ctl`**: пользователь `lab` и его защищённые каталоги уже созданы паспортом
   `devops/servers/lab-ctl/README.md` (`setup.sh`: `useradd -m -s /bin/bash lab`, группа `docker`,
   `/srv/lab/**` 0700 `lab:lab`). Повторно пользователя не создавать и чужие права/каталоги не менять —
   только докатать приватные каталоги автодеплоя (владелец `lab`, 0700; файлы внутри 0600):

   ~~~bash
   sudo install -d -m 0700 -o lab -g lab \
     /var/lib/neral-lab/{assignments,snapshots,a3,ssh,deploy,entry,gitea}
   ~~~

2. **Платформенные модули на `lab_ctl`** (те же файлы, что установлены на ВМ задания):

   ~~~bash
   sudo install -d -m 0755 /opt/neral/lab/scripts /opt/neral/lab/template
   sudo install -m 0755 lab/scripts/{deploy_assignment,fetch_solution,deliver_solution,gitea_api,render_page,solution_snapshot,install_entry,lab_lifecycle,examiner_review}.py /opt/neral/lab/scripts/
   sudo cp -a lab/template/larch_valley /opt/neral/lab/template/
   ~~~

3. **`/etc/neral-lab/gitea.env`** (0600 `lab:lab`) — доступ к Gitea для опроса и чтения repo задания:

   ~~~
   GITEA_URL=https://<gitea-host>
   GITEA_CA_FILE=/var/lib/neral-lab/gitea/ca.crt
   GITEA_STATE_DIR=/var/lib/neral-lab/gitea
   GITEA_ADMIN_TOKEN=<admin token, только lab_ctl>
   GITEA_DEPLOY_USER=deploy-bot
   GITEA_DEPLOY_TOKEN_FILE=/var/lib/neral-lab/gitea/deploy-token
   ~~~

   `GITEA_CA_FILE` — открытая часть CA Gitea (`certs/gitea.crt`, `lab/gitea/README.md`): её читают и
   urllib-клиент (`gitea_api`), и `git fetch` (`fetch_solution` передаёт её как `GIT_SSL_CAINFO`), поэтому
   самоподписанный Gitea проверяется без отключения TLS. Без CA `urllib`/`git` откажут — это верный
   отказ, а не повод для `http://`. CA копируется **доверенным SSH с ВМ Gitea** (публичный
   `certs/gitea.crt` из `GITEA_HOME`, не из непроверенного TLS и не `-k`). `install` работает только
   с локальными путями, поэтому перенос — два шага: `scp` по закреплённому host key в staging-каталог
   вне git, затем `install` из него; владелец/группа и права ставятся `install`:

   ~~~bash
   staging=$(mktemp -d) && chmod 700 "$staging"
   scp -q -i <ssh_key> -o IdentitiesOnly=yes \
     -o UserKnownHostsFile=/var/lib/neral-lab/ssh/gitea_known_hosts -o StrictHostKeyChecking=yes \
     <ssh_user>@<gitea-host>:/opt/gitea/certs/gitea.crt "$staging/ca.crt"
   sudo install -m 0644 -o lab -g lab "$staging/ca.crt" /var/lib/neral-lab/gitea/ca.crt
   rm -rf "$staging"
   ~~~

   `<ssh_key>` / `<ssh_user>` / `<gitea-host>` берутся из конфигурации стенда (не из argv с секретом),
   `UserKnownHostsFile` — тот же закреплённый host key, что у доставки; `StrictHostKeyChecking=yes`
   отвергает незакреплённый сервер (TOFU нет).

   `GITEA_DEPLOY_TOKEN_FILE` — файл 0600 `lab:lab` с read-only токеном пользователя `deploy-bot`
   (git fetch репозитория задания); сам токен в env-файл не пишется. Идентичность и токен готовятся
   командой `prepare-deploy` (admin Basic, не admin-токен создания PAT) после создания repo задания:

   ~~~bash
   sudo bash -c 'set -a; . /etc/neral-lab/gitea.env; set +a; exec sudo -u lab --preserve-env \
     /usr/bin/python3 -I /opt/neral/lab/scripts/gitea_api.py prepare-deploy larch-01'
   ~~~

   Команда создаёт/подтверждает не-admin `deploy-bot` (собственный пароль и `user_id` — только в
   state 0600, не печатаются), выдаёт ему **read** collaborator ровно на `assignments/larch-01`
   (не org owner/member и не write), создаёт один PAT `read:repository` и записывает его в
   `GITEA_DEPLOY_TOKEN_FILE` 0600; read-back — чтение `branches/main` этим токеном проходит, создание
   ветки отказывается. Состояние (id пользователя/токена и значение токена для восстановления файла)
   — `GITEA_STATE_DIR/deploy-identity/identity.json` 0600 (отдельный подкаталог: имя
   `deploy-identity.json` в корне state совпало бы со state задания `deploy-identity`; файл токена
   не может указывать в этот подкаталог или на `<state>/<assignment_id>.json` — отказ до запросов).
   Повтор идемпотентен и не создаёт второй токен;
   утерянный на сервере или незаписанный токен — явный отказ, а не слепое повторение. Значения
   токена/пароля не печатаются; в stdout — только безопасные статусы (`access: read`, `write: false`).
   `GITEA_ADMIN_TOKEN` для git fetch не используется — только для admin-операций `lab_ctl`.
   Запускать после `create-assignment` (шаг 6) и **до первого деплоя**: read-back требует
   существующую ветку `main`; существующий `deploy-bot` без записи владения, site admin или участник
   org — отказ, а не усыновление аккаунта.

4. **Private-конфиг задания** `/var/lib/neral-lab/assignments/<assignment>.json` (0600 `lab:lab`):

   ~~~json
   {
     "assignment_id": "larch-01",
     "components": ["bi"],
     "snapshot_parent": "/var/lib/neral-lab/snapshots",
     "submission_snapshot_parent": "/var/lib/neral-lab/submission-snapshots",
     "diagnostics_archive_parent": "/var/lib/neral-lab/diagnostics-archives",
     "diagnostics_credentials": "/var/lib/neral-lab/diagnostics/larch-01.json",
     "assignment_state": "/var/lib/neral-lab/a3/larch-01.json",
     "ssh_key": "/var/lib/neral-lab/ssh/larch-01",
     "known_hosts": "/var/lib/neral-lab/ssh/known_hosts",
     "gitea_state": "/var/lib/neral-lab/gitea/larch-01.json",
     "task_file": "/opt/neral/lab/template/larch_valley/README.md",
     "state_dir": "/var/lib/neral-lab/deploy"
   }
   ~~~

   - `components` — явный выбор; аналитическое задание разворачивает `bi`, `dags`/`dbt` только если
     задание их действительно использует;
   - `submission_snapshot_parent` (0700) — защищённый каталог вне ВМ/HTTP для immutable снимка кода
     сдачи до stop/revoke (`lab_lifecycle.py finish`, блок C1a);
   - `diagnostics_archive_parent` (0700) — защищённый каталог вне ВМ/HTTP для immutable архива
     очищенной диагностики сдачи до stop/revoke (`lab_lifecycle.py finish` + `archive_diagnostics.py`,
     блок C1b). Структура `<parent>/<assignment>/<generation>/` (0700/0600). Ссылка на архив
     фиксируется в lifecycle до stop; повтор `finish` сверяет архив локально, без входа уже
     остановленной ВМ. Автоматической уборки нет: накопление убирается вручную оператором;
   - `diagnostics_credentials` — private JSON 0600 `lab:lab` источника диагностики этого задания,
     ровно три ключа: `origin` (`https://<entry-host>[:port]` входа задания — без path/credentials),
     `ca_file` (сертификат CA тестового TLS входа, ADR-032) и `password_file` (обычный файл 0600
     с паролем basic-auth страницы). Значение пароля в конфиге не принимается — только путь.
     Пароль страницы генерируется на ВМ (`lab.sh init`) и передаётся кандидату владельцем (ADR-029),
     поэтому `lab_ctl` должен получить свою копию через защищённый операторский канал; это НЕ
     candidate `.env`, НЕ Gitea state и не argv. Существующие конфиги заданий нужно дополнить
     обоими полями явно: finish без них отказывает (`config`), silent legacy-обхода нет;
   - `assignment_state` — защищённый A3-кэш (`assignment_id`, `vm_id`, `public_ip`, `status: ready`),
     который читает доставка. Для просмотра экзаменатора (#49) он служит только источником pinned
     host key ВМ: актуальный адрес после `review-start` читается из state контроллера `yc_vm`. На стенде A2 это явно настроенный **фиксированный** endpoint из private
     state — не живой refresh A3 (перечитывание адреса после `start` прерываемой ВМ — следующий
     блок);
   - `ssh_key` (0600) и `known_hosts` (0600) — SSH-ключ ВМ задания и закреплённый host key: без pin
     доставка отказывает;
   - `gitea_state` — файл, который пишет `gitea_api create-assignment` (`assignment`, `user`,
     `password`, `phase`); отсюда берутся реквизиты кандидата **только для страницы**;
   - `task_file` — README кандидатского комплекта в checkout `lab_ctl`
     (`lab/template/larch_valley/README.md`).

5. **ВМ задания**: платформа уже разложила runtime и платформенные файлы
   (`install_runtime.py` ставит receiver, dispatcher и две точные строки sudoers) и выполнила
   `lab.sh init/start` **от root**: активация читает `state/base.env`/`state/secret.env` и
   собственный state, поэтому владелец runtime state — root платформы.
6. **Репозиторий задания и исходный деплой до выдачи ссылки.** Репозиторий создаётся существующим
   `gitea_api` из кандидатского комплекта (сервер только копирует файлы, код не исполняет).
   Рабочий вариант (env — из `gitea.env`, без печати секретов; `--preserve-env` передаёт только
   перечисленные переменные дочернему процессу, сами значения не печатаются):

   ~~~bash
   sudo bash -c 'set -a; . /etc/neral-lab/gitea.env; set +a; exec sudo -u lab --preserve-env \
     /usr/bin/python3 -I /opt/neral/lab/scripts/gitea_api.py create-assignment larch-01 \
     --template-dir /opt/neral/lab/template/larch_valley'
   ~~~

   Состояние задания (`user`, `password`, `assignment`, `phase`) пишется в
   `GITEA_STATE_DIR`/`larch-01.json` — тот же файл, что `gitea_state` в конфиге задания; пароли не
   печатаются. Затем — read-only deploy-доступ для fetch (шаг 3, `prepare-deploy larch-01`), и только
   после него до выдачи ссылки — исходный деплой точного SHA `main`:

   ~~~bash
   sudo systemctl start neral-lab-poll@larch-01.service   # один цикл: деплой + статус; нужен и для первой выдачи
   ~~~

## Запуск таймера

~~~bash
cd <checkout платформы>
sudo install -m 0644 lab/deploy/neral-lab-poll@.service /etc/systemd/system/
sudo install -m 0644 lab/deploy/neral-lab-poll@.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now neral-lab-poll@larch-01.timer
systemctl list-timers 'neral-lab-poll@*'
journalctl -u neral-lab-poll@larch-01 -f      # журнал одного цикла
sudo systemctl stop neral-lab-poll@larch-01.timer   # выключить автодеплой задания
~~~

Ручные команды (те же, что у таймера; полезны для проверки стенда):

~~~bash
# один цикл руками — через тот же юнит, поэтому EnvironmentFile и User=lab подхватываются systemd:
# `sudo -u lab python3 …` так env-файл НЕ загружает, запускать poll-once вручную от lab не нужно.
sudo systemctl start neral-lab-poll@larch-01.service
journalctl -u neral-lab-poll@larch-01 -n 50
# точный SHA без commit status — env нужен только для Gitea-операций, путь тот же:
sudo bash -c 'set -a; . /etc/neral-lab/gitea.env; set +a; exec sudo -u lab --preserve-env \
  /usr/bin/python3 -I /opt/neral/lab/scripts/deploy_assignment.py deploy \
  --config /var/lib/neral-lab/assignments/larch-01.json --sha <40hex>'
~~~

`deploy` — деплой точного SHA без commit status; `poll-once` — один цикл опроса, он же ставит статус.
Обе команды пишут в stdout одну JSON-строку итога; отказ — код 2 и безопасный текст в stderr.

## Сдача по сроку: `neral-lab-lifecycle@` (#42)

Доверенный срок (`candidate_deadline`) — конец работы кандидата. Штатная сдача по нему —
per-assignment юнит на том же `lab_ctl`, без общего демона и без участия reaper:

~~~bash
cd <checkout платформы>
# 1. узкое право: только `systemctl stop` двух юнитов этого задания (root, visudo -cf до публикации)
sudo python3 -I lab/scripts/install_entry.py install-stop-rights \
  --config /var/lib/neral-lab/entry/larch-01/entry.json
# 2. юниты проверки срока (те же на все задания, экземпляр — assignment id)
sudo install -m 0644 lab/deploy/neral-lab-lifecycle@.service lab/deploy/neral-lab-lifecycle@.timer \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now neral-lab-lifecycle@larch-01.timer
systemctl list-timers 'neral-lab-lifecycle@*'
journalctl -u neral-lab-lifecycle@larch-01 -n 50
~~~

- Юнит работает от `lab` (тот же `/etc/neral-lab/gitea.env` и state, что у `neral-lab-poll@`);
  путь к `yc_vm.py`/inventory/state — необязательный `/etc/neral-lab/lifecycle.env` (0600 `lab`),
  иначе — умолчания `yc_vm.py` из `/opt/neral/e2e/stand/yc` (`YC_VM_STATE_DIR` по умолчанию
  `~lab/.local/state/neral-yc-vm`; срок читается из этой записи).
- Каждые 5 минут `lab_lifecycle.py deadline`: до `candidate_deadline` — `not_due` без действий;
  начатая (`finishing`) сдача доводится; после срока — полный `finish` (STOPPED, диски сохранены,
  Gitea-доступ отозван, вход закрыт). `destroy` по сроку НЕ вызывается никогда. Точность —
  `OnUnitActiveSec=5min` + `AccuracySec=30s`: отключение идёт не в момент `candidate_deadline`, а
  в пределах ~5,5 минут после него; точный срок не обещается (уточнение таймера — отдельная
  оптимизация, а не блокер сдачи). Это ориентир при нормальной работе: ошибки fetch/cloud/revoke
  и retry могут увеличить задержку; диски оплачиваются до ручного destroy.
- `finish` без `--entry-config` не считает вход отсутствующим: юнит передаёт канонический путь
  входа, а если файла нет — выполняется read-only `systemctl show` (`verify_absent`); установленные
  юниты — отказ, а не успешная сдача.
- Отказ (занятый lock, Gitea/systemd, недоверенный state срока) — код 2 и строка в journal; повтор —
  следующим тиком. Ограничение — `StartLimitBurst=12`/час в юните: после него systemd перестаёт
  запускать и это видно в `systemctl status neral-lab-lifecycle@<id>`.
- При штатной сдаче таймер остаётся включённым и дальше тикает без действий (`finished`); при уборке
  задания он выключается руками (ниже). Таймер `neral-lab-poll@<id>` при сдаче не останавливается —
  `poll-once` отказывает по guard-у `lifecycle`; останавливать его нужно явно при уборке.
- Удаление private-прав и drop-in при уборке задания:

  ~~~bash
  sudo systemctl disable --now neral-lab-lifecycle@larch-01.timer
  sudo rm -f /etc/sudoers.d/neral-lab-stop-larch-01
  # шаблонные юниты neral-lab-lifecycle@.* — общие для всех заданий: не удалять
  ~~~

- Legacy A3/A4 (без `--mode review-retained`) этим путём не живёт: у них прежняя `vm_deadline`-
  семантика reaper. Живая проверка юнита/`sudo -n`/timer — отдельная облачная приёмка.

## Кандидатский вход

Внешний HTTPS-вход задания (`https://<адрес lab_ctl>:8443/`) ставится отдельной командой
`install_entry.py install` — `lab/deploy/entry.md` (схема, TLS, порты, порядок живого прогона).
Он не меняет автодеплой: таймер опрашивает Gitea, вход только отдаёт страницу/BI/Airflow/ClickHouse
через SSH-туннель. Выдача ссылки и пароля кандидату — вручную, вне системы (ADR-032).

## Семантика цикла

- `poll-once` читает SHA ветки `main` (`gitea_api.GiteaClient.head`). Совпадение с локально записанным
  успешным SHA → `skipped`: тот же commit не разворачивается повторно и статус не переписывается.
- Перед попыткой ставится commit status `pending`, после — `success` или `failure` с шагом отказа.
  Отказ Gitea, доставки или активации никогда не выдаётся за `success`; последний успешный SHA
  (`<state_dir>/<assignment>/last-deploy.json`) отказом не стирается.
- Один `flock` на задание: параллельный цикл или ручная команда получают `busy`/отказ, двойного
  деплоя нет. Новый пуш во время деплоя проверяется следующим циклом — очереди нет.
- Страница задания обновляется тем же state активации (`<state-dir>/<assignment>/deploy.json`):
  кандидат видит `attempted_sha`, `deployed_sha`, статус и шаг.

## Границы этого блока

- Сделано в блоке 2c (код и конфигурация, без живого запуска): внешний HTTPS-вход задания на
  `lab_ctl` — `install_entry.py`, `neral-lab-tunnel@.service`, `neral-lab-entry@.service`,
  `lab/deploy/entry.md` с рецептом живой приёмки.
- Не сделано здесь: живой refresh A3/облако, reaper прерываемых ВМ, предметная оценка решения.
- Подтверждено первичными данными (`V`/журнал): таймер и Gitea statuses (pending→success,
  failure→fix→success), revoke и cleanup `larch-01`.
- По отчёту исполнителя L (`0ea6393`) — **самоотчёт, первичный лог не сохранён, для L независимо не
  принято**: настоящие Gitea, read-only deploy-токен, SSH-доставка, Docker/runtime, ClickHouse
  (23 таблицы, `fact_sale` 260317), прерываемая ВМ, внешний HTTPS-вход (Caddy/туннель/TLS через
  `curl`). R (`06c9ad6`) повторил этот путь вживую и принял внешний browser-прогон: 4 PASS,
  0 ошибок, push `27a0c91…` → таймер → SHA за ≈42 с, cleanup API 0/0/0. L2 остаётся internal
  и внешнюю приёмку не заменяет. E1 — историческая запись: тогда browser не выполнился и cleanup
  не подтвердился. Не принято: полная изоляция/C6/ISO, второе задание, cookie-revoke, оценка.
  Локально проверены `fetch_solution`/`deliver_solution`/
  `receive_solution`/`activate_solution`/`render_page` на tempFS с подменой только внешних границ
  (клиент Gitea, `ssh`, `lab.sh`) и рендер входа на синтетическом private state:
  `python3 -m unittest lab.scripts.test_deploy_assignment lab.scripts.test_lab_dispatch
  lab.scripts.test_install_entry`.

## B2c: Диагностика На ВМ Задания (Локально Проверенный Код)

Это отдельная **явная операторская процедура**, не расширение controller lifecycle #42.
Новые порты, daemon, HTTP API, привилегии кандидата не добавляются. Здесь только synthetic
проверки; реальные systemd/Docker/Caddy/TLS и установка на ВМ пока НЕ проверены.
Ни одну из следующих команд не запускать на машине разработки владельца.

Предпосылки на отдельно разрешённой ВМ: актуальный `install_runtime.py` уже доставил
платформенные скрипты; `initialize_runtime.py` завершил init; страница и candidate-only credential
artifact сформированы. Один assignment/Compose project на ВМ. State только
`/opt/neral/lab/runtime/state`0700, page только `state/page`0700, raw activation capture остаётся
в `state/activation-diagnostics` вне HTTP. Custom LAB_STATE/LAB_PAGE_DIR этот setup не поддерживает.
Действия от root, шаги install/start раздельны:

```sh
python3 /opt/neral/lab/scripts/setup_diagnostics.py install --assignment <assignment-id>
python3 /opt/neral/lab/scripts/setup_diagnostics.py start
python3 /opt/neral/lab/scripts/setup_diagnostics.py status
python3 /opt/neral/lab/scripts/setup_diagnostics.py stop
```

`install` атомарно создаёт `state/diagnostics-binding.json`0600 и устанавливает ровно
`/etc/systemd/system/neral-lab-diagnostics.{service,timer}`0644. Проверяется trusted installed
compose.yml `name: neral-lab`, соответствующий default lab.sh. lab.sh всегда передаёт `-p`,
поэтому COMPOSE_PROJECT_NAME из base.env не является фактическим project. Неоднозначные
project/path overrides в base.env отказывают. Если оператор ранее запускал runtime с явным
`LAB_COMPOSE_PROJECT`, он обязан передать этот точный project через `install --project <name>`;
унаследованное окружение не читается. Assignment id не используется как project по догадке.
Настройки из кандидатского репозитория не принимаются. Повтор same binding идемпотентен;
смена assignment/project отказывает, чужие ресурсы не усыновляются. Owner/mode/symlink/hardlink
и компоненты путей проверяются; от hostile concurrent root это не защита.

`start` проверяет binding, делает daemon-reload и enable --now только конкретного timer.
Первый запуск по OnBootSec=15s (если boot уже прошёл, systemd запускает его сразу). Snapshot
ещё нужно проверить через status. Timer `OnUnitInactiveSec=15s`, `AccuracySec=1s`: oneshot
не перекрывается сам с собой, общий nonblocking flock покрывает весь collector и setup,
включая ручной сбор. Сервис запускает фиксированный установленный скрипт без shell и env-файла,
без секретов в argv/journal. `TimeoutStartSec=45`, `TimeoutStopSec=5`, KillMode=control-group,
SIGKILL и Restart=no не дают копить процессы. Docker read по-прежнему ограничен30s/command;
совокупность источников МОЖЕТ не уложиться в45s — это явная collection failure, а не silent success.
В таком случае systemd убивает cgroup, старый atomic manifest остаётся и затем устаревает.
Производительность реального runtime не измерялась; интервал гарантировать нельзя.

При успешных сборах bound45s + pause15s + следующий bound45s (+accuracy) укладывается в
freshness120s, считая от НАЧАЛА предыдущего сбора. При медленном I/O, timeout, остановке,
ошибке публикации или scheduler delay это не гарантия: stale виден явно. Status JSON различает
`timer` inactive/active, `service_result` (включая timeout/exit-code), `collection` failure,
`snapshot` no_snapshot/fresh/stale, age и summary источников. Это состояние последнего snapshot,
не подтверждение готовности всех сервисов. Нет history/manifest — не «ошибок не было».
Malformed/unsafe snapshot даёт отказ, а не no_snapshot.

Collector exit0 = все sources ok; exit2 = только ожидаемый `controller-delivery unavailable`;
exit3 = хотя бы один иной failed/oversized/unavailable source (даже при опубликованном snapshot);
exit1 = collection/binding/publication refusal, старый manifest не подменяется. Manifest.summary
явно содержит partial/source_failures и списки failed/unavailable. SuccessExitStatus=2 принимает
только известное ограничение, не exit3; partial НЕ означает полную готовность. Отсутствие
activation history, query permission errors, oversized и unsafe files остаются source failures.

`stop` disable --now только `neral-lab-diagnostics.timer`, затем stop только соответствующего
service (вся cgroup). Иные units не трогает. Опубликованный snapshot не удаляется, становится
stale. Collector новых доступов не открывает: после закрытия HTTPS-входа/туннеля снаружи он
недоступен вместе с diagnostics endpoint. Сам stop НЕ отзывает существующий HTTPS-доступ.
Интеграция установки/старта/остановки в trusted #42 lifecycle — отдельный следующий блок.

B2 не закрыт: streaming больших sources, file-only scheduler/manager, controller-delivery,
точный Docker event period и live-приёмка остаются за границей. Команды systemctl выше
реально здесь не исполнялись, unit assertions не доказывают работу systemd/Caddy/Docker.
