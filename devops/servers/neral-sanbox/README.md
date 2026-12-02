# neral-sanbox — сетевой контур Sandbox BI Lab в Яндекс Облаке (Untrusted)

Паспорт каталога `neral-sanbox` облака `cloud-neralbi`: облачная сеть `sandbox-net`, её подсети и группа
безопасности `task-vm`. Здесь только сеть — ВМ заданий кандидатов создаёт A3, и каждая из них обязана
привязывать `task-vm`. Каталог `default` этого облака и всё вне `neral-sanbox` не трогается.

## Назначение (Untrusted)

| Объект | Что это | Кто пользуется |
| --- | --- | --- |
| сеть `sandbox-net` | отдельная облачная сеть; с A2 (`lab-ctl`, Gitea) связана только публичным интернетом, внутренних маршрутов нет | ВМ заданий (A3) |
| подсети `sandbox-a`, `sandbox-b`, `sandbox-d` | `ru-central1-a` `10.10.1.0/24`, `ru-central1-b` `10.10.2.0/24`, `ru-central1-d` `10.10.3.0/24` — вне `10.128.0.0/16` (подсети `default`) и `10.77.0.0/24` (сеть A2 `e2e-net`) | ВМ заданий |
| группа `task-vm` | ingress tcp 22 и tcp 443 **только** с адреса `lab-ctl` (`/32`); egress — любой на `0.0.0.0/0`; без правила Self, без ссылок на группы, без ICMP | `lab-ctl` → ВМ заданий (deploy, evaluator, прокси) |

Топология и матрица доступов — `lab/docs/sandbox.md`, «Сети: Яндекс Облако» (ADR-033, ADR-036); факты провайдера
и квоты — `docs/research/03-sandbox-yandex-cloud.md`. Сеть, подсети и группа бесплатны; NAT-шлюз, ALB и статические
адреса не создаются. У `lab-ctl` адрес постоянный — от него зависят правила `task-vm`: смена адреса = повторный `apply`.

> **ВМ без группы `task-vm` открыта всему интернету.** К ВМ без пользовательской группы провайдер применяет группу
> по умолчанию, разрешающую всё ingress и egress; её нельзя удалить и **не нужно** удалять. Поэтому A3 обязан
> привязывать `task-vm` при создании каждой ВМ задания — `create` без `task-vm` запрещён.

## Что делает владелец (вне git)

Своим профилем `yc` (администратор облака), один раз. Новые каталоги, SA, ключи и роли — только владелец;
`infra.py` их не создаёт. `YC_FOLDER_ID` и `YC_CLOUD_ID` берутся из `yc resource-manager folder get neral-sanbox` (команда ниже;
в документы и комментарии — не копировать).

```bash
cd <корень монорепо>
yc resource-manager folder get neral-sanbox --format json      # id каталога и id облака — в inventory.env, не в документы
yc iam service-account create lab-ctl --folder-id <id каталога neral-sanbox> \
  --description "BI Lab: управление ВМ заданий в neral-sanbox"   # id SA — в следующую команду
# роли на каталог — без ролей IAM (SA не сможет привязать SA к ВМ и выдать себе прав):
for role in compute.editor vpc.publicAdmin vpc.securityGroups.admin; do
  yc resource-manager folder add-access-binding <id каталога neral-sanbox> \
    --subject serviceAccount:<id SA lab-ctl> --role "$role"
done
yc iam key create --service-account-name lab-ctl --output <путь вне git>/sa-lab-ctl.json
chmod 600 <путь вне git>/sa-lab-ctl.json
```

Ключ лежит на машине разработки (здесь) и на `lab-ctl` (`LAB_CTL_YC_SA_KEY_FILE` в `servers/lab-ctl/inventory.env`).
`vpc.privateAdmin` не понадобился: сеть `default` и её четыре подсети созданы при создании каталога — теми же ролями
`vpc.publicAdmin` + `vpc.securityGroups.admin`, что выданы `lab-ctl` (других ролей у каталога нет). Что этими ролями
можно создать **вторую** сеть и подсети в ней — пока не подтверждено: блок 2 упёрся в квоту (см. «Квота на сети»);
если после освобождения квоты API откажет — текст ошибки ведущему, роль добавляет владелец.

Затем — копия `inventory.env.example` в `inventory.env` с реальными значениями (права 600; файл в `.gitignore`).

## Запуск

```bash
cd <корень монорепо>/devops/servers/neral-sanbox
export NERAL_SANBOX_INVENTORY="$PWD/inventory.env"
python3 -I infra.py status      # 0 — контур в нужном состоянии; 3 — расхождение (что лишнее, чего не хватает); 2 — ошибка
python3 -I infra.py apply       # создать недостающее, правила привести к ожидаемым; повтор — только чтение
python3 -I infra.py status      # после apply — 0
```

