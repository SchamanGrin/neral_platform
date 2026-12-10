# yc — клиент lifecycle ВМ заданий Sandbox (Яндекс Облако)

A3, эпик BI Lab (#1). `yc_vm.py` — минимальный клиент облака Sandbox (каталог `neral-sanbox`), тот же
набор команд, что `e2e/stand/a2/a2.py`; Trusted-стенд A2 остаётся на `a2.py` и здесь не используется.
Спека и решения — `lab/docs/sandbox.md` («Минимальный контракт lifecycle»), `lab/docs/decisions.md`
(ADR-033…039), issue #5. Реальная (платная) проверка — отдельный блок облачной приёмки после ревью.

## Команды

```bash
python3 -I yc_vm.py create <assignment_id> <vm_deadline> [--zone ru-central1-a] [--mode legacy|review-retained]
python3 -I yc_vm.py status <assignment_id>    # статус (state + API), без изменений, без адреса в выводе
python3 -I yc_vm.py start <assignment_id>     # legacy: STOPPED до vm_deadline; review: только phase active
python3 -I yc_vm.py finish <assignment_id>    # review: сдача — awaiting_review, STOPPED, диски сохранены
python3 -I yc_vm.py review-start <assignment_id>  # review: запуск среды проверки (без candidate-доступа)
python3 -I yc_vm.py destroy <assignment_id>   # удалить ВМ, дождаться 404; review: только после finish
python3 -I yc_vm.py list                      # все ВМ каталога с метками и остатком
```

- `assignment_id` — 1–57 символов `[a-z0-9-]` (строчными), начинается и кончается буквой/цифрой: имя ВМ
  `task-<assignment_id>` должно соответствовать ограничениям YC (до 63 символов, только строчные латинские
  буквы, цифры и дефис, начинается с буквы и кончается буквой/цифрой; точка и подчёркивание не допускаются).
  `vm_deadline` — абсолютное unix-время (UTC), срок **удаления** ВМ (не срок сдачи задания; это забота C5/BI
  Lab); create с истёкшим deadline отклоняется.
- Зона задаётся флагом `--zone` (по умолчанию `ru-central1-a`, запасная `ru-central1-d`; допустимы
  только зоны реально существующих подсетей `default`: `a`, `d`, `e`, `f` — ADR-038).
- Имя ВМ — `task-<assignment_id>`, атомарно с созданием вместе с метками
  `lab=assignment`, `assignment_id=<id>`, `vm_deadline=<unix>` (в YC `name`/`labels` идут в `Instance.Create`;
  подход A2 с постфактум-метками здесь не переносится).

## Сдача и проверка: managed `review-retained` (#42)

Явный opt-in для Lab: `create ... --mode review-retained` (legacy A3/A4 без флага не меняется). В этом
режиме аргумент create — `candidate_deadline` (конец работы кандидата), а не срок удаления; в метках
облака `lifecycle=review-retained`, `phase`, `candidate_deadline` (доверенный controller — источник
истины для reaper, состояние внутри sandbox не учитывается).

- `finish` — сдача: сначала метка `awaiting_review`, затем STOPPED (диски сохраняются, публичный адрес
  убирается из state). Повтор безопасен: `awaiting_review` + RUNNING допроводит остановку.
  `review_running`/`destroying`/неизвестная фаза — отказ, среда не прерывается молча.
- `review-start` — только после сдачи: метка `review_running`, затем START; candidate-доступ эта
  команда не возвращает (Gitea/вход/автодеплой закрыты отдельно, в `lab/scripts/lab_lifecycle.py`).
- `destroy` — отдельная ручная команда после сдачи: метка `destroying` → delete → `destroyed`; в фазе
  `active` отказ. Доступ кандидата не восстанавливается.
- `start` (legacy-команда) для managed ВМ допустим только в фазе `active` (восстановление после
  прерывания); иначе — только `review-start`.

## Неоднозначные состояния (код 3, `unknown`)

Всё, что не доказало отсутствие ВМ, даёт `unknown` и **запрещает повторный Create** (иначе возможен
дубль): потеря ответа Create (таймаут yc, не-JSON, вылет CLI), ошибка операции create при
существующей ВМ, таймаут ожидания RUNNING, потеря ответа start. Любой следующий `create` при
`unknown`/`creating` без подтверждённой ВМ — снова `unknown`. `failed` (Create отвергнут с
доказанным отсутствием ВМ) тоже переводится в `unknown` при повторном запуске: после отказа
ресурсы могли освободиться, но метки прошлой попытки уже могли уйти — сверка дешевле дубля.

## Параметры ВМ (фиксированы, #5 / ADR-034/039)

`standard-v3`, 2 vCPU 100% / 8 ГБ, прерываемая (`--preemptible`), загрузочный network-ssd 40 ГБ из
семейства `ubuntu-2404-lts` публичного каталога `standard-images` (фактический `image_id` получается
`get-latest-from-family` **до** Create и передаётся как `image-id` — state фиксирует именно тот образ,
из которого ВМ реально создана; `auto-delete=true` — диски удаляются вместе с ВМ), один интерфейс
в подсети зоны (`subnet-id` — реальный ID из `vpc subnet list`), one-to-one NAT IPv4 (динамический),
группа безопасности `task-vm` по **ID** (yc принимает ID, не имена; `default-sg` не используется
никогда), **без** `service-account-id`; `metadata-options`: `gce-http-token=disabled`,
`aws-v1-http-token=disabled`, `aws-v2-http-token=disabled`, `gce-http-endpoint=enabled`;
`user-data` — cloud-init без секретов: публичный ssh-ключ ВМ заданий и административные права
платформенного `ubuntu` (`sudo: ALL=(ALL) NOPASSWD:ALL`, `groups: [sudo]`, `lock_passwd: true`).
Явная запись `users:` не наследует sudo образа — без этих полей гость не мог выполнить `shutdown -c`
(PR #27, блок 4). Образ, metadata-options, сеть и метки не меняются.

Сеть, подсеть и группа читаются перед Create (`vpc network/subnet/security-group list` — единственная
сеть `default` каталога ADR-038, её подсеть зоны, группа `task-vm` той же сети); нет/неоднозначно —
отказ до Create.

## Окружение

| Переменная | Что задаёт |
| --- | --- |
| `NERAL_SANBOX_INVENTORY` | путь к `inventory.env` (по умолчанию `devops/servers/neral-sanbox/inventory.env` основной копии): `YC_SA_KEY_FILE`, `YC_FOLDER_ID`, `YC_CLOUD_ID` |
| `YC_VM_STATE_DIR` | каталог state вне git (по умолчанию `~/.local/state/neral-yc-vm`); каталог внутри рабочей копии git отклоняется — в state есть публичный адрес ВМ |
| `TASK_VM_SSH_PUBKEY` | публичный ключ ВМ заданий (по умолчанию файл `task_vm_id_ed25519.pub` рядом со скриптом) |

Ключ SA — файл 600 на машине, откуда идёт управление (`lab-ctl` или машина владельца), путь — через
inventory.env, значение не коммитится (см. `devops/servers/neral-sanbox/inventory.env.example`; там же —
порядок выдачи ключа владельцем). SA `lab-ctl` с ролями `compute.editor`, `vpc.publicAdmin`,
`vpc.securityGroups.admin` на каталог `neral-sanbox`, без ролей IAM. Клиент — `yc` CLI 1.29.0
(`--format json`), вся работа через изолированный временный `HOME` (как `infra.py`: конфиг —
`<HOME>/.config/yandex-cloud/`, конфиг владельца не читается и не меняется, каталог удаляется в finally).

## State

`<YC_VM_STATE_DIR>/<assignment_id>.json`, права 600 с первого файла (mkstemp + fsync + rename;
новый каталог 700; существующий принимается только с нашим владельцем и без доступа group/other —
права чужого каталога не меняются), вне git: путь разрешается (symlink, `..`) и каталог внутри
рабочей копии git отклоняется до обращения к API (в state есть публичный адрес ВМ). Поля:
`vm_id`, `name`, `zone`, `created_at`, `vm_deadline`, `status`,
`public_ip` (только здесь, не в логи), `image_id`, `operation_id`, `last_error`. Запись атомарная;
все известные идентификаторы (vm_id и operation_id — оба сразу, только один из них — тоже)
сохраняются единым сохранением до ожидания операции — state переживает падение процесса между
шагами, известный ID не теряется даже при неполном/пустом ответе (исход — unknown). Ошибка
не стирает state; ошибка записи state — отдельное сообщение в stderr, состояние не выдаётся
за записанное. Пустой/не-объект ответ start/destroy — безопасный отказ unknown/destroying
без трейсбека; операция delete, завершившаяся ошибкой, сообщает категорию (не только
«ВМ не исчезла»).

Изменяющие команды (`create`/`start`/`destroy`) выполняются под `flock` на assignment: конкурентные
запуски выстраиваются в очередь, а не теряют state друг у друга.

Статусы: `creating`, `ready`, `stopped`, `unknown`, `destroying`, `destroyed`, `failed`.

## Коды выхода

| Код | Смысл |
| --- | --- |
| 0 | успех |
| 1 | отказ без побочных эффектов (нет ВМ/квота/просрочена) |
| 2 | ошибка с остатками (список в stderr, без IP) |
| 3 | `unknown` — ручная сверка; **повторный Create запрещён** до её исхода |

## Безопасное восстановление `unknown`

1. `status <assignment_id>` — что в state и что видит API (статусы провайдера `RUNNING`/`STOPPED`/…).
2. `list` — все ВМ каталога с метками: найти свою по `assignment_id`.
3. Ровно одна ВМ по метке `lab=assignment` + `assignment_id` в каталоге `neral-sanbox` → `create` усыновит
   её (допишет недостающие метки, `vm_id` в state) → `start`/`destroy`. Ноль или больше одной → не создавать
   повторно: разобрать вручную (reaper A4 трогает только ВМ со своими метками; чужие не удаляются
   никогда). ВМ с чужими метками (`lab` не `assignment`, чужой каталог) не усыновляется и не меняется.
4. После ручного решения (например, ВМ удалена владельцем) — `destroy` допишет `destroyed` в state.

Отказ по квоте/ресурсам допускает попытку в запасной зоне **только после доказанного отказа без ВМ**
(запрос Create или его операция завершились `ResourceExhausted`/`not enough resources`, ВМ не
создана), не по неоднозначному таймауту. Код ошибки операции — числовой (`google.rpc.Status`,
8 = ResourceExhausted) либо словесный — распознаются оба.

## Безопасный вывод

В stdout/stderr не попадают: публичный адрес ВМ, ID ВМ/дисков/образов/операций, ID каталога и облака,
пути ключа и inventory, сырой stderr `yc`. Ошибка CLI — команда, код выхода и код gRPC
(`ResourceExhausted` = квота/ресурсы). Печатаются только assignment_id, имя ВМ, зоны, статусы.

## Подготовка ssh для облачного блока (не в этом блоке)

Закрытый ключ ВМ заданий хранится на `lab-ctl` (вне git, 600); публичная часть — в
`task_vm_id_ed25519.pub` рядом со скриптом (или путь в `TASK_VM_SSH_PUBKEY`) и попадает в `user-data`.
Создать пару можно на `lab-ctl`: `ssh-keygen -t ed25519 -f ~/.ssh/task_vm_id_ed25519 -N ''` (приватную
часть не копировать в worktree). Проверка `ssh` с `lab-ctl`/машины владельца — в блоке облачной приёмки;
группа `task-vm` пускает 22/443 только с адреса `lab-ctl`.

**Граница ключа администратора.** Task key — это административный вход в гостевые ВМ: `ubuntu` в госте
имеет passwordless sudo (см. `user-data` выше). Ключ даёт полный контроль над ВМ задания, поэтому:
закрытая часть живёт только на `lab-ctl` (600, пользователь `lab`); им пользуется только платформа
(reaper, приёмка) для операций жизненного цикла — `shutdown`, диагностика; **кандидат его не получает**
ни через ВМ, ни через задание — ключ кандидата и доступ кандидата в гостя это отдельный механизм.
SA `lab-ctl` в госте по-прежнему нет (Create без `service-account-id`), т.е. административный вход
в гостя не даёт прав на облако. Утрата task key компрометирует только текущие ВМ заданий до их
deadline — при подозрении пара перевыпускается на `lab-ctl` (см. «Восстановление после потери lab-ctl»).

## Reaper (A4, #6): перезапуск, удаление по deadline, лимит

`reaper.py` — внешний цикл поверх этого клиента: systemd timer запускает `reap` раз в минуту на lab-ctl.
Правила по ВМ каталога `neral-sanbox`:

- метка `lab=assignment` + разборчивый `vm_deadline`: `now >= deadline` → destroy через `yc_vm destroy`
  (даже STOPPED); STOPPED до срока → `yc_vm start`, адрес перечитывается в state; наша ВМ обрабатывается
  под assignment-блокировкой A3 (`.<assignment_id>.lock`, flock) — от свежей проверки владения и
  актуального deadline до записи результата, конкурентные CLI-команды не теряют state;
- start отклонён по ресурсам (ResourceExhausted): серия подряд неудачных циклов на ВМ; после
  `YC_REAPER_MAX_STOPPED_STREAK` (по умолчанию 10) подряд — диагностический статус `stopped_unavailable`
  в `status` (код 1), но попытки start **продолжаются до deadline**; успешные start/destroy сбрасывают
  серию;
- после успешного start — необязательный хук: shell-команда из `YC_REAPER_IP_HOOK`, адрес и задание в env
  `NERAL_VM_PUBLIC_IP`/`NERAL_ASSIGNMENT_ID` (сейчас хук не задан); ошибка хука — код 2 прохода, но вызов
  **повторяется в следующих циклах**, пока успешная доставка не зафиксирована (`hook_ip` в state reaper);
  адрес и вывод хука в логи/вывод не попадают;
- без нашей метки: остаток — ВМ с именем `task-*` **или безымянная** (потерянный ответ Create, ADR-035)
  старше `AGE_ORPHAN_S` (600 с) → адресное delete: свежий GET с **явной** перепроверкой критерия остатка
  (нет метки `lab`, имя `task-*`/безымянная, возраст, наш каталог) — ВМ, получившая между list и GET
  метку `lab=assignment` (даже с истёкшим deadline), удаляется только через A3 под assignment-блокировкой,
  с явной чужой `lab` — не трогается; `vm_id` — в `rs[ORPHANS_KEY]` state reaper **до** запроса delete,
  `operation_id` — той же записью и не затирается пустым ответом на повторе; после delete —
  подтверждение GET NOT_FOUND и снятие записи; неполные ответы/ошибки — не успех, ID не теряются,
  удаление повторяется; с именем не `task-*` (Gitea и др.) и явными чужими lab-метками — не трогаются
  и показываются в `status`;
- `assignment_id` из меток облака — недоверенный ввод: проверяется по правилу имени ВМ YC (то же, что
  `check_aid` A3) **до** формирования путей state/lock; недопустимый id с `lab=assignment` — ошибка
  `status`/`reap` (код 1), ВМ не трогается;
- наши метки с неразборчивым `vm_deadline`/`created_at` — ошибка в `status`/`reap` (код 1),
  безопасного удаления нет;
- `lifecycle=review-retained` (managed, #42): решение только по метке и фазе облака. `awaiting_review`,
  `review_running`, `destroying` — reaper ничего не делает (не стартует STOPPED, не удаляет по сроку);
  `active` до `candidate_deadline` — STOPPED восстанавливается как прерывание провайдера; `active`
  после срока — ошибка без удаления и без start; неизвестная/отсутствующая фаза или неразборчивый
  `candidate_deadline` — fail closed (код 1, ВМ сохранена). Сдачу по сроку выполняет не reaper, а
  per-assignment timer `neral-lab-lifecycle@` на `lab_ctl` (`lab_lifecycle.py deadline`: полный `finish`,
  stop с сохранением дисков, никогда delete; ошибки — journal и повтор тиком ограниченно). Legacy-ВМ
  без метки `lifecycle` идут по прежним правилам `vm_deadline`.

`reaper.py status`: все ВМ каталога, остаток до deadline, счётчики наблюдённых STOPPED/рестартов
(ручной stop не доказывает прерывание провайдером — ISO-01 проверяется отдельно), ошибки, последний
успешный reap. Код 1 — при stale-успехе, **текущих ошибках** (`last_error` reaper/per-assignment,
не снятых успехом), `stopped_unavailable`, незакрытых orphan-удалениях или недоставленном адресе —
даже если `last_success` свежий: последние ошибки не маскируются. Контракт предупреждения для CLI
`lab` (C5): каждый вывод CLI печатает предупреждение при ненулевом коде этой команды. Heartbeat гостя
не используется.

Лимит ВМ (в `yc_vm.py`): свежий `create` отвергается (код 1) при `YC_VM_MAX_INSTANCES` (по умолчанию 3)
**всех** ВМ каталога независимо от клиента/гостя; проверка лимита и отправка Create — под общей
межпроцессной блокировкой create (`.create.lock`), параллельные create разных заданий не обходят лимит;
усыновление уже имеющейся своей ВМ и start/destroy лимит не проверяют.

State reaper — `<YC_VM_STATE_DIR>/.reaper.json` (600), журнал — `reaper.log` (600), оба в каталоге
state 700 вне git; счётчики/ошибки per-assignment вложены в `rs[<assignment_id>]`; `last_success`
обновляется только при полном успехе прохода. Повтор `reap` безопасен; перекрывающиеся запуски
сериализованы flock-ом на весь проход; для нашей ВМ внутри прохода дополнительно держится
assignment-блокировка A3. Коды выхода reaper: 0 — чисто; 1 — ошибки правил (stale, серия
ResourceExhausted, неразборчивые метки); 2 — cleanup/state/hook (остатки/недостоверный state).

### Установка на lab-ctl

```bash
# 1. Файлы: e2e/stand/yc/{yc_vm.py,reaper.py,task_vm_id_ed25519.pub} — например, в /opt/neral/e2e/stand/yc
#    (скрипты и публичный ключ заданий; закрытый ключ заданий и реквизиты остаются на lab-ctl)
# 2. Реквизиты: /etc/neral-yc-reaper.env (600, root) — тот же состав, что inventory.env:
#    NERAL_SANBOX_INVENTORY=/devops/.../inventory.env  (или значения YC_* напрямую)
#    YC_VM_STATE_DIR=/var/lib/neral-yc-vm               # вне git; создастся 700 автоматически
#    при необходимости: YC_REAPER_IP_HOOK, YC_VM_MAX_INSTANCES
# 3. Пользователь без sudo — тот же `lab`, что и для ssh-ключа заданий (devops/servers/lab-ctl/setup.sh):
#    скрипты /opt/neral/e2e/stand/yc — root:root 644/755, state принадлежит lab.
id lab                                   # отсутствует → сначала setup.sh lab-ctl
# 4. Юниты + drop-in User=lab (юнит в репозитории без User= — работает от root; drop-in обязателен):
sudo cp neral-yc-reaper.service neral-yc-reaper.timer /etc/systemd/system/
sudo install -d -m 0755 /etc/systemd/system/neral-yc-reaper.service.d
printf '[Service]\nUser=lab\nGroup=lab\n' | sudo tee /etc/systemd/system/neral-yc-reaper.service.d/10-user.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now neral-yc-reaper.timer
systemctl show neral-yc-reaper.service -p User -p Group     # ожидается User=lab Group=lab
# 5. Проверка:
sudo systemctl start neral-yc-reaper.service && journalctl -u neral-yc-reaper.service -n 20
sudo -n -u lab env HOME=/home/lab python3 -I /opt/neral/e2e/stand/yc/reaper.py status   # код 0 — свежий успешный reap есть
# Снятие: sudo systemctl disable --now neral-yc-reaper.timer && sudo rm -r /etc/systemd/system/neral-yc-reaper.{service,timer} /etc/systemd/system/neral-yc-reaper.service.d
```

`reaper.py` без `EnvironmentFile` (запуск вручную не от systemd, без `NERAL_SANBOX_INVENTORY`) завершается
с кодом 2 до обращения к облаку — для ручного запуска подхватите env: `set -a; . /etc/neral-yc-reaper.env; set +a`
от root, затем `sudo -n -u lab ...` с передачей `NERAL_SANBOX_INVENTORY`/`YC_VM_STATE_DIR`/`TASK_VM_SSH_PUBKEY`.

### Восстановление после потери lab-ctl

State reaper живёт только на ВМ (`/var/lib/neral-yc-vm`, 600/700), резервной копии вне её нет. После
утраты/пересоздания lab-ctl: (1) `ctl-create`/`ctl-wait` + `setup.sh` (devops/servers/lab-ctl/README.md);
(2) сгенерировать на новой ВМ новую пару ключа заданий (`ssh-keygen` от `lab`, закрытая часть не покидает
ВМ) и положить её публичную часть в `task_vm_id_ed25519.pub` рядом со скриптами — прежняя пара утрачивается
вместе с ВМ; (3) перенести штатным защищённым каналом существующий ключ SA `lab-ctl` и реквизиты
(раздел «Подготовка ssh», `inventory.env`); (4) шаги 1–5 выше. Известные ID ВМ прошлой установки теряются:
до первого `reap` сверьте каталог `yc compute instance list` — ВМ с метками `lab=assignment` старше
`vm_deadline` будут удалены по меткам, `task-*`/безымянные без меток — по возрасту (600 с), остальные не
трогаются. Проверить после восстановления: `systemctl show -p User`, `list`, `status` (код 0), остатки 0/0/0.

### SSH lab-ctl с любого адреса — только тестовое исключение

Штатно ingress tcp 22 группы `lab-ctl` — один `/32` владельца (`LAB_CTL_SSH_FROM`). На время облачной
приёмки A2–A4 владелец разрешил для **тестовой** lab-ctl в Neral_test правило `LAB_CTL_SSH_FROM=0.0.0.0/0`
(вход только по ключу; password и root login запрещены setup.sh). Это исключение не распространяется на
группу `task-vm` (22/443 только с lab-ctl) и на любые production-машины; production-пилот не запускать,
пока правило не возвращено к `/32` (повторный `ctl-infra` приведёт группу к значению из inventory).

Права: минимальные — ключ SA `lab-ctl` с ролями на `neral-sanbox` (как у A3), env-файл 600, state
700/600, никаких новых сетевых правил (правила `task-vm` не меняются и ctl-infra/infra.py apply
в A4 не запускается). Реальные реквизиты в репозиторий не включаются.

## Тесты (локальные, без облака)

```bash
cd <корень>/e2e && /home/grin/project/Neral/neral_analitics/.venv/bin/python -m pytest \
  tests/platform/lab-sandbox -q -p no:cacheprovider
```

Приёмка изоляции E03 (A5, #7) — `tests/platform/e03-isolation/` (`README.md` там: cloud-тесты только на lab-ctl
при `E03_ALLOW_CLOUD=1`, безопасные `test_safe.py`/`test_iso01_logic.py` — где угодно).

Фиктивный слой подменяет единственную точку запуска `yc` (`yc_vm.run`) и держит каталог в памяти
(сеть default, подсети зон, группа `task-vm` — как ADR-038): успешный create и повтор, усыновление
по метке (с сохранением существующего deadline), чужая ВМ (lab=foreign, другой каталог, ВМ из state
в чужом каталоге) — не усыновляется и не меняется, метки не пишутся; потеря ответа Create — таймаут yc,
не-JSON, ошибка CLI, неполный/пустой ответ (доступный operation_id сохраняется), вторая попытка —
всё `unknown` без дубля; `failed` при повторе — тоже `unknown`; `not enough resources` (числовой код 8
и словесный) → запасная зона → `failed`; таймаут операции — `unknown` без запасной зоны; вторая сеть
в каталоге → отказ до Create; start: числовой ResourceExhausted в завершённой операции → `stopped`
(код 1), перечитывание адреса, отказ start для просроченной ВМ, потеря ответа start → `unknown`;
destroy с повтором, потерей ответа и чужой ВМ (без `lab`, другой assignment, чужой каталог);
каталог проверяется по имени до изменений; state — 600 с первого файла, fsync, каталог 700,
внутри рабочей копии git отклоняется; конкурирующие процессы ждут flock; `--help` и разбор
аргументов — до inventory, без обращения к облаку; assignment_id — ограничения имени ВМ YC;
лимит `YC_VM_MAX_INSTANCES` (по умолчанию 3, все ВМ каталога) — отказ до Create, усыновление
без лимита, конкурентные create разных заданий сериализованы общей блокировкой create.

`test_reaper.py` — тот же фиктивный слой для `reaper.py`: просроченные RUNNING/STOPPED удаляются
(даже STOPPED), STOPPED до срока запускается с перечитыванием адреса; серия ResourceExhausted →
порог `stopped_unavailable` → восстановление (успех сбрасывает серию); обычный отказ start — не серия;
чужие/именованные без нашей метки не трогаются; безымянные без меток удаляются по возрасту (молодые
и с неразборчивым `created_at` — нет); неразборчивый `vm_deadline` — ошибка без удаления; хук адреса:
env, скрытие stdout, ошибка кода/таймаут (код 2, адрес в state); state/журнал 600/700, содержание
журнала без адресов/ID; ошибка записи state видна; повреждённый state — код 2; перекрывающиеся
проходы сериализованы flock-ом (включая реальную конкуренцию потоков), повтор безопасен;
stale `status` — код 1; вывод не содержит адресов/ID/путей/сырого stderr.
