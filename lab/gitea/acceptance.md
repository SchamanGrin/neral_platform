# C2 Gitea — отчёты облачной приёмки (A2)

Отчёты блоков живой приёмки на A2. Без адресов, id ресурсов и значений inventory: сырые доказательства — только в
защищённом state вне git. Незавершённые критерии C2 не засчитываются (см. `lab/gitea/README.md`, «Блок 4»).

## Блок 5 — read-only диагностика `ready` timeout (без create)

**Начало/конец:** 2026-12-04 11:39Z–11:45Z. Base `50c4942`, ветка `feature/c2-gitea`. Мутаций в облаке, SSH, create,
reap, Docker, установок — **0**. Только `GET` к API A2 проекта теста и локальное чтение кода/логов.

### Что доказано (read-only API + код + логи стенда)

| № | Факт | Источник |
| --- | --- | --- |
| 1 | `cmd_wait` выбирает адрес `public_ip` из `GET /servers/{id}`; у работающей `lab-ctl` этот же `public_ip` совпадает с `external-ips[0].ip` (primary) и `interfaces[0].floating_ip`, `fixed_ip` = `private_ip`. То есть `public_ip` — floating IP с DNAT на приватный адрес, выбор управляющего endpoint в стенде корректен. | `a2.py cmd_wait`, API `lab-ctl` |
| 2 | Сеть/роутер/NAT функциональны: `e2e-net` `router_attached=true`, роутер тенанта `default`, `ACTIVE`, включает обе сети проекта; `lab-ctl` стоит **в той же `e2e-net`** и доступна по SSH (по паспорту). | API `networks`, `routers`, `interfaces` |
| 3 | Образ `Ubuntu 24.04` (тот же `image_id`, что у `lab-ctl`), пользователь `e2e` (тот же), ключ `neral-e2e-test-vm` в кабинете — **fingerprints совпадают** с закрытым `VM_KEY_FILE` из inventory (`ssh-keygen -y`, сравнение в процессе, значения не выводились). | API `images`, `ssh-keys`, локально |
| 4 | SG `e2e-ssh`: ровно одно правило `ingress tcp 22 0.0.0.0/0`, без egress. Но по OpenAPI A2 `security_group_ids` — «Группа `default` ставится всегда», а `default` (видна в `firewall` lab-ctl) содержит `egress any` IPv4/IPv6 + ingress `remote_group`. **Гипотеза «нет egress» снята.** | OpenAPI `ServerCreateRequest`, API `firewall` lab-ctl |
| 5 | Отличие lab-ctl от ВМ стенда: lab-ctl имеет две SG (`default` + своя с egress any). У ВМ стенда `e2e-ssh` без egress-правил — с учётом п.4 это не блокер, но **проверить на живой ВМ** `GET /servers/{id}/firewall` (какие SG реально на порту). | API |
| 6 | Тайминг обеих попыток: `active/installing` → `active/on` за секунды после create, затем 600 с SSH не открылся. `up.log`/`up2.log` не содержат stderr ssh (`LogLevel=ERROR`, вывод в `/dev/null`) — **тип отказа (TCP timeout / refused / banner / auth) не зафиксирован**, различить нельзя. | `/tmp/c2b4/up*.log`, `stand.sh ready` |
| 7 | `ConnectionAttempts=6 × ConnectTimeout=10` под обёрткой `timeout 15 ssh` — за 15 с выполняется 1–2 попытки из 6; на результат за 600 с не влияет, но ssh обрывается таймаутом обёртки, а не своим кодом — класс ошибки в `ready` не различим. | `stand.sh ssh_init`/`ready` |

**Вывод:** причина `ready` timeout **не доказана** без живой ВМ. Сеть, образ, ключ, пользователь, endpoint совпадают
с работающей `lab-ctl` — **ошибок выбора параметров не найдено, но поведение сети/образа на неудачных ВМ этим не
проверено и причиной не исключено**. Остаются непроверяемые без ВМ: (а) SG на порту ВМ в момент `active/on`
(`e2e-ssh` применяется не сразу / `default` не прикреплена), (б) guest readiness — `sshd` под cloud-init на Ubuntu 24.04
после `active/on`, (в) floating IP привязан в API раньше, чем DNAT активен. Приоритетная гипотеза — (б)/(в), но это
**гипотеза**, не root cause.

### Сверка остатков двух попыток по IDs

IDs обеих ВМ (`e2e-c2-gitea-s-20261204-111626`, `…-112700`) **локально не сохранены**: `STATE` — `mktemp -d`, удаляется
`cleanup()`/`trap … EXIT` стенда; в `e2e/runs/c2-gitea/*` — только `stand.log`/`shas` без id. API A2 **не имеет**
endpoint'а истории/аудита/удалённых ВМ (`/servers/history` → 500, остальные — 404 по списку OpenAPI); `GET /servers`
не возвращает `deleted`. **Прямая проверка по ID невозможна — названо явно.**

Косвенная сверка (сильнее счётчиков квоты): `GET /servers` — 2 ВМ (`lab-ctl`, `neral-exp-e14-cold`), по именам обеих
попыток — нет; `GET /volumes` — 2, обе `in-use`, `server_id` указывает на существующие ВМ, `created_at` 2026-12-03
(до попыток); detached/`server_id=null` томов — 0; `floating_ips used` — 0. **Остатки: 0** (в пределах видимости API).

### Стоимость

