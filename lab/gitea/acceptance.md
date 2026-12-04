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
