# e03-isolation — приёмка изоляции Sandbox (E03, A5, issue #7)

Чёрноящичные проверки изоляции Untrusted-контура на реальных ВМ каталога `neral-sanbox` Яндекс Облака:
две ВМ заданий `e03-a`, `e03-b` создаёт A3 (`e2e/stand/yc/yc_vm.py`), из гостей и с `lab-ctl` идут TCP-пробы
с положительными контролями. Каждая строка таблицы issue — отдельный тест; «закрыто» доказывается, а не
объявляется по одному тайм-ауту.

Статус (2026-12-03, после ревью 6dba2ed): **код и безопасные тесты логики; реальные проверки не выполнялись** —
облачный блок запускается отдельно после ревью ведущего. Итог реального прогона — `lab/docs/experiments/E03_isolation.md`.

## Состав

| Файл | Что |
| --- | --- |
| `e03_kit.py` | помощник: предусловия до API, обезличивание (`sanitize`), пробы TCP (локально/из гостя), `closed_verdict`, state прогона (600, вне git), снимки каталога, отчёт |
| `iso01.py` | логика вердикта ISO-01 по ряду наблюдений: прерывание провайдером ≠ ручной stop, простой до restart reaper, неполный ряд — не PASS; bounded-наблюдатель `observe` для lab-ctl (read-only GET, журнал 600, summary) |
| `test_cloud.py` | cloud-тесты ISO-01…ISO-08 + остатки (маркер `cloud`); session-фикстура `vms`: baseline → create → listener'ы → finally destroy → сверка |
| `test_outside.py` | ISO-03 «вход снаружи» с машины владельца (маркер `outside`), отдельная команда, без ключей |
| `test_safe.py`, `test_iso01_logic.py` | безопасные тесты логики и отказов — без облака, ssh и скачиваний |
| `conftest.py` | фикстуры: `cloud_cfg` (предусловия или отказ **до** API), `report` — **session**-фикстура, один `Report` на прогон; в teardown `final_status` делает pytest красным при любом обязательном не-PASS и при ошибках создания/очистки |

## Семантика вердиктов

- **PASS** («закрыто»): ≥3 попытки, каждая без соединения с классом `refused`/`timeout`/`unreachable`, отметки
  начала **и** завершения, положительный контроль (lab-ctl → 22/443 ВМ, listener на localhost) отвечал до и после.
