# Автодеплой задания на `lab_ctl` (#37 блок 2b)

Доверенный опрос Gitea раз в 30 секунд и точный деплой одного задания: `push` в `main` →
`fetch_solution` (снимок точного SHA) → `deliver_solution` (SSH-доставка проверенного снимка) →
`lab_dispatch` на ВМ задания (активация release + обновление страницы) → commit status в Gitea.
Ни кандидатский код, ни admin-токен Gitea на ВМ не попадают: в гость уходит только release по
allowlist `bi/`, `airflow/dags/`, `dbt/` и allowlist полей страницы.

| Файл | Роль |
| --- | --- |
| `lab/scripts/deploy_assignment.py` | `deploy --config <json> --sha <40hex>` и `poll-once --config <json>` |
| `lab/scripts/lab_dispatch.py` | entrypoint на ВМ задания (root через узкую строку sudoers): активация + страница |
| `neral-lab-poll@.service`, `neral-lab-poll@.timer` | один цикл; экземпляр на задание (`%i` = assignment id) |

## Стендовая подготовка (до включения таймера)

1. **`lab_ctl`**: пользователь `lab` и его защищённый state — владелец файлов ниже, каталоги 0700:

   ~~~bash
   sudo useradd --system --home /var/lib/neral-lab --shell /usr/sbin/nologin lab
   sudo install -d -m 0700 -o lab -g lab /var/lib/neral-lab/{assignments,snapshots,a3,ssh,deploy}
   ~~~

2. **Платформенные модули на `lab_ctl`** (те же файлы, что установлены на ВМ задания):

   ~~~bash
   sudo install -d -m 0755 /opt/neral/lab/scripts
   sudo install -m 0755 lab/scripts/{deploy_assignment,fetch_solution,deliver_solution,gitea_api,render_page,solution_snapshot}.py /opt/neral/lab/scripts/
   ~~~

3. **`/etc/neral-lab/gitea.env`** (0600 `lab:lab`) — доступ к Gitea для опроса и чтения repo задания:

   ~~~
   GITEA_URL=https://<gitea-host>
   GITEA_ADMIN_TOKEN=<admin token, только lab_ctl>
   GITEA_DEPLOY_USER=deploy-bot
   GITEA_DEPLOY_TOKEN_FILE=/var/lib/neral-lab/gitea/deploy-token
   ~~~

   `GITEA_DEPLOY_TOKEN_FILE` — файл 0600 `lab:lab` с read-only токеном пользователя `deploy-bot`
   (git fetch репозитория задания); сам токен в env-файл не пишется.

4. **Private-конфиг задания** `/var/lib/neral-lab/assignments/<assignment>.json` (0600 `lab:lab`):

   ~~~json
   {
     "assignment_id": "larch-01",
     "components": ["bi"],
     "snapshot_parent": "/var/lib/neral-lab/snapshots",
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
   - `assignment_state` — защищённый A3-кэш (`assignment_id`, `vm_id`, `public_ip`, `status: ready`),
     который читает доставка. На стенде A2 это явно настроенный **фиксированный** endpoint из private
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
sudo -u lab /usr/bin/python3 -I /opt/neral/lab/scripts/deploy_assignment.py \
  deploy --config /var/lib/neral-lab/assignments/larch-01.json --sha <40hex>
sudo -u lab /usr/bin/python3 -I /opt/neral/lab/scripts/deploy_assignment.py \
  poll-once --config /var/lib/neral-lab/assignments/larch-01.json
~~~

`deploy` — деплой точного SHA без commit status; `poll-once` — один цикл опроса, он же ставит статус.
Обе команды пишут в stdout одну JSON-строку итога; отказ — код 2 и безопасный текст в stderr.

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

- Не сделано здесь: живой refresh A3/облако, внешняя выдача страницы и TLS на `lab_ctl` (прокси,
  порт задания, пароль страницы), reaper прерываемых ВМ, предметная оценка решения.
- Не проверено этим блоком вживую: настоящие Gitea, SSH, Docker, ClickHouse, прерываемая ВМ.
  Локально проверены настоящие `fetch_solution`/`deliver_solution`/`receive_solution`/
  `activate_solution`/`render_page` на tempFS с подменой только внешних границ (клиент Gitea,
  `ssh`, `lab.sh`):
  `python3 -m unittest lab.scripts.test_deploy_assignment lab.scripts.test_lab_dispatch`.