Тариф `m1.2small`: `GET /servers.billing` lab-ctl — `total 5,38 ₽/ч` (tariff 0 + disk 0,98 + ip 0,56 + cpu 1,8 + ram 2,04,
НДС 22 % включён), каталожная цена периода — 50 ₽. Длительность по `stand.log`: 11:16:31→11:26:32 (601 с) и
11:27:03→11:37:08 (605 с) плюс build; оценка **≈1,8 ₽** за обе попытки — оценка по тарифу, **не фактические списания**
(endpoint'а биллинга в API нет). Блок 5 — 0 ₽.

### Следующий минимальный эксперимент (по решению ведущего/владельца; выполнен — блок 6 ниже)

Один create тем же телом, но `ready` с диагностикой вместо `/dev/null`: `ssh -vvv -o ConnectTimeout=10` с записью
`stderr` в `STATE/ssh.log` (маскируемый), `GET /servers/{id}/firewall` и `/external-ips` сразу после `active/on`,
`GET /servers/{id}/console-log` (endpoint подтверждён OpenAPI, код 200 на lab-ctl) через 60/180 с — отличает
«sshd не поднялся» (cloud-init) от «DNAT/SG» (TCP RST/timeout). Без изменения SG. Стоимость ≈0,9 ₽ за 10 мин.

### Ограничения блока 5

- Публичные docs A2 из этой среды недоступны (curl без ответа); использована выгрузка OpenAPI в защищённом каталоге.
- Консоль/log живой ВМ не читались — ВМ удалены; на lab-ctl не читались (чужая ВМ, только код ответа).
- «SG на порту ВМ в момент active/on» и готовность гостя — признаки недоступны без живой ВМ.

## Блок 6 — одна диагностическая временная ВМ: SSH не открылся, отказ до SSH-banner

**Начало/конец:** 2026-12-04 11:48Z (сверка до create)–12:06Z (финальная API-сверка). Base `2756003`, ветка `feature/c2-gitea`.
Один create штатным `a2.py cmd_create` (`m1.2small`, ttl 20 мин, без изменений SG/DNS/ключей), один bounded сценарий вне git
(защищённый каталог `0700/0600`, лог и сырые доказательства там же), `finally` — штатный `delete_server`. Установок,
Gitea, lab-ctl, общего `reap`, записи в консоль — 0. Второй create не выполнялся.

### Подтверждено

| № | Факт | Источник |
| --- | --- | --- |
| 1 | До create: в проекте 2 ВМ (`lab-ctl`, `neral-exp-e14-cold`), `e2e-*` 0, безымянных 0, томов 2 (оба `in-use` у существующих ВМ), detached 0, `floating_ips used` 0; тариф/образ/ключ/сеть+`e2e-ssh` находятся штатными `find_*`. | API read-only |
| 2 | Create — однозначный ответ, id сохранён сразу, `active/installing` → `active/on` за 21 с, адрес получен тем же путём, что `cmd_wait` (`public_ip`). | state, `diag.log` |
| 3 | Сеть `e2e-net` совпадает с ожидаемой; на порту ровно `default` (egress any) + `e2e-ssh` (ingress tcp 22 от всех); интерфейс `ACTIVE`, `floating_ip` = `public_ip`, `fixed_ip` = `private_ip`; `external-ips` — один primary. ОС `Ubuntu 24.04`. Гипотезы блока 5 (а) «SG не на порту» и (в) «floating не привязан» — **не подтвердились**. | `firewall.json`, `interfaces.json`, `external_ips.json` |
| 4 | 16 SSH-probe за 600 с (`ConnectionAttempts=1`, `ConnectTimeout=10`, обёртка 15 с, `-vvv` в защищённый файл): **все 16 — `Connection established`** (TCP-хендшейк к порту 22 проходит), **0 — получен remote banner**, 0 — до auth: 1 × `kex_exchange_identification: Connection closed by remote host`, 15 × `Connection timed out during banner exchange`. Класс отказа — **после TCP-connect, до SSH-banner**, не refused/timeout-соединения и не auth. | `ssh_01..16.stderr`, `ssh_classes.json` |
| 5 | Console-log (через 60 и 180 с, одинаков): `ens3 Up` с адресом и маршрутом по DHCP, host keys сгенерированы, `ssh.service` started, `cloud-init.target` достигнут, `A2CLOUD_PROVISION_DONE`, `login:`. В `authorized_keys` пользователя `e2e` ровно один ключ `ssh-ed25519` с комментарием `neral-e2e-test-vm`, fingerprint (SHA256-hex) **совпадает** с локальным `VM_KEY_FILE` и ключом кабинета. Гипотеза (б) «guest не готов / sshd не поднялся / ключ не тот» — **не подтвердилась**. | `console_60.txt`, `console_180.txt`, сверка в процессе |
| 6 | Внутри гостя (по console) исходящая сеть работает: `cloud-init` в финальной стадии качал и устанавливал пакеты с `mirror.yandex.ru` (apt), т.е. egress + NAT в рабочем состоянии на момент `ssh.service started`. | console-log |
| 7 | Удаление: внешний адрес освобождён, ВМ удалена, `server(id)` → отсутствует; boot-том в первый опрос после delete ещё значился `in-use` с `server_id` удалённой ВМ — через ~80 с исчез сам (асинхронное удаление). Финальная сверка по ID через 3 мин: ВМ нет, известных томов нет, `e2e-*` 0, томов 2 (прежние), `floating_ips used` 0. **Остатки: 0.** | `cleanup_check.json`, API |

**Причина по-прежнему не доказана.** Доказано, где отказ **не находится**: не выбор сети/образа/ключа, не SG на порту (по API), не guest readiness/sshd/authorized_keys (по console), не отсутствие egress. Отказ локализован в участке **между завершением TCP-хендшейка на публичный адрес:22 и получением SSH-banner от гостя**. Класс «TCP connect проходит, banner не приходит/соединение закрывается» согласуется с (г) floating IP/DNAT: SYN-ACK выдаёт NAT-слой раньше гостя, а поток до `sshd` не доходит — но это **гипотеза**: трафик до `sshd` в госте не проверялся (tcpdump/журнал sshd внутри ВМ не читались — SSH не открылся, запись в консоль запрещена). Отличить «SYN-ACK от NAT-слоя» от «SYN-ACK от гостя» по внешним признакам нельзя. Это третья попытка без root cause — **четвёртый create не выполнять**, вопрос ведущему/владельцу.

### Стоимость

ВМ существовала 11:49:33Z–≈12:00:35Z ≈ 11 мин по тарифу 5,38 ₽/ч → **≈1,0 ₽** (оценка, не списания). Сумма задачи ≈2,8 ₽ из 1000.

### Ограничения блока 6

- `GET /servers/{id}` не отдаёт `network_ids`/`security_group_ids`/`ssh_key_ids`/`image_id` — сверка сделана по `firewall`/`interfaces` (фактическое состояние порта), а не по телу запроса create.
- Console-log — последние 500 строк; journal sshd внутри гостя не читался. Автоклассификатор SSH в сценарии по строке таймача ставил «TCP timeout» — вручную исправлено на «banner-timeout» по `Connection established`; `ssh_classes.json` содержит исходные (неточные) метки.
- ID/адрес/сырые логи — в защищённом каталоге вне git, для независимой проверки ведущим (файлы не удалялись).

## Блок 7 — SSH к временной VM открыт (исправление IP владельца подтверждено), прогон не начат: дефект оснастки

**Начало/конец:** 2026-12-04 19:30Z (preflight)–19:37Z (финальная API-сверка). Base `e7eb28a`, ветка `feature/c2-gitea`.
Один create штатным `a2.py create` (`m1.2small`, ttl 30 мин), один bounded-сценарий вне git, `finally` — штатный `delete`, API-сверка.
Второй create не выполнялся (запрещён заданием; supervisor подтвердил). Установок, Gitea, pytest, SG/DNS/ключей — 0.

### Подтверждено

| № | Факт | Источник |
| --- | --- | --- |
| 1 | Preflight: в проекте 2 ВМ (`lab-ctl`, `neral-exp-e14-cold`), `e2e-*` 0, безымянных 0, `c2-manual-diag` нет, томов 2 (обе `in-use`), detached 0, `floating_ips used` 0; тариф/образ/ключ/сеть находятся штатными `find_*`. | API read-only, `pre_ids.txt` |
| 2 | Create: однозначный ответ, id сохранён сразу, `active/installing` → `active/on` за 21 с. | state, `create.log`, `wait.log` |
| 3 | **SSH открыт:** probe 1 (через 13 с после `active/on`) — нет, probe 2 (через ~25 с) — `ssh-ok` (ключ стенда, accept-new). Сообщение владельца об исправлении IP **подтверждено фактически**; для сравнения в блоках 4/6 за 600 с banner не получен ни разу. | `ssh_probe.txt`, `orch.log` |
| 4 | Remote-сценарий завершился rc 10 на первом шаге: `stage: command not found` (в защищённом сценарии при правке было удалено определение `stage()`), затем `apt update failed` (вывод apt не сохранялся — **причина apt не диагностирована**, за проблему сети/образа не выдаётся). До pytest/setup/API/backup не дошло. | `remote.out`, `ssh.err` |
| 5 | Cleanup: внешний адрес освобождён, ВМ удалена (`delete ok` через 2 с). Сверка по ID сразу после: ВМ нет, `e2e-*` 0, floating 0; boot-том в первый опрос ещё значился за удалённой ВМ — через ~60 с исчез (асинхронно, как в блоке 6), томов 2 (прежние), detached 0. **Остатки: 0.** | `delete.log`, `post_check.txt`, повторный `postcheck.py` |

### Вероятная причина `apt update failed` (гипотеза, подтверждаемая кодом стенда)

`stand.sh ready` перед работой ждёт `cloud-init status --wait` и освобождения `dpkg`/`apt` locks (`stand.sh`, блок `ready`): SSH на образе
открывается **раньше** завершения cloud-init (по console-log блока 6 `ssh.service` стартует до финальной стадии cloud-init, которая ставит
пакеты). Сценарий блока 7 вызвал `apt-get update` через ~10 с после `ssh-ok`, без ожидания cloud-init/locks. В исправленном сценарий
добавлено `cloud-init status --wait` (bounded) + ожидание locks до 180 с, хвост вывода apt — в лог. Это **не доказано** на живой ВМ.

### Стоимость

ВМ существовала 19:33:22Z–19:34:15Z ≈ 53 с по тарифу 5,38 ₽/ч → **≈0,1 ₽** (оценка, не списания). Сумма задачи ≈2,9 ₽ из 1000.

### Защищённые доказательства (вне git, 0700/0600)

`~/.local/state/neral/c2-b7/`: `state/{id.copy,name,ip,mask,pre_ids.txt,post_check.txt}`, `orch.log`, `create.log`, `wait.log`,
`delete.log`, `ssh.err`, `ssh_probe.txt`, `remote.out`, `orch.out`; исправленный bounded-сценарий — `remote.sh` (sha256 `b451bc25…`),
оркестратор — `orch.sh` (sha256 `cf9a82f7…`), `bash -n` чистый; dry-run определений `mask`/`stage` локально без сети — OK.
Прогон удалённой части на живой ВМ — **не проверен**.

### Ограничения блока 7

- `apt update failed` без вывода — причина не диагностирована; гипотеза cloud-init/lock не подтверждена.
- pytest fake A2, unittest, `setup.sh`, bootstrap, TLS, API, backup/restore — **не проверены**; критерии #12 не засчитаны.
- IDs/адрес сырые — только в защищённом state; orch-лог маскирован не был (имя ВМ не секретно, IP в файле не печатался: вывод orch в файл 0600).

Следующий шаг — новый блок ведущего после независимого разбора оснастки: тот же исправленный `remote.sh` (cloud-init/lock wait), один create.

## Блок 8 — подготовка минимальной живой приёмки (локально, без облака): исправлены 2 дефекта оснастки, dry-прогон remote.sh

**Начало/конец:** 2026-12-05 20:00Z–20:30Z (круг ревью — 20:26Z–20:45Z). Base `240cb46` → `25f0d33` → круг ревью, ветка `feature/c2-gitea`. Облачных запросов, SSH, Docker, скачиваний — **0**;
новых ресурсов — 0; стоимость **0 ₽**. Решение ведущего: следующий живой блок идёт **ручными воспроизводимыми командами**
через штатные `a2.py create/wait/delete` + ssh/scp; `acceptance-run/run.py` и его fake-тесты **не используются и не правятся**
(остались untracked, как были). Здесь изменены только `acceptance-run/remote.sh` (untracked → добавлен в git) и два доказанных дефекта.

### Что найдено dry-прогоном (локально, на фейках docker/curl/apt/cloud-init, без сети)

`remote.sh` запускается целиком воспроизводимым `acceptance-run/remote_dry.sh` (ревью п.4; коммитится): он сам строит временный
каталог (вне git, удаляется), копирует настоящее `remote.sh` с подменой **только путей** `/opt/gitea`, `/home/e2e/c2`, `/etc/*` на этот
каталог и пропуском venv/pip/pytest_a2 — им нужна сеть; фейки `docker`/`curl`/`apt-get`/`apt-cache`/`apt-mark`/`dpkg`/`systemctl`/
`cloud-init`/`fuser`/`pip` — в `PATH`. Внутри — **настоящие** `setup.sh`, `admin-creds.sh`, unittest `test_gitea_api.py` (87) и
`test_setup_backup_restore.py` (34), настоящий `openssl` (сертификат реально выпускался на TEST-NET-3 `203.0.113.9`).
Каждый сценарий проверяет итоговый rc, число `admin user create`, отсутствие пароля/токена/GITEA_HOST в `.out` и stdout, отсутствие
остатков `*.raw`. Полный прогон ≈100 с (сценарий `hang_ps` ждёт свои 60 с).

| № | Дефект | Где | Последствие на живой ВМ | Исправление |
| --- | --- | --- | --- | --- |
| 1 | Маскирование применяется к **сохранённому** `.out`, а проверка `grep -F "$GITEA_HOST" cert_san.out` ищет реальный адрес в уже замаскированном файле | `acceptance-run/remote.sh` (`run`, `cert_san`) | Happy path **всегда** `FAIL cert: SAN без GITEA_HOST` (rc 21) при рабочем TLS | `run` держит немаскированный вывод в переменной `RAW_OUT` (в файл — только маскированный, `.raw` удаляется); проверки SAN/версии/docker ps — по `RAW_OUT` (`raw_has`) |
| 2 | `admin-creds.sh status` без `.admin-create.intent` возвращал **rc 1**: последняя строка ветки `[[ -e intent ]] && echo …` под `set -e` даёт статус `[[ ]]` | `lab/gitea/admin-creds.sh` | `remote.sh` останавливается на `creds_status1` с rc 22 при полностью рабочей установке | явный `exit 0` в ветке `status` (это отчёт, не проверка); регрессия `test_admin_creds_status_is_zero_with_and_without_intent_and_files` (красная на старом коде) |

Оба дефекта — «ложный отказ», а не «ложный успех»: ошибка не превращалась в успех. Но без исправления живой прогон не дошёл бы
до `done`. Продуктовый код `setup.sh`/`backup.sh`/`restore.sh`/`rehost.sh` **не менялся**.

### Матрица dry-прогона после исправлений (12 сценариев, все rc совпали с ожидаемыми; повтор — `bash lab/gitea/acceptance-run/remote_dry.sh` (≈100 с), rc 0 = расхождений 0; `bash … remote_dry.sh happy budget` — подмножество)

| Сценарий (`remote_dry.sh <имя>`) | rc | Последняя строка | `admin user create` |
| --- | --- | --- | --- |
| `happy` (setup → TLS → forget → setup₂ → admin list) | **0** | `stage: done rc=0 … израсходовано Ns из бюджета` | **1** (setup₂ — только read-only сверка) |
| `apt_update` (rc 100) | 10 | `FAIL apt_update: rc=100` | 0 |
| `apt_install` (rc 100) | 10 | `FAIL apt_venv: rc=100` | 0 |
| `cloud_init_hang` (бюджет 4 с, cloud-init завис) | 10 | `FAIL cloud-init не завершён за 4s` | 0 |
| `compose_up` (`docker compose up` отказ) | 20 | `FAIL setup1: rc=1` | 0 |
| `bootstrap` (`admin user create` отказ) | 20 | `FAIL setup1: rc=1`; `.admin-create.intent` сохранён | 1 (повтор запрещён до сверки) |
| `health_tls` (`--cacert`, curl 60) | 21 | `FAIL health_tls: rc=60` | 1 |
| `version` (не 28.4.0) | 21 | `FAIL version: не 28.4.0` | 1 |
| `admin_two` (2 администратора) | 22 | `FAIL admin_list: администраторов 2, ожидался 1` | 1 |
| `hang_ps` (стадия зависла, свои 60 с) | 21 | `FAIL docker_ps: превышен deadline 60s` | 1 |
| `budget` (бюджет 6 с, стадия зависла — обрезана остатком) | 21 | `FAIL docker_ps: превышен deadline 2s` | 1 |
| `sigterm` (SIGTERM скрипту во время стадии с открытым `.raw`) | **143** | `FAIL: remote.sh прерван сигналом TERM; *.raw удалены` — завершение < 2 с, `.raw` удалены немедленно, группа стадии убита | 0 |

Во всех сценариях: `.raw`-файлов не остаётся (0), в сохранённых `.out` и stdout нет ни синтетического пароля/токена, ни `GITEA_HOST`
(маскируются в `[host]`). Секреты в argv отсутствуют по построению (setup.sh читает только окружение; admin user create — `--random-password`).

### Точные команды следующего живого блока (по отдельному допуску ведущего/владельца)

Значения окружения — только из inventory (`A2_TEST_INVENTORY` → `KEYS_DIR`, `VM_KEY_FILE`); в тексте и логах — символические имена.
Run dir — новый каталог **вне git** с правами 0700; один create, без retry. Имя ВМ — с префиксом `e2e-c2-gitea-`: его покрывают
шаблон `e2e-<задача>-<время>` стенда (`a2.py task_vms`, `stand.sh find`) и уборщик `a2.py reap` (старше `ttl`/без пульса дольше `idle`),
а `postcheck.py` ищет остаток ВМ задачи по тому же префиксу `e2e-c2-gitea-`. **Удаление не автономно:** `a2.py create` только пишет
`ttl`/`idle` в комментарий ВМ; в ручном пути нет своего guardian/таймера — ВМ удаляется шагом 11 по сохранённому `state/id`, а при потере
оператора — только когда кто-то запустит `a2.py reap` (его вызывает начало `stand.sh run`/`up`) или владелец удалит по `vm_id` из отчёта
остатков (ранее принято владельцем; отдельный guardian не строится). `devops/servers/gitea/inventory.env` в рабочей среде **нет** — только
`.example`; для временной ВМ логин администратора не секрет, задаётся явной переменной `ADMIN_USER`; для постоянной ВМ значение — у владельца.

```bash
cd <корень монорепо>/wt/c2-gitea && git status --porcelain        # 0. дерево чистое (иначе стоп)
RUN=$(mktemp -d -p ~/.local/state/neral c2-b8-XXXXXXXX); chmod 700 "$RUN"; mkdir -m 700 "$RUN/state" "$RUN/logs"
export A2_TEST_INVENTORY=<servers/a2-test/inventory.env>            # 1. только путь; значения не печатать
ADMIN_USER="${GITEA_ADMIN_USER:-neral-admin}"                       #    логин администратора Gitea (не секрет) — на временной ВМ; для постоянной значение у владельца
KEY=$(sed -n 's/^KEYS_DIR=//p' "$A2_TEST_INVENTORY")/$(sed -n 's/^VM_KEY_FILE=//p' "$A2_TEST_INVENTORY")
A2="python3 -I e2e/stand/a2/a2.py"
# 2. precheck (read-only, ДО create): дерево чистое (шаг 0), e2e-*/безымянных ВМ нет, floating quota до create — в run dir
git rev-parse HEAD >"$RUN/sha"; $A2 status >"$RUN/pre_status.txt"; grep -qE '^(e2e-|\(без имени\))' "$RUN/pre_status.txt" && { echo "STOP: в проекте есть e2e-*/безымянная ВМ"; exit 4; }
python3 -I -c 'import sys; from pathlib import Path; sys.path.insert(0, "e2e/stand/a2"); import a2; Path(sys.argv[1]).joinpath("pre_floating_used").write_text(f"{a2.A2().floating_used()}\n")' "$RUN"
VM="e2e-c2-gitea-accept-$(date -u +%Y%m%d-%H%M%S)"; echo "$VM" >"$RUN/vm_name"   # 3. префикс e2e-c2-gitea-: шаблон стенда/reap и postcheck
timeout 120 $A2 create "$RUN/state" "$VM" 30 m1.2small 30            #    ОДИН create (ttl 30 мин); при отсутствии ответа STOP без повтора
cp "$RUN/state/id" "$RUN/vm_id"                                     # 4. id — сразу
timeout 600 $A2 wait "$RUN/state" 600                               # 5. active/on + адрес → state/ip, state/mask
IP=$(cat "$RUN/state/ip")                                           # 6. входящий адрес (из API, не ipify)
SSH="-i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -o ConnectionAttempts=1 -o UserKnownHostsFile=$RUN/known_hosts -o GlobalKnownHostsFile=$RUN/known_hosts -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o LogLevel=ERROR"
# 7. read-only, после wait: СНАЧАЛА известные ID тома/адреса ЭТОЙ ВМ (нужны для postcheck и адресного cleanup), ЗАТЕМ quota — только диагностика
python3 -I - "$RUN" <<'PY'
import sys; from pathlib import Path
sys.path.insert(0, "lab/gitea/acceptance-run"); sys.path.insert(0, "e2e/stand/a2")
import a2, postcheck
run_dir = Path(sys.argv[1]); api = a2.A2(); sid = (run_dir / "vm_id").read_text().strip()
if api.server(sid):                                   # ВМ найдена — ID сохранены до любой проверки quota
    (run_dir / "volume_ids").write_text("\n".join(postcheck.volume_ids_of(api, sid)) + "\n")
    (run_dir / "external_ip_ids").write_text("\n".join(postcheck.external_ip_ids_of(api, sid)) + "\n")
    print("ids saved:", {k: len(postcheck.ids(run_dir / k)) for k in ("vm_id", "volume_ids", "external_ip_ids")})
else:
    print("ВНИМАНИЕ: ВМ из vm_id не найдена в API — volume_ids/external_ip_ids не сохранены; postcheck будет неполным, delete — по state/id")
pre = int((run_dir / "pre_floating_used").read_text().strip()); now = api.floating_used()
note = "OK" if now == pre + 1 else "РАСХОЖДЕНИЕ: ожидалось pre+1"
(run_dir / "floating_check.txt").write_text(f"pre={pre} after_wait={now} {note}\n")   # baseline — pre_floating_used из шага 2 (до create)
print(f"floating_ips used: до create {pre}, после wait {now} — {note}")
PY
git archive --format=tar.gz --prefix=tree/ HEAD lab e2e >"$RUN/tree.tgz"   # 8. дерево целиком (lab + e2e)
timeout 120 ssh $SSH "e2e@$IP" 'mkdir -p ~/c2'                       # 9. доставка: host и admin_user — файлами через stdin, не в argv
timeout 120 scp -q -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o UserKnownHostsFile="$RUN/known_hosts" -o StrictHostKeyChecking=accept-new \
  "$RUN/tree.tgz" lab/gitea/acceptance-run/remote.sh "e2e@$IP:~/c2/"
timeout 60 ssh $SSH "e2e@$IP" 'cat > ~/c2/host && chmod 600 ~/c2/host' <<<"$IP"
timeout 60 ssh $SSH "e2e@$IP" 'cat > ~/c2/admin_user && chmod 644 ~/c2/admin_user' <<<"$ADMIN_USER"   # из переменной шага 1, не из argv
timeout 1400 ssh $SSH "e2e@$IP" 'tar xzf ~/c2/tree.tgz -C ~/c2 && sudo -n bash ~/c2/remote.sh /home/e2e/c2/tree' 2>&1 \
  | sed -E "s/\b${IP//./\\.}\b/[host]/g" | tee "$RUN/remote.out"; echo "remote rc=${PIPESTATUS[0]}" >"$RUN/remote.rc"   # 10. rc ДО cleanup; 1400 > бюджета 1200 внутри remote.sh
```

Шаг 10 — весь ближайший блок: cloud-init/dpkg wait → apt → unittest → `setup.sh` по абсолютному пути (lib.sh через `BASH_SOURCE`) →
версия 28.4.0 → health `127.0.0.1:3000` → TLS `--cacert` + SAN → `docker ps` → `admin-creds.sh status/forget --yes/status` → повторный
`setup.sh` без второго admin → `admin user list --admin` ровно 1 (имя — из `~/c2/admin_user`, т.е. `$ADMIN_USER` шага 1; в
`remote.sh` захардкоженного `neral-admin` больше нет). Диагностика стадий — `/home/e2e/c2/*.out` на ВМ (маскированные); при отказе
**до** cleanup забрать (≤ 2–3 мин): `timeout 180 scp -q -i "$KEY" -o UserKnownHostsFile="$RUN/known_hosts" -o StrictHostKeyChecking=accept-new "e2e@$IP:~/c2/*.out" "$RUN/logs/"`.

**Согласование времени (ревью п.2).** `ttl 30` в create — только комментарий ВМ для уборщика, **не таймер** (см. выше). Реальный предел
времени живого блока ведущий задаёт отдельно; в него входят и шаги до remote: create ≤ 120 с + wait ≤ 600 с + доставка ≤ ~6 мин (шаги 8–9),
т.е. до начала remote может уйти до ~18 мин worst-case (по блокам 6/7 wait ≈ 21–30 с, реально ≈ 1–2 мин). Внутри `remote.sh` — один общий
бюджет `REMOTE_DEADLINE_S` (по умолчанию 1200 с = 20 мин): таймаут каждой стадии = min(заявленный, остаток бюджета), поэтому сумма стадий не
может превысить 20 мин даже при отказе на каждой (подтверждено сценариями `budget`, `cloud_init_hang`, `sigterm` в dry-матрице). Worst-case
«wait 600 с + remote 1200 с» = 30 мин — весь `ttl`, поэтому для реального запуска ведущий либо уменьшает `wait` (например, до 300 с) и/или
`REMOTE_DEADLINE_S`, либо ставит больший `ttl`; cleanup должен начаться не позднее конца назначенного предела минус запас на `delete`
(внутри `a2.py` — до 180 с повторы 409/422 + до 600 с ожидания исчезновения) и `postcheck` (deadline 300 с); шаг 11 запускается **сразу**
после шага 10 (по блокам 6/7 delete + сверка ≈ 1–3 мин). Внешний `timeout 1400` на ssh (шаг 10) больше внутреннего бюджета 1200, чтобы внутренний deadline срабатывал первым и скрипт сам
доходил до trap EXIT (удаление `*.raw`). При внешнем SIGTERM стадия запущена в фоне в своей группе, `wait` прерывается сигналом, `on_signal` убивает группу стадии и удаляет `*.raw` немедленно (проверено: rc 143 за < 2 с; в первой версии круга bash дочитывал текущую команду до её таймаута с открытым `.raw` — дефект найден и исправлен в этом же круге). SIGKILL — не ловится, поэтому внешний timeout ≤ бюджета запрещён.

```bash
# 11. cleanup — при любом исходе (finally), адресно по сохранённому id; затем API-сверка по сохранённым ID (шаг 7)
timeout 900 python3 -I e2e/stand/a2/a2.py delete "$RUN/state" 2>&1 | tee "$RUN/delete.log"; echo "delete rc=${PIPESTATUS[0]}"
timeout 360 python3 -I lab/gitea/acceptance-run/postcheck.py "$RUN" | tee "$RUN/post_check.json"; echo "postcheck rc=${PIPESTATUS[0]}"   # 0 — остатков нет, 1 — есть (список в json), 2 — ошибка API/run dir
```

`postcheck.py` сверяет по сохранённым ID (шаг 7): `vm_id`, `volume_ids`, `external_ip_ids`, `pre_floating_used` — ВМ нет, тома удалены
(асинхронно, до deadline), адрес не привязан ни к одной ВМ проекта, quota вернулась к уровню **до create** (`pre_floating_used` записан в шаге 2,
до create, вычитаний нет), ВМ с префиксом `e2e-c2-gitea-` в проекте нет (то же семейство имён, что и шаблон `e2e-<задача>-<время>` в `a2.py`).
Проверено локально на фейковом API (`a2.A2()` подменён): save-ids пишет ровно ID этой ВМ и отказывает до записи, если ВМ по `vm_id` не найдена;
postcheck после delete → rc 0, при остатках → rc 1 (bounded), на пустом run dir → rc 2 `vm_id: нужен ровно один сохранённый ID`.

**Ограничения:** (а) dry-прогон не проверяет реальный apt/Docker Hub/Gitea/Caddy — это и есть предмет живого блока; (б) стадии venv/pip/pytest_a2
в dry пропущены; (в) `remote.sh` по-прежнему рассчитан на `GITEA_HOST` = IPv4 (SAN `IP:`), DNS-имя не проверялось; (г) шаги 3–5 —
обычный `create`/`wait`, intent-файла нет: при потерянном ответе create — **STOP**, сверка через `status` с владельцем, без повтора;
(д) `pre_floating_used` фиксируется в шаге 2 **до** create (точный baseline); шаг 7 сначала сохраняет ID ВМ, затем только диагностирует
(`floating_check.txt`), что после `wait` quota = baseline + 1; расхождение не блокирует сохранение ID и cleanup. После delete `postcheck`
ждёт возвращения к baseline до deadline (rc 1, если не вернулась — остаток адреса или чужое изменение quota в проекте за время прогона).

### Круг ревью блока 8 (исправления по замечаниям ведущего)

| Пункт ревью | Что сделано | Доказательство |
| --- | --- | --- |
| 1. Шаг 10 (postcheck) не работал без ID | Добавлен шаг 7: read-only сохранение `volume_ids`/`external_ip_ids`/`pre_floating_used` по `vm_id` через `a2.A2()` + `postcheck.volume_ids_of/external_ip_ids_of` **до** delete; `postcheck.py` — фактическая сверка после delete (шаг 11) | Локально на фейковом `a2.A2()`: save-ids пишет ровно ID этой ВМ (fail-fast без записи, если ВМ не найдена); postcheck: после delete rc 0, при остатках rc 1 (bounded 3 с), пустой run dir rc 2 с явным сообщением |
| 2. Таймауты не согласованы | В `remote.sh` общий бюджет `REMOTE_DEADLINE_S` (default 1200): таймаут стадии = min(заявленный, остаток); таймаут cloud-init и ожидание locks ограничены остатком; `*.raw` удаляются сразу после стадии, при SIGTERM/INT/HUP — немедленно (стадия в фоновой группе, `on_signal`), при выходе — trap EXIT; внешний `timeout` ssh = 1400 > 1200; запас на cleanup и worst-case описаны | dry-сценарии `budget` (6 с: зависшая стадия обрезана остатком 2 с → rc 21), `cloud_init_hang` (4 с → rc 10), `hang_ps`, `sigterm` (rc 143 за < 2 с, `.raw` удалены); во всех 12 сценариях `.raw` = 0 |
| 3. Захардкоженный `neral-admin` | `remote.sh` читает логин из `~/c2/admin_user` (файл, валидация как в setup.sh); шаг 9 доставляет файл из `GITEA_ADMIN_USER` inventory; `admin_list` дополнительно сверяет имя | dry-harness использует тот же механизм файла; в `remote.sh` и командах literal `neral-admin` остался только в harness как dry-значение |
| 4. Dry-прогон невоспроизводим | Закоммичен `acceptance-run/remote_dry.sh`: сам строит временное окружение, фейки, матрицу 12 сценариев, проверяет rc/число create/утечки/`.raw`; `DRY_KEEP=1` оставляет каталог для разбора | `bash lab/gitea/acceptance-run/remote_dry.sh` → 12/12 OK, rc 0, ≈100 с |
| 5. Расхождение счёта | Текст и таблица приведены к 12 сценариям (8 старых + `apt_install`, `cloud_init_hang`, `admin_two`, `sigterm`) | таблица выше |

### Известные дефекты `acceptance-run/run.py` (НЕ используется, файлы не менялись)

Воспроизведено bounded-прогоном unittest (60 с/тест): `test_wait_failure_stops_and_deletes` — `2 != 6` (FakeRunner.a2 не поднимает `Stop` с
`RC["wait"]`, дефект тестовой обвязки); `test_remote_failure_propagates_rc` / `test_remote_timeout_is_deadline` — `0 != 1` / `0 != 11`
(**дефект run.py**: `Runner.run` с `check=False` возвращает `CompletedProcess`, а `stage_remote` не проверяет `returncode` → rc
удалённой стадии теряется, отказ remote не становится Stop — именно поэтому ручной путь с явным `PIPESTATUS` в шаге 9 безопаснее);
`test_delete_failure_is_nonzero_even_if_remote_ok` — зависает (причина не локализована, по заданию не тратился лимит);
`HappyPath.test_archive_prefix_and_paths` — `['lab','e2e'] != ('lab','e2e')` (тестовая обвязка). `postcheck.py` сам по себе — 3/3 теста зелёные.

### Круг ревью 2 блока 8 (три правки команд по ревью ведущего)

| Пункт | Что сделано | Чем проверено |
| --- | --- | --- |
| 1. Имя ВМ `c2-gitea-accept-*` не покрыто уборщиком/postcheck | Шаг 3: `VM="e2e-c2-gitea-accept-<время>"` (в `$RUN/vm_name`); префикс `e2e-c2-gitea-` в postcheck — без изменений в `postcheck.py`; документ приведён к тому же префиксу. Явно записано: удаление **не автономно** — `create` пишет только `ttl`/`idle` в комментарий, guardian не строится, cleanup — адресный по `state/id` (шаг 11), при потере оператора — `a2.py reap` (запускается началом `stand.sh run`/`up`) или владелец по `vm_id` из отчёта остатков | `grep`: в блоке команд имена только `e2e-c2-gitea-accept-*`; `a2.task_vms(…, "c2-gitea-accept", "run")` (шаблон `reap`/`find`) на фейковом списке находит только новое имя; `postcheck` на фейковом API: остаток ВМ `e2e-c2-gitea-accept-*` → `task_vms_left=[task-vm]`, rc 1 (со старым именем без `e2e-` поле пусто — ложный успех), после delete → rc 0 |
| 2. `GITEA_INV` — несуществующий файл | Убран: `ADMIN_USER="${GITEA_ADMIN_USER:-neral-admin}"` (шаг 1), файл `~/c2/admin_user` — из переменной (шаг 9); пометка, откуда значение для постоянной ВМ | `bash -n` блока команд с плейсхолдерами; `GITEA_ADMIN_USER` не задан → `ADMIN_USER=neral-admin`; проходит regex `remote.sh`; `grep GITEA_INV` — 0 |
| 3. `pre_floating_used = floating − 1` — эвристика | Baseline `pre_floating_used` записывается в шаге 2 **до** create (`a2.A2().floating_used()`); шаг 7 **сначала** сохраняет `volume_ids`/`external_ip_ids`, затем только диагностирует quota (`floating_check.txt`, `pre+1` или «РАСХОЖДЕНИЕ») — расхождение не препятствует ID и cleanup; вычитание удалено | Фейковый API: baseline 0 → после wait 1 → «OK», ID сохранены; сценарий расхождения (2) → ID сохранены, «РАСХОЖДЕНИЕ»; postcheck после delete с baseline 0 → rc 0 |

Согласование времени дополнено: `ttl` — не таймер; реальный предел живого блока задаёт ведущий отдельно, в нём учтены create ≤ 120 с + wait ≤ 600 с + доставка до ~6 мин до начала remote (worst-case wait + бюджет remote = 30 мин = весь `ttl`; регуляторы — `wait`, `REMOTE_DEADLINE_S`, `ttl`).

## Блок 9 — живая установка Gitea v28.4.0 на одной временной ВМ: setup с нуля, health, TLS, повторный setup — rc 0

**Начало/конец:** 2026-12-05 22:10Z (run dir, precheck)–22:29Z (финальная API-сверка 22:27Z, локальные регрессии — до 22:29Z; лимит 55 мин,
cleanup начат на 15-й минуте). Base `fb8896a` → коммиты этого блока, ветка `feature/c2-gitea`. **Один** create штатным `a2.py create`
(`m1.2small`, ttl/idle 60 в комментарии — не таймер), один bounded `remote.sh` (бюджет 1200 с) на той же ВМ — 7 запусков по ходу
исправления доказанных дефектов, `finally` — штатный `delete`, затем `postcheck.py` и независимая сверка с baseline. Второго create,
reap/infra/SG/DNS/ключей, lab-ctl/neral-exp — 0. `run.py` не использовался. Критерии C2 (кандидаты/отзыв/restore/постоянная ВМ)
этим блоком **не засчитываются**.

### Итог (последний прогон `remote.sh` с чистого состояния, 22:24:28Z–22:25:13Z, 45 с, `remote rc=0`)

| № | Факт | Источник |
| --- | --- | --- |
| 1 | Preflight: в проекте 2 ВМ (`lab-ctl`, `neral-exp-e14-cold`), `e2e-*`/безымянных 0, томов 2 (обе `in-use` у существующих ВМ), detached 0, `floating_ips used` 0 — baseline записан **до** create. | API read-only, `baseline.json` |
| 2 | Create — однозначный ответ (18 с), `state/id` сразу; `active/installing` → `active/on` за 24 с; адрес из API (`state/ip`). Сохранены до любых проверок: `vm_id` 1, `volume_ids` 1, `external_ip_ids` 1. | `create.log`, `wait.log` |
| 3 | SSH открыт с первого обращения после доставки; cloud-init `done`. Одно `banner exchange timeout` на 6-й минуте (scp прошёл, следующий probe через 5 с — ok), как в блоках 4/6: класс не диагностировался, на результат не повлиял. | `ssh_retry_1.err` |
| 4 | Установка **с нуля** (после сброса: контейнеры/образы/тома compose, `/opt/gitea`, `/etc/gitea-secrets` удалены на той же ВМ): apt + docker-ce 27.5.1 из официального репозитория, `compose pull` `gitea/gitea:28.4.0-rootless` + `caddy:2.10.2-alpine`, healthz, bootstrap администратора (`admin user create` — ровно 1), сертификат SAN = IP хоста (действует до 2036). | `setup1` в `remote7.out` |
| 5 | Версия: `gitea version 28.4.0 built with go1.27.4`. Health `http://127.0.0.1:3000/api/healthz` → 200. **TLS:** `curl --cacert /opt/gitea/certs/gitea.crt https://$GITEA_HOST/api/healthz` → 200 (доверие через self-signed CA, без `-k`); `openssl x509 -ext subjectAltName` → `IP Address:<host>`. `docker ps`: `gitea` и `gitea-caddy` Up. | `version`, `health_local`, `health_tls`, `cert_san`, `docker_ps` |
| 6 | `admin-creds.sh status` → на ВМ `admin-password`, `admin-token`; `forget --yes` → удалены; `status` → нет. В `/etc/gitea-secrets` остался только `bootstrap.done`, intent нет. Значений пароля/токена нет ни в stage-логах, ни в защищённых файлах run dir (grep по шаблонам stdout — 0). | `creds_status1..3`, `post_setup_evidence.txt` |
| 7 | **Повторный `setup.sh` без второго admin:** `bootstrap.done` есть → read-only сверка, `admin user list --admin` → ровно 1 строка (`neral-admin`), `admin user create` в повторном запуске — 0. | `setup2`, `admin_list` |
| 8 | Установлены pytest 21/21 (`test_gitea.py`, `test_ctl.py`), unittest 87/87 (`test_gitea_api.py`), 34/34 (`test_setup_backup_restore.py`) — на ВМ в этом же прогоне. | `pytest_a2`, `unittest_api`, `unittest_shell` |
| 9 | Cleanup: внешний адрес освобождён, ВМ удалена (delete 15 с). `postcheck.py` (hash сверён с pre-run) → rc 0: `vm_present false`, тома/адреса по сохранённым ID отсутствуют, `e2e-c2-gitea-*` 0. Независимая сверка с baseline (второй скрипт, напрямую `a2.A2()`): по 3 сохранённым ID — 0 остатков, ВМ проекта = baseline (2), томов 2 = baseline, detached 0, `floating_ips used` 0 = baseline → `matches_baseline true`. **Остатки: 0.** | `delete.log`, `post_check.json`, `final_check.json` |

### Дефекты, найденные живым прогоном и исправленные на той же ВМ (все — в выданной области)

| № | Проявление (rc, стадия) | Причина (доказана) | Исправление |
| --- | --- | --- | --- |
| 1 | rc 13, `pytest_a2` rc 4: `ModuleNotFoundError: httpx` | `remote.sh` ставил в venv только `pytest`; `conftest.py` → `st_kit.py` → `lib/a2api.py` импортирует `httpx` (зависимость `e2e/pyproject.toml`). dry-harness пропускает venv/pip/pytest — не ловилось | `remote.sh`: `pip install -q pytest httpx` |
| 2 | rc 13, `pytest_a2` rc 1: 1 failed / 20 passed | `test_gitea_delete_requires_state_id_and_identity`: `monkeypatch.setattr(a, "server", …)` на `Fake` без атрибута `server` → `AttributeError` (`raising=True`). Воспроизведено локально; тест красный с момента добавления (5dd45a4) | `test_gitea.py`: `Fake.server(sid)` как реальный `A2.server` |
| 3 | rc 20, `setup1` rc 141 (SIGPIPE) после `apt-get update` | (а) `apt-cache policy docker-ce \| grep -q …`: на выводе > буфера пайпа `grep -q` закрывается после первого совпадения, `apt-cache` получает SIGPIPE, `pipefail` → 141, `if ! 141` → ветка «репозиторий не настроен» выполняется ложно. Воспроизведено локально. (б) `docker.sources` создавался под `umask 027` скрипта → 600, `_apt` его не читал → кандидатов `docker-ce` нет (на ВМ: `Candidate: (none)`, `Permission denied`) | `setup.sh`: `grep -c … >/dev/null` (без раннего закрытия), `chmod 644 docker.sources` |
| 4 | rc 20, `setup1` rc 141 после установки пакетов | тот же SIGPIPE в `DOCKER_PKG=$(apt-cache madison docker-ce \| awk '… {print $2; exit}')`: `exit` в awk закрывает пайп; на ВМ доказано `PIPESTATUS=141 0` | `setup.sh`: awk читает весь вывод (`!found && …; found = 1`), без `exit` |
| 5 | rc 22, `setup2`: «маркер bootstrap.done есть, а администратора в БД нет» | **`gitea admin user list --admin` в v28.4.0 печатает таблицу, выровненную ПРОБЕЛАМИ**, а не TSV (на ВМ: `ID   Username   Email   IsActive   Type`). `admin_exists` парсил `-F'\t'` → на свежей установке всегда «нет». Ложный отказ на повторном setup; на ВМ с admin без маркера adopt-ветка не сработала бы. Замечание в README/тестах «tab-separated, как в исходнике» — ошибка | `setup.sh`: парсинг по пробелам; `remote.sh` `admin_list` — то же; fake в `test_setup_backup_restore.py` и `remote_dry.sh` — реальный формат |

Доказательство дефекта 5: с реальным пробельным fake и **старым** парсером 3 теста красные (`test_bootstrap_forget_setup_never_creates_second_admin`,
`test_incomplete_state_without_marker_is_stop_not_create`, `test_success_writes_600_removes_intent_no_secret_in_output`), с исправленным — 34/34.
Все дефекты — «ложный отказ», кроме 5, где дополнительный риск — пропуск adopt-ветки; «ложного успеха» ни один не давал. Версия, архитектура,
права SG не менялись. Продуктовые `backup.sh`/`restore.sh`/`rehost.sh`/`lib.sh`/`compose.yaml`/`Caddyfile`/`admin-creds.sh` не менялись.

### Локальные регрессии после исправлений (машина разработки, без сети/облака)

`bash lab/gitea/acceptance-run/remote_dry.sh` → 12/12 OK, расхождений 0 (≈100 с); `python3 -m unittest discover -s lab/gitea -p 'test_setup_backup_restore.py'` → 34 OK;
`python3 -m unittest discover -s lab/scripts -p test_gitea_api.py` → 87 OK; pytest `test_gitea.py`+`test_ctl.py` (venv с pytest/httpx) → 21 passed.

### Стоимость

ВМ существовала 22:12:44Z–22:25:54Z ≈ 13 мин по тарифу 5,38 ₽/ч → **≈1,2 ₽** (оценка по тарифу, **не фактические списания** — endpoint'а биллинга в API нет).
Сумма задачи ≈4,1 ₽ из 1000. Скачивания (apt, Docker Hub) — только на временной A2 ВМ.

### Замечания и ограничения

- `floating_ips used` по `/tenant/quota` не изменился после create (0 → 0), хотя ВМ получила внешний адрес (сохранён `external_ip_ids` 1, освобождён при delete). Счётчик quota для этого проекта **не отражает** адреса ВМ стенда — сверка остатков адреса сделана по ID (`external_ip_ids` не привязан ни к одной ВМ), а не по quota. Для постоянной установки это значит: «floating 0» не доказывает отсутствие адресов.
- TLS проверен с самой ВМ по входящему адресу (`--cacert`, SAN = IP). **HTTPS с машины владельца в этом блоке не проверялся** — на временной ВМ группа `e2e-ssh` открывает только 22 (443 от всех — группа `gitea` постоянной ВМ, вне этого допуска).
- `/user/sign_up` отвечает 200 — это страница с сообщением о закрытой регистрации (`DISABLE_REGISTRATION = true` в app.ini, строка подтверждена), не форма; критерием не является.
- `curl: (56) Recv failure` в цикле ожидания healthz — ожидаемые попытки до готовности Gitea (setup.sh затем выходит по успеху).
- В `restore.sh:63` есть та же схема `tar tzvf … | awk … | grep -q .` под `pipefail`: на большом архиве возможен SIGPIPE → условие ложно → пропуск проверки «нет посторонних типов файлов». **Не исправлено** (restore — вне области блока 9), передаётся в блок backup/restore.
- После 5-й правки полный прогон с нуля выполнен один раз (`remote7`), не «до зелени»: каждый отказ фиксировался по причине, исправление — одно на дефект.

### Защищённые доказательства (вне git, dir 0700 / files 0600)

`~/.local/state/neral/c2-live9-<суффикс>/`: `baseline.json`, `pre_status.txt`, `pre_floating_used`, `vm_id`, `volume_ids`, `external_ip_ids`,
`state/`, `create.log`, `wait.log`, `remote.out`…`remote7.out` + `remote*.rc` (все 7 запусков, маскированные), `diag_setup1.txt`,
`diag_setup2.txt`, `reset.txt`, `post_setup_evidence.txt`, `logs/*.out` (маскированные stage-логи с ВМ, 19 файлов), `delete.log`,
`post_check.json`, `final_check.json`, `sha` (HEAD на начало), `sha256_tools.txt` (hash `postcheck.py`/`remote.sh` до прогона; `postcheck.py`
при применении совпал — он не менялся). Проверка утечек: сырой IP — 0 файлов в логах (только `state/`), значений секретов — 0, `known_hosts` hashed.

## Блок 10 — локально, без облака: закрыт риск restore (SIGPIPE в проверке архива) + команды следующего живого блока

**Границы:** машина разработки, без сети/SSH/Docker/скачиваний; цена **0 ₽**, облачных ресурсов нет, остатков нет. Base `8fed952`.
Три untracked `acceptance-run/{run.py,postcheck.py,test_acceptance_run.py}` сохранены, не менялись, не используются.
Критерии C2 (кандидаты/отзыв/restore на отдельной ВМ/постоянный сервис) этим блоком **не засчитываются** — они предмет следующего
живого допуска (команды ниже).

### Исправление: проверка типов и состава архива в `restore.sh` обходилась на большом архиве

В `8fed952` две проверки архива были `… | grep -q` под `set -o pipefail` (строки 63 и 67). При **многих** запрещённых или посторонних
записях `awk`/`sort` пишут порцию, `grep` выходит после первого совпадения, upstream получает SIGPIPE (141) — `pipefail` делает условие
ложным, и запрет пропускается. Ошибка tar при перечислении тем более неотличима от «находок нет».

**Воспроизведение на реальном `restore.sh` (локальный tar, только перечисление/отказ/распаковка во временный каталог):**

| Архив (backup-структура + записи) | `8fed952` (старый) | после фикса |
| --- | --- | --- |
| 1500 symlink в `data/` | проверка типов **пропущена**: `tar xzf` выполнен, во временном каталоге **1500 symlink**; отказ лишь позже («в app.ini нет PATH») | отказ «symlink, hardlink, спецфайл» **до распаковки** |
| 1500 hardlink | пропущено: **1501** жёсткая ссылка распакована | отказ до распаковки |
| 10000 уникальных посторонних каталогов верхнего уровня | проверка верхнего уровня **пропущена**: распакованы **10000** чужих каталогов | отказ «посторонние записи верхнего уровня» до распаковки |
| 1500/5000 посторонних (меньше) | ловился (порог зависит от объёма — потому и «большой архив») | ловится |

Уточнение к формулировке задания: дело не в «большом выводе вообще» — при **одной** запрещённой записи в конце большого архива старый
код работал (проверено: 3000–20000 regular-записей + 1 symlink → REJECTED). Обход воспроизводится, когда запрещённых/посторонних записей
много (≥ ~1000). Для реального backup это маловероятно (репозитории без symlink), но архив для restore — внешний вход, и отказ должен быть
гарантированным, а не вероятностным.

**Фикс (узкий, `lab/gitea/restore.sh`):** перечисление — в файлы, проверки — по файлам без pipe с ранним выходом: `tar tzf` → `list`
(пути: `..`/absolute, верхний уровень, обязательные файлы), `tar tzvf` → `vlist` (первое поле = тип записи). **Ошибка tar — отказ**
(«архив не читается»), а не «запрещённых типов нет». Порядок и остальные проверки не менялись. Первый вариант фикса сам содержал дефект
(путь брался из `$1` строки `tzvf`, т.е. из прав) — пойман позитивным тестом restore из реального архива `backup.sh` и исправлен.

**Регрессия:** `Restore.test_refuses_bad_type_in_large_archive_before_extract` (настоящий tar.gz с 1500 symlink / 1500 hardlink /
10000 посторонних записей + одиночные записи в большом архиве + не-gzip архив): отказ до переноса в `GITEA_HOME` и до `compose up`,
затем позитивный backup/restore. Старый `restore.sh` + новый тест → **1 failure** ровно на нём (доказательство «до»); новый код → 35/35 OK
(3 прогона). `bash -n` и `git diff --check` — чисто. `backup.sh`/`rehost.sh`/`lib.sh`/`setup.sh` не менялись: в них `grep -q` работает
с `<<<"$var"` или файлом, без upstream-процесса в pipe (проверено grep'ом).

### Точный недостающий ввод для следующего живого блока (проверено без вывода значений)

- `devops/servers/gitea/inventory.env` **отсутствует** (есть только `.example`) → для `a2.py gitea-infra`/`gitea-create` процессу недоступны
  `GITEA_SSH_FROM` (ровно IPv4 /32 адреса владельца — `gitea_ssh_from()` отклоняет до API), `GITEA_ADMIN_USER`. `GITEA_HOST` станет известен
  после `gitea-wait` (`state/ip`). **Нужно от владельца:** файл `inventory.env` (или явный допуск задать значения окружением на время прогона).
- `servers/a2-test/inventory.env` доступен **штатно** через `devops/servers/lab-ctl/inventory.env` → `A2_TEST_INVENTORY` (существует, 600;
  `KEYS_DIR` и `VM_KEY_FILE` на месте, 600). Значения не читались и не выводились.
- Доступ к `lab-ctl`: в паспорте ключ по умолчанию — тот же тестовый `VM_KEY_FILE`, адрес ВМ — по `a2.py status`; отдельного ключа не требуется.
  `GITEA_ADMIN_TOKEN` на lab-ctl появится только после переноса с ВМ gitea (шаг 4 ниже) — сейчас его нет.
- Существование/состояние ВМ `lab-ctl` и `gitea` в проекте в этом блоке **не проверялись** (read-only API = сеть, вне допуска).

### Минимальные команды следующего живого блока (по отдельному допуску; не выполнялись)

Принципы: только существующие `a2.py gitea-*`/`create`/`wait`/`delete`, клиент `gitea_api.py`, git и stdlib. Один create постоянной
ВМ `gitea` и один create временной ВМ для restore. Секреты — только файлы 600/stdin/окружение, не argv и не вывод; TLS без `-k`.
Скрипта-обвязки нет: команды выполняются по шагам **вручную**, rc каждой проверяется оператором; любой отказ — STOP (диагностика в run dir,
затем адресный cleanup по сохранённым ID). Блок `bash` ниже проверен только синтаксически (`bash -n`); облачная часть не запускалась.

**Шаг A — постоянная ВМ и установка (машина разработки):**

```bash
cd <корень монорепо>/wt/c2-gitea && git status --porcelain                  # дерево чистое (3 untracked старой оснастки — как есть)
A2_INV='<путь к servers/a2-test/inventory.env>'; export A2_TEST_INVENTORY="$A2_INV"          # путь; значения не печатать
export GITEA_SSH_FROM='<IPv4/32 адреса владельца — GITEA_SSH_FROM из servers/gitea/inventory.env>'
ADMIN_USER='<GITEA_ADMIN_USER из servers/gitea/inventory.env>'                # логин администратора Gitea (не секрет)
RUN=$(mktemp -d -p ~/.local/state/neral c2-live10-XXXXXXXX); chmod 700 "$RUN"; mkdir -m 700 "$RUN/state" "$RUN/restore" "$RUN/logs"
A2="python3 -I e2e/stand/a2/a2.py"
KEY="$(sed -n 's/^KEYS_DIR=//p' "$A2_TEST_INVENTORY")/$(sed -n 's/^VM_KEY_FILE=//p' "$A2_TEST_INVENTORY")"
SSHOPTS="-i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=15 -o ConnectionAttempts=1 -o UserKnownHostsFile=$RUN/known_hosts -o GlobalKnownHostsFile=$RUN/known_hosts -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o LogLevel=ERROR"
git rev-parse HEAD >"$RUN/sha"; $A2 status >"$RUN/pre_status.txt"             # read-only baseline (есть ли уже ВМ `gitea`/`lab-ctl`)
$A2 gitea-infra                                                               # группа gitea: 22 только с адреса владельца, 443 от всех; повтор безопасен
timeout 120 $A2 gitea-create "$RUN/state"                                     # ОДИН create постоянной ВМ; нет ответа — STOP, intent не снимать
cp "$RUN/state/id" "$RUN/gitea_vm_id"                                         # id — сразу, до любых проверок
timeout 600 $A2 gitea-wait "$RUN/state" 600                                   # active/on + адрес -> state/ip
IP=$(cat "$RUN/state/ip")
ssh $SSHOPTS "e2e@$IP" 'sudo install -d -m 755 /opt/gitea'
for f in compose.yaml Caddyfile; do ssh $SSHOPTS "e2e@$IP" "sudo install -m 644 /dev/stdin /opt/gitea/$f" < lab/gitea/$f || break; done
for f in lib.sh setup.sh admin-creds.sh backup.sh restore.sh rehost.sh; do ssh $SSHOPTS "e2e@$IP" "sudo install -m 755 /dev/stdin /opt/gitea/$f" < lab/gitea/$f || break; done
ssh $SSHOPTS "e2e@$IP" "sudo env GITEA_HOST=$IP GITEA_ADMIN_USER=$ADMIN_USER bash /opt/gitea/setup.sh" \
  2>&1 | sed -E "s/\b${IP//./\\.}\b/[host]/g" | tee "$RUN/setup.out"          # GITEA_HOST — адрес ВМ (не секрет); пароль/токен не печатаются
ssh $SSHOPTS "e2e@$IP" 'curl -fsS -o /dev/null -w "%{http_code}\n" --cacert /opt/gitea/certs/gitea.crt https://'"$IP"'/api/healthz; sudo docker exec gitea gitea --version'
```

**Шаг B — HTTPS с машины владельца (критерий «без -k») и перенос admin-секретов на lab-ctl:**

```bash
ssh $SSHOPTS "e2e@$IP" 'sudo install -m 644 /opt/gitea/certs/gitea.crt /tmp/gitea.crt && sudo chown e2e /tmp/gitea.crt'
scp -q $SSHOPTS "e2e@$IP:/tmp/gitea.crt" "$RUN/gitea.crt" && ssh $SSHOPTS "e2e@$IP" 'rm -f /tmp/gitea.crt'   # сертификат — открытый
curl -fsS -o /dev/null -w '%{http_code}\n' --cacert "$RUN/gitea.crt" "https://$IP/api/healthz"             # ожидается 200 (нет -k)
ssh $SSHOPTS "e2e@$IP" 'sudo bash /opt/gitea/admin-creds.sh status'                                          # на ВМ: admin-password, admin-token
# lab-ctl: адрес — из `$A2 status` (state lab-ctl / паспорт), ключ — тот же VM_KEY_FILE; файлы 600, владелец lab, значения идут по pipe, не в argv
LC_IP='<адрес ВМ lab-ctl — из $A2 status / state lab-ctl>'; export GITEA_HOST="$IP"   # GITEA_HOST используется в шагах C–D
ssh $SSHOPTS "e2e@$LC_IP" 'install -d -m 700 -o lab -g lab ~lab/.secrets ~lab/gitea && install -m 644 /dev/stdin ~lab/gitea/gitea.crt' < "$RUN/gitea.crt"
ssh $SSHOPTS "e2e@$LC_IP" 'install -d -m 755 /srv/lab/bin 2>/dev/null; sudo install -m 755 /dev/stdin /srv/lab/bin/gitea_api.py' < lab/scripts/gitea_api.py
for s in admin-token admin-password; do
  ssh $SSHOPTS "e2e@$IP" "sudo cat /etc/gitea-secrets/$s" \
    | ssh $SSHOPTS "e2e@$LC_IP" "umask 077; cat > ~lab/.secrets/gitea-$s.tmp && mv ~lab/.secrets/gitea-$s.tmp ~lab/.secrets/gitea-$s"   # ничего не печатается
done
ssh $SSHOPTS "e2e@$LC_IP" 'stat -c "%a %U %n" ~lab/.secrets/gitea-admin-token ~lab/.secrets/gitea-admin-password'   # 600 lab — подтверждение ДО forget
ssh $SSHOPTS "e2e@$IP" 'sudo bash /opt/gitea/admin-creds.sh forget --yes'                                    # только после подтверждения переноса
```

`admin-password` нужен только `revoke` (удаление PAT кандидата — Basic auth администратора); после приёмки его копию на lab-ctl хранит
владелец по паспорту lab-ctl, в отчёт и логи он не попадает.

'**Шаг C — два кандидата, clone/push own, deny other/admin, head/set-status (на lab-ctl, пользователь `lab`):**

```bash
sudo -u lab -i bash --norc                                                   # далее — от lab; секреты только в окружении/файлах, не в argv
export GITEA_URL="https://$IP" GITEA_CA_FILE=$HOME/gitea/gitea.crt GITEA_STATE_DIR=/srv/lab/state/gitea GITEA_HOST=$IP
export GITEA_ADMIN_TOKEN="$(cat ~/.secrets/gitea-admin-token)"
install -d -m 700 /srv/lab/state/gitea "$HOME/accept" "$HOME/accept/t1" && echo "print('hi')" > "$HOME/accept/t1/main.py"   # синтетический шаблон
for a in cand-a01 cand-b02; do python3 -B /srv/lab/bin/gitea_api.py create-assignment "$a" --template-dir "$HOME/accept/t1" || echo "STOP: $a"; done
python3 -B /srv/lab/bin/gitea_api.py assignment-status cand-a01              # state ready; repo private; collaborator write
# helpers (0600, владельца lab). cand_pass — пароль кандидата из state в stdout (только в pipe). cand_auth — curl-конфиг в stdin:
#   Basic-пара кандидата; секрет в argv/файле не появляется (проверено локально: curl -K - отправляет корректный Authorization)
cat > "$HOME/accept/cand_pass" <<'EOF'
#!/usr/bin/env python3
import json, os, sys
print(json.load(open(os.path.join(os.environ["GITEA_STATE_DIR"], os.environ["CAND"] + ".json")))["password"])
EOF
cat > "$HOME/accept/cand_auth" <<'EOF'
#!/usr/bin/env python3
# stdin: пароль кандидата; stdout: curl-config для `-K` (user = "login:password"). Экранирование по правилам curl: \ и ".
import os, sys
pw = sys.stdin.read().rstrip("\n").replace("\\", "\\\\").replace('"', '\\"')
print('user = "%s:%s"' % (os.environ["CAND"], pw))
EOF
chmod 700 "$HOME/accept/cand_pass" "$HOME/accept/cand_auth"
cat > "$HOME/accept/askpass.sh" <<'EOF'
#!/usr/bin/env bash
# git спрашивает «Username for …» / «Password for …»: имя — CAND, пароль — cand_pass; в argv и выводе пароля нет
case "$1" in [Uu]sername*) echo "$CAND";; *) "$HOME/accept/cand_pass";; esac
EOF
chmod 700 "$HOME/accept/askpass.sh"
export GIT_ASKPASS="$HOME/accept/askpass.sh" GIT_TERMINAL_PROMPT=0
g() { git -c http.sslCAInfo="$GITEA_CA_FILE" "$@"; }                         # TLS без -k: доверие через CA-файл
other=cand-b02
for a in cand-a01 cand-b02; do
  export CAND=$a
  g clone -q "https://$GITEA_HOST/assignments/$a.git" "$HOME/accept/$a" || echo "FAIL own clone $a"          # ожидается OK
  ( cd "$HOME/accept/$a" && g -c user.name="$a" -c user.email="$a@invalid" commit -q --allow-empty -m "c2 $a" \
      && g push -q origin HEAD:main ) || echo "FAIL own push $a"                                             # ожидается OK
  # чужой приватный repo: чтение и запись запрещены (не-участник получает 404); «OK» ниже = команда НЕ удалась
  g ls-remote -q "https://$GITEA_HOST/assignments/$other.git" >/dev/null 2>&1 && echo "FAIL: $a читает чужой $other" || echo "ok: $a не читает $other"
  ( cd "$HOME/accept/$a" && g push -q "https://$GITEA_HOST/assignments/$other.git" HEAD:refs/heads/main ) >/dev/null 2>&1 \
      && echo "FAIL: $a пишет в чужой $other" || echo "ok: $a не пишет в $other"
  # admin API с реквизитами кандидата: код ответа фиксируется (ожидается 403; 200 = FAIL)
  curl -sS --cacert "$GITEA_CA_FILE" -K <("$HOME/accept/cand_auth" <<<"$("$HOME/accept/cand_pass")") -o /dev/null \
       -w "admin API как $a: %{http_code}\n" "https://$GITEA_HOST/api/v1/admin/users"
  other=cand-a01
done
SHA=$(python3 -B /srv/lab/bin/gitea_api.py head cand-a01 | python3 -c 'import json,sys; print(json.load(sys.stdin)["sha"])')   # = SHA после push cand-a01
t0=$SECONDS; python3 -B /srv/lab/bin/gitea_api.py head cand-a01 >/dev/null && echo "head: $((SECONDS - t0)) с (<= 30)"
python3 -B /srv/lab/bin/gitea_api.py set-status cand-a01 "$SHA" success "c2 live10"       # виден в Gitea (context lab/deploy)
python3 -B /srv/lab/bin/gitea_api.py head cand-a01; python3 -B /srv/lab/bin/gitea_api.py set-status cand-a01 "$SHA" success "c2 live10"   # повтор безопасен
```

`$IP`/`GITEA_HOST` экспортированы в шаге B (`sudo -u lab -i` запускает login-shell: значения, заданные в окружении вызывающего, **не
наследуются** — внутри shell lab их нужно задать заново: `export IP=<адрес постоянной gitea>`). Отрицательные проверки фиксируются по
**фактическому коду ответа** (403/404), а не «не получилось».

**Шаг D — выдача PAT/SSH-key/cookie и revoke с отрицательными проверками:**

```bash
# (продолжение shell lab из шага C) PAT, SSH-key и cookie создаёт сам кандидат — это то, что отзывается
export CAND=cand-a01; P="$("$HOME/accept/cand_pass")"                          # переменная окружения; в argv не передаётся
auth_cand() { "$HOME/accept/cand_auth" <<<"$P"; }                               # curl-config в stdout -> process substitution
curl -fsS --cacert "$GITEA_CA_FILE" -K <(auth_cand) -H 'Content-Type: application/json' \
     -d '{"name":"c2-live10","scopes":["write:repository"]}' "https://$GITEA_HOST/api/v1/users/cand-a01/tokens" \
     | python3 -c 'import json,sys; open(sys.argv[1],"w").write(json.load(sys.stdin)["sha1"])' "$HOME/accept/pat" && chmod 600 "$HOME/accept/pat"
# SSH-key: одноразовый тестовый ключ кандидата (только в этом допущенном блоке); публичная часть -> в Gitea
ssh-keygen -q -t ed25519 -N '' -f "$HOME/accept/cand_key" -C cand-a01
python3 - "$HOME/accept/cand_key.pub" >"$HOME/accept/key.json" <<'EOF'
import json, sys
print(json.dumps({"title": "c2-live10", "key": open(sys.argv[1]).read().strip()}))
EOF
curl -fsS --cacert "$GITEA_CA_FILE" -K <(auth_cand) -H 'Content-Type: application/json' -d @"$HOME/accept/key.json" "https://$GITEA_HOST/api/v1/user/keys" -o /dev/null
# cookie-сессия (web login): тело — из stdin, пароль не в argv
printf 'user_name=cand-a01&password=%s' "$(python3 -c 'import os,sys,urllib.parse; print(urllib.parse.quote(os.environ["P"], safe=""))')" \
  | curl -fsS --cacert "$GITEA_CA_FILE" -c "$HOME/accept/cookie" -o /dev/null -H 'Content-Type: application/x-www-form-urlencoded' -d @- "https://$GITEA_HOST/user/login"
chmod 600 "$HOME/accept/cookie"
export P
api_user() { curl -sS --cacert "$GITEA_CA_FILE" -o /dev/null -w "%{http_code}" "$@" "https://$GITEA_HOST/api/v1/user"; }   # stdout — код ответа
tok_auth() { printf 'header = "Authorization: token %s"\n' "$(cat "$HOME/accept/pat")"; }
# ДО revoke: все три реквизита работают (иначе отрицательные проверки после ничего не докажут)
echo "PAT до revoke: $(api_user -K <(tok_auth))"                                 # 200
echo "cookie до revoke: $(api_user -b "$HOME/accept/cookie")"                    # 200
echo "password до revoke: $(api_user -K <(auth_cand))"                           # 200
export GITEA_ADMIN_USERNAME='<GITEA_ADMIN_USER>' GITEA_ADMIN_PASSWORD="$(cat ~/.secrets/gitea-admin-password)"
python3 -B /srv/lab/bin/gitea_api.py revoke cand-a01                               # blocked true, tokens_deleted >= 1, keys_deleted >= 1, rc 0
# ПОСЛЕ revoke: ожидается 401/403 по каждому ранее выданному реквизиту; 200 = FAIL
echo "PAT после revoke: $(api_user -K <(tok_auth))"
echo "cookie после revoke: $(api_user -b "$HOME/accept/cookie")"
echo "password после revoke: $(api_user -K <(auth_cand))"
g ls-remote -q "https://$GITEA_HOST/assignments/cand-a01.git" >/dev/null 2>&1 && echo "FAIL: clone после revoke работает" || echo "ok: clone после revoke запрещён"
unset P; python3 -B /srv/lab/bin/gitea_api.py assignment-status cand-a01       # blocked true; повтор revoke безопасен
rm -f "$HOME/accept/pat" "$HOME/accept/cookie" "$HOME/accept/cand_key" "$HOME/accept/cand_key.pub" "$HOME/accept/key.json"   # тестовые реквизиты — одноразовые
```

Проверка SSH-ключа после revoke: SSH-сервер Gitea выключен (`DISABLE_SSH`), поэтому ключ проверяется только как **запись API** — после
revoke `keys_deleted ≥ 1` и список ключей сверен пустым клиентом. Живого входа по SSH нет по построению. Cookie-сессия **не удаляется**
физически. **Блок 14 опроверг:** через `prohibit_login` она НЕ блокируется — по старой cookie приватный repo открывается (200), критерий не выполнен;
см. README, «Что такое revoke». Блок 15 — кандидат `active=false`, живьём не проверен; до его доказательства отрицательная
проверка cookie — обязательный шаг живой приёмки, при 200 с содержимым — FAIL.

**Шаг E — backup на постоянной ВМ и восстановление на отдельной пустой временной ВМ (NFR-07):**

```bash
# на постоянной ВМ (из машины разработки): backup -> вынос -> временная ВМ -> restore -> rehost -> сверка repo/SHA
ssh $SSHOPTS "e2e@$IP" 'sudo install -d -m 700 /srv/gitea-backup; sudo /opt/gitea/backup.sh live10 | sudo tee /tmp/live10.path; sudo install -m 600 "$(cat /tmp/live10.path)" /tmp/live10.tar.gz && sudo chown e2e /tmp/live10.tar.gz && sudo rm -f /tmp/live10.path'
scp -q $SSHOPTS "e2e@$IP:/tmp/live10.tar.gz" "$RUN/live10.tar.gz" && ssh $SSHOPTS "e2e@$IP" 'rm -f /tmp/live10.tar.gz'; chmod 600 "$RUN/live10.tar.gz"
RVM="e2e-c2-gitea-restore-$(date -u +%Y%m%d-%H%M%S)"; echo "$RVM" >"$RUN/restore/vm_name"
timeout 120 $A2 create "$RUN/restore" "$RVM" 60 m1.2small 30                      # ОДИН create временной ВМ (ttl 60 — комментарий, не таймер)
cp "$RUN/restore/id" "$RUN/restore/vm_id"; timeout 600 $A2 wait "$RUN/restore" 600; RIP=$(cat "$RUN/restore/ip")
# известные ID тома/адреса временной ВМ — до проверок (postcheck/cleanup), как в блоке 8, шаг 7
ssh $SSHOPTS "e2e@$RIP" 'sudo install -d -m 755 /opt/gitea'
for f in compose.yaml Caddyfile; do ssh $SSHOPTS "e2e@$RIP" "sudo install -m 644 /dev/stdin /opt/gitea/$f" < lab/gitea/$f || break; done
for f in lib.sh restore.sh rehost.sh; do ssh $SSHOPTS "e2e@$RIP" "sudo install -m 755 /dev/stdin /opt/gitea/$f" < lab/gitea/$f || break; done
ssh $SSHOPTS "e2e@$RIP" 'sudo install -d -m 700 /etc/gitea-secrets'                 # bootstrap.done не нужен: restore не создаёт admin
scp -q $SSHOPTS "$RUN/live10.tar.gz" "e2e@$RIP:/tmp/live10.tar.gz"
ssh $SSHOPTS "e2e@$RIP" 'sudo bash /opt/gitea/restore.sh /tmp/live10.tar.gz --yes'  # исправленная проверка архива — предмет этого блока
ssh $SSHOPTS "e2e@$RIP" "sudo bash /opt/gitea/rehost.sh $RIP --yes"                 # ROOT_URL/SAN в архиве — адрес постоянной ВМ
curl -fsS -o /dev/null -w '%{http_code}\n' --cacert "$RUN/gitea.crt" "https://$RIP/api/healthz" || echo "ожидается отказ: сертификат после rehost новый"
ssh $SSHOPTS "e2e@$RIP" 'sudo install -m 644 /opt/gitea/certs/gitea.crt /tmp/gitea-restore.crt && sudo chown e2e /tmp/gitea-restore.crt'
scp -q $SSHOPTS "e2e@$RIP:/tmp/gitea-restore.crt" "$RUN/gitea-restore.crt"
curl -fsS -o /dev/null -w '%{http_code}\n' --cacert "$RUN/gitea-restore.crt" "https://$RIP/api/healthz"     # 200: восстановленная Gitea отвечает по HTTPS
# подтверждение repo/SHA: admin-токен восстановлен с БД; с lab-ctl клиент временно направляется на восстановленную ВМ
ssh $SSHOPTS "e2e@$LC_IP" 'cat > ~lab/accept/restore.crt' < "$RUN/gitea-restore.crt"
ssh $SSHOPTS "e2e@$LC_IP" 'GITEA_URL="https://'"$RIP"'" GITEA_CA_FILE=$HOME/accept/restore.crt GITEA_ADMIN_TOKEN="$(cat ~/.secrets/gitea-admin-token)" python3 -B /srv/lab/bin/gitea_api.py head cand-b02'
# совпадает с head cand-b02 на постоянной ВМ до backup; cand-a01 — revoked (blocked true). Затем:
$A2 delete "$RUN/restore"                                                          # finally: только временная ВМ; постоянная gitea НЕ удаляется
```

Cleanup/сверка остатков временной ВМ — по сохранённым `restore/vm_id` (+ тома/адреса, как в блоке 8, шаг 7): `postcheck.py` с run dir
`$RUN/restore` не подходит без `pre_floating_used` — сверка вручную по ID через `a2.A2().server(id)`, тома/адрес — по сохранённым ID.
Постоянная ВМ `gitea` — остаток **по назначению** (критерий): в отчёт с её id/стоимостью.

**Правила живого блока:** бюджет/TTL/предел времени — ведущий; цена: постоянная `gitea` от создания (≈129 ₽/сутки по тарифу lab-ctl,
не фактическое списание), временная ВМ restore — единицы ₽; облачных ключей/SA/DNS не создаётся; тестовый ключ кандидата — одноразовый,
только в этом блоке. Отчёт различает: проверено / смоделировано / не проверено.

## Блок 17 — реальный backup постоянной Gitea выполнен; restore на отдельной пустой ВМ **не выполнен**: два create временной ВМ завершились `failed` на стороне платформы A2 (критерий NFR-07 не засчитан)

Сессия: исполнитель zai/glm-5.4/Pi, новая, без истории; ведущий openai-codex/gpt-6.1-sol/Pi. 2026-12-06 09:33Z–09:50Z (лимит 60 мин,
cutoff 40-й минуты соблюдён: все create — до 09:47Z, далее только удаление/сверка/отчёт). Cwd `wt/c2-gitea`, `feature/c2-gitea`,
HEAD на входе `60357ca`. Продуктовые скрипты (`backup.sh`/`restore.sh`/`rehost.sh`/`lib.sh`/`setup.sh`/`a2.py`) **не менялись** —
дефектов продукта в этом блоке не найдено; на постоянной ВМ скрипты `/opt/gitea/*.sh` побайтно совпали с `60357ca` до backup (sha256).
Допуск — комментарий #12 7455192517 (одна временная restore VM `e2e-c2-gitea-restore-<time>` m1.2small, TTL 60), решение по failed
provisioning — ведущий в сессии (см. «Хронология»).

### Что проверено живьём

| № | Проверка | Результат | Статус |
| --- | --- | --- | --- |
| 1 | egress машины разработки против `/32` правила 22 (3 источника) | совпал, 1 адрес; SG/inventory **не менялись** | **проверено** |
| 2 | Host-key lab-ctl: `ssh-keyscan -t ed25519` → SHA256 == независимо подтверждённому владельцем pin (#12 7454501024) | один ключ, совпал; `StrictHostKeyChecking=yes`, отдельный known_hosts задачи; общий known_hosts владельца не трогался | **проверено** |
| 3 | Постоянная `gitea` и `lab-ctl` по сохранённым ID: имя, комментарий-маркер, `active/on`, IP совпал | обе `active/on`, `m1.2small`, 5,38 ₽/ч по тарифу (оценка, не списание) | **проверено** |
| 4 | Admin read-only снимок **до backup** (токен только на lab-ctl, из окружения, header в памяти — не argv/URL) | 4 private repo `assignments/c2a01…c2d04` (id 1–4), у всех одна ветка `main`, tree `main.py`; `main` SHA: c2a01 `888e4fb16496cf4b8abd80f44915543e0dcae541` (3 коммита, 6 статусов `lab/deploy`), c2b02 `93226fc55904c22cb72ee37b5eb52b2983aeda6d` (4), c2c03 `5a3ee3d3d78d188f6be39839b9afda05ea1efc9b` (1), c2d04 `d0004e183a436dc67b17aae6759040190e0e6036` (1). Пользователи: 4 кандидата `prohibit_login=true` (c2d04 `active=false`), `neral-admin` admin | **проверено** |
| 5 | **`backup.sh` на постоянной ВМ** (штатный запуск, `blk17-20261206T094334Z`) | rc 0, путь опубликован (скрипт публикует путь **только** после подтверждённого restart): `stop gitea caddy` → ps подтвердил остановку → `quick_check` → `tar data config certs` → `up -d` → healthz. Архив 119 555 Б, **600**, sha256 `3db667caa4730138ee8e6b7311e277b30019f5cb27675aaca2f68c9303cba4d5`; состав верхнего уровня: `data` 281, `config` 2, `certs` 3 записи | **проверено** |
| 6 | Исходная Gitea после backup | **running**: `gitea`+`caddy` running, `127.0.0.1:3000/api/healthz` 200 | **проверено** |
| 7 | Перенос архива на машину разработки (вне git) | `scp` strict, sha256 совпал, локально 600; временная копия `/tmp` на ВМ удалена; оригинал остался в `/srv/gitea-backup` (700/600, штатно не удаляется) | **проверено** |
| 8 | **Restore на отдельной пустой временной ВМ** | **НЕ выполнен** — обе временные ВМ `status=failed` (см. ниже); restore.sh/rehost.sh на ВМ не запускались | **не проверено** |
| 9 | Состояние Gitea после всех операций | admin read-only снимок **после** побайтно == снимку **до** (repo id/private/ветки/число коммитов/статусы/tree+tree SHA/`main` SHA/пользователи и флаги); с lab-ctl по CA `https://<host>/api/healthz` → **200**, `ssl_verify=0` (TLS без `-k`), `/api/v1/version` по токену → `28.4.0`; без CA → rc 60 (ожидаемый отказ) | **проверено** |

Данные и репозитории исходной Gitea не удалялись и не изменялись. bootstrap нового admin не выполнялся.

### Failed provisioning временной ВМ (платформа A2, не продукт)

Хронология (UTC):

| Время | Событие |
| --- | --- |
| 09:43:52 | create #1 `e2e-c2-gitea-restore-20261206-094348` (m1.2small, ttl 60, idle 30) штатным `a2.py create` — ответ однозначный, rc 0, `state/id` записан сразу, `vm_id`/имя сохранены (0600) до любых проверок |
| 09:44:17 | `a2.py wait`: `active/installing` → **`failed/on`** → rc 2. Read-only 09:44:17–09:45:49 (4 опроса): стабильно `failed/on`, `public_ip` нет, `external-ips` 0, томов 0, поля `error/error_message/fault/task/last_error` — `null`. Console-log: гость поднялся штатно (`multi-user.target`, cloud-init `modules:final`, login prompt), сбоя в госте не видно |
| 09:46:01 | STOP, эскалация ведущему (retry/delete не выполнялись) |
| 09:46:19 | Решение ведущего (A): удалить адресно, независимо сверить, затем **один** повторный create; второй failed → удалить, третьего нет |
| 09:46:20–09:46:41 | `a2.py delete` по известному id → «удалена». Независимая сверка: `GET /servers/<id>` → **404**, по имени 0, томов ВМ в `/volumes` нет, detached 0, ВМ/томов ровно как в baseline (4/4), floating = baseline. До cutoff 10:13Z оставалось 26 мин (> 15) |
| 09:46:48 | create #2 `e2e-c2-gitea-restore-20261206-094646` — rc 0, id сохранён сразу |
| 09:47:12 | `failed/on` снова (~25 с). Факты сохранены (`restore_failed2/`), console-log снят |
| 09:47:27 | Первый `delete` вернул «ВМ прогона не создавалась — удалять нечего»: в каталоге для удаления был `vm_id`, а `a2.py delete` читает `id` (мой дефект оформления каталога). Независимая сверка это **поймала** (`server_by_id: true`, rc 1) — без неё остаток был бы скрыт «успешным» rc 0 |
| 09:47:34 | Повторный `delete` с `id` на месте → «удалена». Независимая сверка: 404 по id, по имени 0, томов нет, detached 0, 4/4 == baseline, floating 0 == baseline |

Причина по данным API (факты, не расследование): у обеих failed-ВМ в `addresses` только приватный адрес `e2e-net` с `is_main: false`,
`private_ip`/`public_ip`/`disk_gb` в записи — `null`, биллинг 3,84 ₽/ч без диска и IP (у работающей `gitea` — 5,38 ₽/ч: диск 0,98 + IP 0,56).
То есть платформа включила гостя, но **не завершила назначение диска/публичного адреса** и перевела запись в `failed`. Квоты на 09:47:45Z
не исчерпаны (`instances 5/100`, `vcpus 12/20`, `ram 22528/71680`, `ssd 160/500`, `floating 0/5`). Параметры запроса (`a2.py create`:
тариф `m1.2small`, `Ubuntu 24.04`, ключ `neral-e2e-test-vm`, сеть `e2e-net`, SG `e2e-ssh`, `extra_disks` 40 ГБ SSD) — те же, что в успешно
прошедших блоках 6–9; код `a2.py` не менялся с `f125e55`. **Это failed provisioning платформы, а не дефект backup/restore и не исчерпание квоты.**
Точный платформенный сбой API не раскрывает; две попытки подряд — вопрос к A2, не к коду.

### Состояние на конец блока (read-only, 09:48:06Z)

- `gitea` — `active/on`, 1 том, 1 внешний адрес; `lab-ctl` — `active/on`. **Временных остатков 0**: обе failed ВМ удалены адресно и
  независимо сверены (по id — 404, по имени — нет, томов/адресов — нет, detached 0); состав проекта == baseline (4 ВМ / 4 тома / floating 0).
  Чужие `e2e-b2-runtime-live7-s-20261206-090535` и `neral-exp-e14-cold` не трогались. `reap` не запускался.
- Новых SG/правил/routes/inventory/SA/DNS — **0**. SG/inventory-файлы не менялись. TTL 60 в комментарии — не очистка: обе ВМ удалены
  штатным `delete` в `finally`-порядке этого же блока.
- На lab-ctl: временный `/tmp/b17_snap.py` (read-only скрипт, без секретов) удалён; секреты lab-ctl не читались и не копировались.
  На gitea: `/tmp` очищен; `/srv/gitea-backup/blk17-20261206T094334Z.tar.gz` (600) и локальная копия на машине разработки (600, вне git) сохранены —
  это **первый реальный backup** постоянной Gitea, его можно использовать для restore в следующем блоке без повторной остановки сервиса.
- Опциональный cookie+60 с эксперимент **не выполнялся** (не вместо backup; время ушло на failed provisioning). `COOKIE_UNVERIFIED` не менялся.

### Дефекты оснастки этого блока (вне продукта, исправлены по ходу; в git не попадут)

- `step_before.sh`: `GITEA_URL` собирался как `https://$GITEA_URL` при уже содержащей схему переменной → `Could not resolve host: https`,
  `healthz=000`. Это была ошибка моей команды, **не** состояние сервиса; повторён корректно в шаге «после» (200).
- Каталог удаления второй failed ВМ: `a2.py delete` читает `<state>/id`, был только `vm_id` → ложное «удалять нечего» при существующей ВМ.
  Поймано независимой сверкой (она обязательна именно поэтому). Вывод для следующих блоков: каталог для `delete` должен содержать `id`.
- `push_file.py`: безусловное присвоение `cmd` после ветвления `if target == "labctl"` перезаписывало ветку (общий `cmd` выполнялся всегда) —
  замечание ведущего; исправлено на `if/else`, chown/права не менялись «наугад», повторный push по тому же пути не выполнялся.

### Стоимость

Новых постоянных ресурсов — 0. Временные: две failed ВМ по тарифу 3,84 ₽/ч (без диска и IP) ≈ 1,5 мин каждая → **< 0,2 ₽** (оценка по тарифу
API, не фактическое списание; при `failed` списание может быть нулевым — по счёту не сверялось). Постоянные `gitea` и `lab-ctl` продолжают
начисляться 5,38 ₽/ч каждая (оценка), суммарно в пределах потолка #12 ≤ 1000 ₽.

### Защищённые доказательства (вне git, `~/.local/state/neral/c2-live11-DU8jLJXg/blk17/`, dir 0700 / files 0600)

`egress17.json`, `hostkey17.json`, `preflight.json`, `baseline.json`, `{gitea,labctl}_server_raw.json`, `{gitea,labctl}_{volume,external_ip}_ids.json`,
`restore_failed1/` и `restore_failed2/` (`id`, `vm_id`, `vm_name`, `server_raw.json`, `volume_ids.json`, `external_ip_ids.json`, `verify_absent.json`),
`create_failed.json`, `final_check.json`, `backup.tar.gz` (600, вне git), `logs/` (`before.raw`, `backup.raw`, `after_masked.out`,
`verify_absent_failed{1,2}.out`, `restore{,2}_console.txt`), скрипты `*.py`/`*.sh`, `t_start`. Секретов (токен/пароль/cookie/Basic) в артефактах нет —
проверено grep по паттернам `Authorization:`/`i_like_gitea=`/`password=`: 0 файлов; IPv4 — только в protected raw/known_hosts/ip-файлах и console-логах.

**Не проверено:** restore на отдельной пустой ВМ и совпадение repo/SHA после restore (NFR-07 — критерий остаётся открытым); `rehost.sh` живьём;
устойчивость запрета cookie через минуты по распознанной сессии (блок 16); цена по фактическим списаниям. **Следующий шаг:** отдельный блок
restore по тому же архиву (или свежему backup), когда платформа A2 снова создаёт ВМ; перед create — read-only проверка успешности provisioning
других задач стенда, при повторном `failed` — не тратить create, эскалировать владельцу для обращения в A2.