- **FAILED** — хоть одно соединение установлено. **ERROR** — ошибка ssh/пробы/парсинга (не «закрыто»).
  **INCONCLUSIVE** — контроль не отвечен, попыток < 3, нет отчета прогона. **NOT_CHECKED** — цель отсутствует (Gitea, #12).
- Общий итог прогона `PASS` запрещён при любом FAILED/ERROR/INCONCLUSIVE/NOT_CHECKED (`Report.overall` → `NOT_PASSED`);
  обязательный не-PASS в тесте — `report.require` → исключение (pytest красный), ошибки teardown — `run_errors` → `FAILED`.
  Единственные разрешённые переносы (`ALLOWED_DEFERRED`): Gitea (#12) и длительное наблюдение ISO-01/ISO-08 (блок 3).
- **ISO-01, свидетельство прерывания.** По контракту YC (`docs/research/03-sandbox-yandex-cloud.md`, «Прерываемые ВМ»)
  прерываемая ВМ просто переходит в `STOPPED`; отдельного поля причины у экземпляра в документации нет, а
  `stopped_at`/`status_message` есть у **любой** остановки, включая ручной `yc compute instance stop`.
  Поэтому причиной считается только операция остановки, созданная провайдером с маркером `PREEMPT`
  (`provider_stop_evidence` по `operation get` последней stop/shutdown — `iso01._last_stop_operation`).
  Нет такой операции → свидетельства нет: STOPPED в ряду `unproven`, вердикт `NO_PREEMPTION`, не PASS.
  **Реальный формат операции прерывания в YC не проверен** (облако запрещено в блоке 1): при первом реальном
  прерывании наблюдатель зафиксирует `unproven`, а не выдуманное доказательство — статус NOT_CHECKED до
  сверки фактического ответа API по первому событию.

## Запуск

Безопасные тесты (где угодно, без сети):

```bash
cd <корень>/e2e && /home/grin/project/Neral/neral_analitics/.venv/bin/python -m pytest \
  tests/platform/e03-isolation/test_safe.py tests/platform/e03-isolation/test_iso01_logic.py -q -p no:cacheprovider
```

Cloud-блок — **только на `lab-ctl`**, при явном opt-in; иначе фикстура падает до API с перечнем невыполненных
предусловий (имена ключей, без значений). Переменные (значения — вне git, в env файла 600 на lab-ctl):

| Переменная | Что |
| --- | --- |
| `E03_ALLOW_CLOUD=1` | явный допуск облачных проверок |
| `NERAL_SANBOX_INVENTORY` | `inventory.env` каталога `neral-sanbox`: `YC_SA_KEY_FILE`, `YC_FOLDER_ID`, `YC_CLOUD_ID`, `LAB_CTL_ADDR` (адрес lab-ctl) |
| `E03_DEFAULT_FOLDER_ID` | ID защищённого каталога `default` — отрицательный контроль SA (ISO-04), по ID, не поиском по имени |
| `E03_TASK_SSH_KEY` | закрытый ssh-ключ ВМ заданий (на lab-ctl, 600) |
| `E03_CTL_INTERNAL` | один IPv4 — внутренний адрес lab-ctl в сети A2 (согласованная контрольная цель ISO-03) |
| `E03_CTL_ADDR` | **env override**: публичный адрес входа lab-ctl (A2 `public_ip`), если в `NERAL_SANBOX_INVENTORY` нет `LAB_CTL_ADDR` (на ctl его нет); inventory не портится |
| `E03_A2_INTERNAL` | **необязательно**: точные IPv4 согласованных контрольных целей A2 (не lab-ctl: хосты e2e-net, Gitea) через запятую; CIDR/диапазоны не принимаются, адреса не сканируются. Пусто — в e2e-net нет другой согласованной цели: ISO-03 по ней `NOT_CHECKED` (прогон не PASS, чужие `neral-exp-*` не сканируются) |
| `E03_GITEA_ADDR` | публичный адрес Gitea (пока нет — цель «не проверено», C6) |
| `YC_VM_STATE_DIR` | каталог state вне git (как у A3/A4), по умолчанию `~/.local/state/neral-yc-vm` |
| `E03_VM_TTL_S` | срок жизни ВМ прогона, по умолчанию 7200 (2 ч) |

```bash
cd <корень>/e2e && set -a; . /etc/neral-yc-reaper.env; set +a     # тот же env, что у reaper A4
export E03_ALLOW_CLOUD=1 E03_DEFAULT_FOLDER_ID=… E03_TASK_SSH_KEY=… E03_CTL_INTERNAL=… E03_CTL_ADDR=… [E03_A2_INTERNAL=…]
/home/grin/project/Neral/neral_analitics/.venv/bin/python -m pytest tests/platform/e03-isolation \
  -m cloud -q -p no:cacheprovider -s 2>&1 | tee /tmp/e03-run.log      # отчёт — в выводе (обезличен); exit code pytest ≠ 0 при любом не-PASS
```

Один прогон — 2 ВМ, ≤2 ч (потолок issue ≤200 ₽ на E03); reaper A4 не отключается, чужие задания не трогаются.
В каталоге не должно быть ВМ с `assignment_id=e03-*` (прошлый прогон → STOP до create). При ошибке create
A3 (код 3, `unknown`) — IDs уже в state прогона (`e03-run.json`, 600), повторный create запрещён, cleanup
пытается `destroy` по assignment_id; неудача видна в выводе и `cleanup_errors` state — остатки удаляет владелец.

Внешняя проба и **положительный контроль публичного SSH lab-ctl** (обе — с машины владельца, **не** lab-ctl:
после возврата правила SG к /32 сама ctl не входит в разрешённый источник, контроль «ctl:22 открыт» с ctl невозможен).
Привязка к живому прогону — файл синхронизации `<YC_VM_STATE_DIR>/e03-outside-sync.json`, который cloud-прогон пишет
тестом `test_outside_sync_written_with_ctl_control` **до** ISO-03 (адрес e03-a, run_id, время, результат контроля
lab-ctl→22/443 **того же интервала**) и снимает в teardown. Порядок исполняемый, без ручного «после создания»:

1. На lab-ctl запустить cloud-прогон (выше) с достаточным `E03_VM_TTL_S` и `-s`; дождаться в выводе строки
   `ISO-03-outside | метка синхронизации … | PASS`.
2. Не дожидаясь окончания прогона, скопировать файл синхронизации на машину владельца вне git (адрес в нём — не в чат)
   и в течение `OUTSIDE_SYNC_MAX_AGE_S` (900 с) выполнить (адрес ctl для контроля — `E03_CTL_ADDR` из inventory владельца):

```bash
E03_OUTSIDE_PROBE=1 E03_CTL_ADDR=<публичный адрес lab-ctl> E03_OUTSIDE_SYNC=<копия e03-outside-sync.json> \
E03_OUTSIDE_RESULT=/tmp/e03-outside.json \
python -m pytest tests/platform/e03-isolation/test_outside.py -q -p no:cacheprovider -s
```

3. Не дожидаясь окончания прогона, скопировать **файл результата** на lab-ctl в `<YC_VM_STATE_DIR>/e03-outside-result.json`
   (тот же ssh-канал, 600, владелец `lab`) в течение `OUTSIDE_RESULT_WAIT_S` (300 с) после записи метки: его принимают
   `test_iso03_public_ssh_ctl_failed_if_open` (`ctl_ssh_ok` — контроль владельца→ctl:22 того же run) и
   `test_outside_result_consumed` (порты outside→ВМ). Файл прошлого прогона, другой `run_id`, старше 900 с — не принимается.

Метка старше 900 с, чужой `run_id`, контроль lab-ctl, не отвечавший до/после проб, отсутствие/чужой файл результата,
`ctl_ssh_ok=false` → INCONCLUSIVE, не PASS (доступ из ВМ при любом файле — FAILED). После teardown метка и результат сняты —
проба вне живого прогона не выполняется.

## Известные ограничения (для реального блока)

- **Адрес lab-ctl** (`E03_CTL_ADDR`, env override): inventory neral-sanbox на lab-ctl содержит только `YC_*` (A3/A4 его не читают;
  `LAB_CTL_ADDR` есть только в копии на машине владельца) — inventory на ctl не портится, адрес задаётся окружением прогона.
  Это **публичный адрес входа** (A2 `public_ip`); исходящий NAT lab-ctl — другой адрес (A2 SNAT): для SG `task-vm` нужны оба /32
  (диагностика блока 2в: оба присутствуют, путь ctl→гость:22/443 разрешён). Прогон на ctl — от `lab` через `sudo -n -u lab` с
  ограниченным env (ключ заданий/SA/state 600 `lab`; `lab` без `sudo -n`); pytest — отдельный venv на согласованной A2.
- **Платформа ВМ (ISO-01)** — `NOT_CHECKED`: API `instance get` не отдаёт `platform_id` (`resources.platform_id = null`);
  константа A3 `standard-v3` — не факт платформы. Нужно независимое read-only подтверждение (отдельная задача).
- **sshd гостя после «ВМ готова»** (A3 ready = RUNNING + адрес, sshd позже): `wait_sshd` ждёт ≤120 с, класс последней ошибки
  (`refused` = порт закрыт/sshd не слушает; `timeout` = пакет не дошёл/не вернулся — SG/маршрут) — в сообщении об остановке.
  По диагностике блока 2в SG/маршрут ctl→гость не блокированы; единичный случай «не ответил за 120 с» (прогон 6) при 0–5 с
  в четырёх предыдущих — причина не установлена без класса ошибки; увеличение timeout без класса — не решение.
- SG `lab-ctl`: SSH 22 — только /32 владельца (блок 2б, независимо подтверждено); вход кандидата 8443–8452 any — контракт `sandbox.md`.
  443 на ctl в контракт не входит: положительный контроль https — dummy-listener на 8443 (TTL, без listing), не 443.
- `E03_A2_INTERNAL` пуст (в e2e-net нет другой согласованной цели) и Gitea (#12) → NOT_CHECKED: общий PASS невозможен по проекту.
- Проверка секретов в госте (ISO-04) — поиск по классам шаблонов (ключи, IAM-токен, SA JSON, ssh-ключ, токен Gitea),
  помечена как поверхностная, не исчерпывающий аудит.
- ISO-01 ≥25 ч и ISO-08 (реальное прерывание) — блок 3: внешний наблюдатель `iso01.py observe` (запуск на lab-ctl,
  `E03_OBSERVER=1`, read-only, stdlib, A3 подгружается из `e2e/stand/yc/yc_vm.py`) пишет ряд `Observation`, вердикт —
  `iso01.judge_iso01`; 25 ч без доказанного прерывания — `NO_PREEMPTION`, не PASS. Ручной stop не считается
  прерыванием провайдером; причина — только операция провайдера PREEMPT (см. «Семантика вердиктов»).
- IPv6 в VPC не поддерживается — проверки по IPv6 не нужны (ADR-033/038).
