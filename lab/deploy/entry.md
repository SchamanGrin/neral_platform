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
| `lab/scripts/install_entry.py` | `install`: проверка private state, рендер ssh/Caddy конфигурации, установка юнитов |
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

Конфигурация входа `/var/lib/neral-lab/entry/larch-01/entry.json` (0600, ровно эти четыре поля —
остальные пути выводятся из них, чтобы юниты и конфигурация не разошлись):

~~~json
{
  "assignment_id": "larch-01",
  "entry_port": 8443,
  "assignment_state": "/var/lib/neral-lab/a3/larch-01.json",
  "ssh_key": "/var/lib/neral-lab/ssh/larch-01",
  "known_hosts": "/var/lib/neral-lab/ssh/known_hosts"
}
~~~

`assignment_state` и `ssh_key`/`known_hosts` — те же, что у автодеплоя (`lab/deploy/README.md`);
`known_hosts` обязан содержать закреплённый host key этой ВМ, иначе установка отказывает до рендера.
Порт — только из диапазона `8443–8452`; порт туннеля на loopback = порт входа + 10000 (`18443`),
поэтому две ВМ на одном порту входа не столкнутся и наружу второй порт не открывается.

Сертификат TLS тестового этапа (ADR-032) создаёт оператор на `lab_ctl`; ключ остаётся 0600 `lab`, в
чат и логи не попадает:

~~~bash
sudo -u lab openssl req -x509 -newkey rsa:2048 -sha256 -days 30 -nodes \
  -subj "/CN=lab-candidate-entry" \
  -keyout /var/lib/neral-lab/entry/larch-01/tls/key.pem \
  -out /var/lib/neral-lab/entry/larch-01/tls/cert.pem
sudo chmod 0600 /var/lib/neral-lab/entry/larch-01/tls/key.pem
~~~

Установка и запуск (на `lab_ctl`, от root; из checkout платформы):

~~~bash
sudo python3 -I lab/scripts/install_entry.py install \
  --config /var/lib/neral-lab/entry/larch-01/entry.json
# stdout: entry_url, отпечаток сертификата, пути; ключи/пароли не печатаются
sudo python3 -I lab/scripts/install_entry.py install \
  --config /var/lib/neral-lab/entry/larch-01/entry.json --start
systemctl status neral-lab-tunnel@larch-01.service neral-lab-entry@larch-01.service
journalctl -u neral-lab-tunnel@larch-01 -u neral-lab-entry@larch-01 -n 50
ss -ltnp | grep -E ':(8443|18443)\b'    # 8443 — все интерфейсы, 18443 — только 127.0.0.1
~~~

Отпечаток сертификата (`sha256:…` в stdout установки) — открытое значение: его можно сверить при
первом открытии страницы. Браузер покажет предупреждение самоподписанного сертификата — это
ожидаемое состояние тестового этапа (ADR-032), а не обход.

Адрес ВМ в `assignment_state` фиксированный на время прогона. После прерывания/смены адреса ВМ
нужен обновлённый адрес (живой refresh A3 — следующий блок) и повторная установка входа: туннель
перечитывает `ssh_config` при перезапуске юнита.

## Живая приёмка (рецепт; в блоке 2c не выполнялся)

Допуск на живой прогон (облако, TTL, бюджет) даёт ведущий отдельно. Сценарий — команды поверх
готового стенда A2, без нового оркестратора. Ничего из этого блока не заявляется проверенным:
Caddy входа, туннель, TLS, браузер и CH вживую не запускались.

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
4. **Вход.** `install_entry.py install … --start`; с машины владельца:
   `curl -sS -o /dev/null -w '%{http_code}\n' https://<адрес>:8443/` → **401** (страница под
   паролем); `curl -sS -o /dev/null -w '%{http_code}\n' -u <пользователь страницы> https://<адрес>:8443/`
   → **200** (curl спрашивает пароль интерактивно, в argv его нет).
5. **ClickHouse.** Через вход `https://<адрес>:8443/clickhouse/play` открывается (200 после
   basic-auth); `SELECT count() FROM larch_valley.fact_sale` и список таблиц проверяются штатным
   способом из `lab/runtime/README.md` («Доступ к ClickHouse через прокси», пароль из state, только
   в заголовках). Кандидат делает то же в Play по инструкции страницы.
6. **Airflow.** `https://<адрес>:8443/airflow/` → форма входа Airflow, вход реквизитами кандидата.
   Проверять именно `/airflow/`: на `/airflow/login` Airflow ВМ отвечает абсолютным `308` со схемой
   `http` (redirect trailing slash строит Werkzeug из Host/схемы запроса), поэтому через HTTPS-вход
   можно получить `http://…:8443` в `Location`. Если форма не достигается, это дефект входа,
   который исправляется (ProxyFix в env Airflow или гостевой TLS C1), а не ручным обходом.
7. **BI.** Одноразовая ВМ без привилегированных учётных данных, существующий chrome/CDP
   (`e2e/lib/chrome.py`): `https://<адрес>:8443/bi/` показывает нейтральный marker стартера.
8. **Кандидат.** `git clone https://<gitea>/assignments/larch-01`, правка видимого marker в
   `bi/frontend/src`, `git push origin main` — реквизитами кандидата со страницы.
9. **Автодеплой.** Таймер включён (`neral-lab-poll@larch-01.timer`), `journalctl -u
   neral-lab-poll@larch-01` показывает цикл; commit status в Gitea `pending` → `success`; страница
   показывает `deployed_sha` = pushed SHA; в браузере новый marker. Отказ деплоя — `failure`, не
   `success`.
10. **Уборка.** Только свои временные ресурсы: остановить оба юнита входа и таймер
    (`systemctl disable --now …`), удалить временный браузерный стенд; ВМ задания удаляется по
    расписанию платформы, не вручную «на всякий случай».

## Границы

- Не проверено этим блоком вживую: Caddy входа в контейнере, SSH-туннель, самоподписанный TLS,
  браузер, ClickHouse/Airflow/BI через вход — это шаг 4–9 живого прогона.
- Локально проверяется `lab/scripts/test_install_entry.py`: рендер ssh/Caddy конфигурации на
  синтетическом private state (loopback-only forward, pin host key, отсутствие agent forwarding),
  порты из диапазона `8443–8452`, отказ на незакреплённый host key/неприватный TLS-ключ, установка
  юнитов с фиксированными путями и закреплённым тегом Caddy.
- Не входит: живой refresh A3/адреса, reaper, оценка решения, production TLS/DNS (C1, ADR-032).