`infra.py` работает только через `yc` CLI (проверен 1.29.0) с `--format json`: весь CLI идёт через одну точку (`run`),
которая запускает `yc` с `HOME=<временный каталог>` — конфиг и логи CLI лежат в `<HOME>/.config/yandex-cloud/`,
конфиг владельца `~/.config/yandex-cloud/config.yaml` не читается и не меняется. (Переменной `YC_CONFIG_PATH`
в CLI 1.29.0 нет, `--profile` тоже пишет в конфиг владельца — проверено ведущим; поэтому только `HOME`.) Профиль
создаётся из ключа SA (`yc config set service-account-key|folder-id|cloud-id`). Ошибка CLI — ненулевой код без «тихого»
продолжения. Идемпотентно: недостающие объекты и правила добавляются, лишние правила `task-vm` снимаются, по одному
изменению на вызов; чужие объекты не изменяются и не удаляются. Подсеть с нашим именем, но другой сетью/зоной/CIDR —
не пересоздаётся, а останавливает `apply` (код 2): сверьтесь с владельцем.

`status` перечисляет сеть, подсети, группу и правила каталога и сверяет с ожидаемыми. Кроме отсутствующего/лишнего
правила расхождением считаются: группа `task-vm` не в `sandbox-net`; лишняя подсеть в `sandbox-net`; подсеть
с нашим именем с другим CIDR/зоной/сетью. Код 3 — текст «что лишнее, чего не хватает» в stdout.

Проверка изоляции SA (ISO-04, часть): `yc` с ключом SA на чтение каталога `default` не находит его — `folder with id or name
"default" not found`, код 1 (`resource-manager folder get default`, `vpc network list --folder-name default`, `compute instance
list --folder-name default`), а `resource-manager folder list` возвращает только `neral-sanbox`. Отказ не 403, а «не найдено»:
каталог просто не виден SA без роли на нём. Проверено в блоке 2 тем же ключом SA с изолированным `HOME`; то же самое делает
`infra.py status`: читает только каталог из `YC_FOLDER_ID`.

## Проверки

Fake-тест без облака: фиктивный слой подменяет единственную точку запуска `yc` (`infra.run`) и держит каталог в памяти;
правила фиктивный слой отдаёт в фактической форме `yc --format json`. Тест изоляции профиля идёт с **настоящим** `yc`
из PATH (`yc config set` — локальная запись, без облака; если `yc` нет — тест пропускается) и подставным `HOME`.

```bash
cd <корень монорепо>/e2e && uv run --offline --no-project --with pytest python -m pytest tests/platform/lab-sandbox -q -p no:cacheprovider
cd <корень монорепо> && python3 -m py_compile devops/servers/neral-sanbox/infra.py
```

`pytest` в окружении отдельно не установлен и venv `e2e` нет — команда выше запускает его из локального кэша `uv`,
без скачиваний; при наличии venv `e2e` — `cd e2e && .venv/bin/pytest tests/platform/lab-sandbox -q`.

- Реальный `apply`/`status` в `neral-sanbox` — блок 2: `status` до `apply` → 3; `apply` остановлен квотой
  `vpc.networks.count` (см. «Квота на сети»), создание и идемпотентность не подтверждены до освобождения квоты.
- Форма ответа CLI для правил (`direction`/`ports`/`protocol_name`/`cidr_blocks.v4_cidr_blocks`) — по документации
  VPC и примерам `yc`, **не** снята с реального облака; подтверждается в блоке 2 (при расхождении — правка `rule_key` и fake).

## Квота на сети (найдено в блоке 2)

`apply` в пустом `neral-sanbox` отклонён на первом же создающем вызове — `vpc network create sandbox-net`:
`code = ResourceExhausted desc = Quota limit vpc.networks.count exceeded` (код 2, ничего не создано). До этого SA видел
ровно один каталог и в нём ровно одну сеть — авто-созданную `default` (подсети `default-ru-central1-a/d/e/f`, группа
`default-sg-…`). ВМ, адресов и шлюзов в каталоге нет. Сеть и подсети бесплатны, то есть квота не про деньги; раз вторая
сеть не создаётся при одной существующей — лимит на каталог исчерпан `default`-сетью. Точное значение и scope квоты
(`vpc.networks.count`) по документации не подтверждены — проверить владельцу в консоли управления квотами.

Что сделать владельцу (одно из двух, вне git):

1. Запросить повышение квоты `vpc.networks.count` — тогда `default` остаётся нетронутой (предпочтительно: README выше
   просит её не удалять).
2. Разрешить ведущему удалить сеть `default` каталога `neral-sanbox` (она не используется: 0 ВМ, 0 адресов, 0 шлюзов;
   её четыре подсети и группа удаляются вместе с ней). Это каталог Sandbox, не `default` облака.

Затем повторить блок 2 с начала: `status` → 3, `apply`, `status` → 0, повторный `apply` без изменений.

## Ограничения

- IPv6 в VPC не поддерживается — правила только IPv4.
- Metadata `169.254.169.254` доступен с ВМ всегда; защита — SA не привязан к ВМ и `MetadataOptions` без токенов (A3).
- Сужение egress после bootstrap — не обязательное требование, по измерениям B2/C1.
