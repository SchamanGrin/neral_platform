# yc — клиент lifecycle ВМ заданий Sandbox (Яндекс Облако)

A3, эпик BI Lab (#1). `yc_vm.py` — минимальный клиент облака Sandbox (каталог `neral-sanbox`), тот же
набор команд, что `e2e/stand/a2/a2.py`; Trusted-стенд A2 остаётся на `a2.py` и здесь не используется.
Спека и решения — `lab/docs/sandbox.md` («Минимальный контракт lifecycle»), `lab/docs/decisions.md`
(ADR-033…039), issue #5. Реальная (платная) проверка — отдельный блок облачной приёмки после ревью.

## Команды

```bash
python3 -I yc_vm.py create <assignment_id> <vm_deadline> [--zone ru-central1-a]   # заказать ВМ
python3 -I yc_vm.py status <assignment_id>    # статус (state + API), без изменений, без адреса в выводе
python3 -I yc_vm.py start <assignment_id>     # включить STOPPED до vm_deadline, перечитать адрес
python3 -I yc_vm.py destroy <assignment_id>   # удалить ВМ, дождаться 404; повтор безопасен
python3 -I yc_vm.py list                      # все ВМ каталога с метками и остатком до vm_deadline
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
`user-data` — cloud-init только с публичным ssh-ключом ВМ заданий, без секретов.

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
каталог 700), вне git: каталог внутри рабочей копии git отклоняется до обращения к API (в state есть
публичный адрес ВМ). Поля: `vm_id`, `name`, `zone`, `created_at`, `vm_deadline`, `status`,
`public_ip` (только здесь, не в логи), `image_id`, `operation_id`, `last_error`. Запись атомарная;
vm_id и operation_id сохраняются сразу после ответа Create (одним сохранением, до ожидания
операции; если ответ неполный и содержит только operation_id — он тоже не теряется) — state переживает
падение процесса между шагами. Ошибка не стирает state; ошибка записи state — отдельное сообщение
в stderr, состояние не выдаётся за записанное.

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

## Тесты (локальные, без облака)

```bash
cd <корень>/e2e && /home/grin/project/Neral/neral_analitics/.venv/bin/python -m pytest \
  tests/platform/lab-sandbox -q -p no:cacheprovider
```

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
аргументов — до inventory, без обращения к облаку; assignment_id — ограничения имени ВМ YC.
