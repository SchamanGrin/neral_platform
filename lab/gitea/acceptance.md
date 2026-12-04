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

**Вывод:** причина `ready` timeout **не доказана** без живой ВМ. Сеть, образ, ключ, пользователь, endpoint исключены как
причина (совпадают с работающей lab-ctl). Остаются непроверяемые без ВМ: (а) SG на порту ВМ в момент `active/on`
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

### Следующий минимальный эксперимент (по решению ведущего/владельца, не выполнен)

Один create тем же телом, но `ready` с диагностикой вместо `/dev/null`: `ssh -vvv -o ConnectTimeout=10` с записью
`stderr` в `STATE/ssh.log` (маскируемый), `GET /servers/{id}/firewall` и `/external-ips` сразу после `active/on`,
`GET /servers/{id}/console-log` (endpoint подтверждён OpenAPI, код 200 на lab-ctl) через 60/180 с — отличает
«sshd не поднялся» (cloud-init) от «DNAT/SG» (TCP RST/timeout). Без изменения SG. Стоимость ≈0,9 ₽ за 10 мин.

### Ограничения

- Публичные docs A2 из этой среды недоступны (curl без ответа); использована выгрузка OpenAPI в защищённом каталоге.
- Консоль/log живой ВМ не читались — ВМ удалены; на lab-ctl не читались (чужая ВМ, только код ответа).
- «SG на порту ВМ в момент active/on» и готовность гостя — признаки недоступны без живой ВМ.
