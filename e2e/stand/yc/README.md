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
python3 -I yc_vm.py find <assignment_id>      # найти ВМ по метке assignment_id → vm_id в state
```

- `assignment_id` — 1–64 символа `[A-Za-z0-9._-]`. `vm_deadline` — абсолютное unix-время (UTC), срок
  **удаления** ВМ (не срок сдачи задания; это забота C5/BI Lab).
- Зона по умолчанию `ru-central1-a`, запасная `ru-central1-d` (только из реально существующих подсетей
  `default`: `a`, `d`, `e`, `f` — ADR-038).
- Имя ВМ — `task-<assignment_id>`, атомарно с созданием вместе с метками
  `lab=assignment`, `assignment_id=<id>`, `vm_deadline=<unix>` (в YC `name`/`labels` идут в `Instance.Create`;
  подход A2 с постфактум-метками здесь не переносится).

## Параметры ВМ (фиксированы, #5 / ADR-034/039)

`standard-v3`, 2 vCPU 100% / 8 ГБ, прерываемая (`--preemptible`), загрузочный network-ssd 40 ГБ из
семейства `ubuntu-2204-lts` публичного каталога `standard-images` (`auto-delete=true` — диски удаляются
вместе с ВМ; фактический `image_id` записывается в state), один интерфейс в подсети зоны, one-to-one NAT
IPv4 (динамический), группа безопасности `task-vm`, **без** `service-account-id`;
`metadata-options`: `gce-http-token=disabled`, `aws-v1-http-token=disabled`, `aws-v2-http-token=disabled`,
`gce-http-endpoint=enabled`; `user-data` — cloud-init только с публичным ssh-ключом ВМ заданий, без секретов.

## Окружение

| Переменная | Что задаёт |
| --- | --- |
| `NERAL_SANBOX_INVENTORY` | путь к `inventory.env` (по умолчанию `devops/servers/neral-sanbox/inventory.env` основной копии): `YC_SA_KEY_FILE`, `YC_FOLDER_ID`, `YC_CLOUD_ID` |
| `YC_VM_STATE_DIR` | каталог state вне git (по умолчанию `~/.local/state/neral-yc-vm`) |
| `TASK_VM_SSH_PUBKEY` | публичный ключ ВМ заданий (по умолчанию файл `task_vm_id_ed25519.pub` рядом со скриптом) |

Ключ SA — файл 600 на машине, откуда идёт управление (`lab-ctl` или машина владельца), путь — через
inventory.env, значение не коммитится (см. `devops/servers/neral-sanbox/inventory.env.example`; там же —
порядок выдачи ключа владельцем). SA `lab-ctl` с ролями `compute.editor`, `vpc.publicAdmin`,
`vpc.securityGroups.admin` на каталог `neral-sanbox`, без ролей IAM. Клиент — `yc` CLI 1.29.0
(`--format json`), вся работа через изолированный временный `HOME` (как `infra.py`: конфиг —
`<HOME>/.config/yandex-cloud/`, конфиг владельца не читается и не меняется, каталог удаляется в finally).

## State

`<YC_VM_STATE_DIR>/<assignment_id>.json`, права 600, вне git. Поля: `vm_id`, `name`, `zone`,
`created_at`, `vm_deadline`, `status`, `public_ip` (только здесь, не в логи), `image_id`,
`operation_id`, `last_error`. Запись атомарная (tmp+rename); `vm_id` и `operation_id` сохраняются сразу
после ответа Create — state переживает падение процесса между шагами. Ошибка не стирает state.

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
3. Ровно одна ВМ по метке → `find <assignment_id>` (запишет `vm_id`) → `start`/`destroy`/`create`
   (create усыновит и допишет метки). Ноль или больше одной → не создавать повторно: разобрать
   вручную (reaper A4 трогает только ВМ со своими метками; чужие не удаляются никогда).
4. После ручного решения (например, ВМ удалена владельцем) — `destroy` допишет `destroyed` в state.

Отказ по квоте/ресурсам допускает попытку в запасной зоне **только после доказанного завершения
create без ВМ** (операция завершилась ошибкой `not enough resources`), не по неоднозначному таймауту.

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

Фиктивный слой подменяет единственную точку запуска `yc` (`yc_vm.run`) и держит каталог в памяти:
усешный create и повтор, усыновление по метке, потеря ответа (ноль/две ВМ → `unknown`, без повторного
Create), `not enough resources` → запасная зона → `failed`, перечитывание адреса при start, отказ start
для просроченной ВМ, destroy с повтором и чужая ВМ без метки `lab`, атомарность state (600).
