# neral-sanbox — сетевой контур Sandbox BI Lab в Яндекс Облаке (Untrusted)

Паспорт каталога `neral-sanbox` облака `cloud-neralbi`: группа безопасности `task-vm` в сети каталога.
Своя сеть не создаётся (ADR-038): используется авто-созданная сеть `default` этого каталога и её подсети.
Здесь только группа — ВМ заданий кандидатов создаёт A3, и каждая из них обязана привязывать `task-vm`.
Каталог `default` этого облака и всё вне `neral-sanbox` не трогается.

## Назначение (Untrusted)

| Объект | Что это | Кто пользуется |
| --- | --- | --- |
| сеть `default` | авто-созданная при создании каталога сеть; с A2 (`lab-ctl`, Gitea) связана только публичным интернетом, внутренних маршрутов нет. **Не создаётся, не меняется, не удаляется** — `infra.py` только находит её как единственную сеть каталога | ВМ заданий (A3) |
| подсети `default-ru-central1-a/d/e/f` | `ru-central1-a` `10.128.0.0/24`, `ru-central1-d` `10.130.0.0/24`, `ru-central1-e` `10.131.0.0/24`, `ru-central1-f` `10.132.0.0/24`. Зоны `b` среди них **нет** — зону для ВМ задания выбирает A3 из этих четырёх. Не создаются и не меняются | ВМ заданий |
| группа `default-sg-…` | группа по умолчанию сети (`default_for_network`): ingress ANY и egress ANY на `0.0.0.0/0`. Не удаляется, не используется, `infra.py` её не трогает | — |
| группа `task-vm` | единственное, что создаёт `infra.py`: ingress tcp 22 и tcp 443 **только** с адреса `lab-ctl` (`/32`); egress — любой на `0.0.0.0/0`; без правила Self, без ссылок на группы, без ICMP | `lab-ctl` → ВМ заданий (deploy, evaluator, прокси) |

Топология и матрица доступов — `lab/docs/sandbox.md`, «Сети: Яндекс Облако» (ADR-033, ADR-036, ADR-038); факты
провайдера и квоты — `docs/research/03-sandbox-yandex-cloud.md`. Группа бесплатна; NAT-шлюз, ALB и статические
адреса не создаются. У `lab-ctl` адрес постоянный — от него зависят правила `task-vm`: смена адреса = повторный `apply`.

Почему своя сеть не нужна: изоляцию даёт сама облачная сеть (между сетями Яндекс Облака трафик не идёт) и группа
`task-vm` без правила Self — имя сети к изоляции отношения не имеет. Авто-`default` лежит в нашем каталоге и маршрутов
к другим сетям не имеет, а вторая сеть в облаке упёрлась бы в квоту `vpc.networks.count` = 2 (см. «Квоты облака»).

> **ВМ без группы `task-vm` открыта всему интернету.** К ВМ без пользовательской группы провайдер применяет группу
> по умолчанию, разрешающую всё ingress и egress; её нельзя удалить и **не нужно** удалять. Поэтому A3 обязан
> привязывать `task-vm` при создании каждой ВМ задания — `create` без `task-vm` запрещён.

## Что делает владелец (вне git)

Своим профилем `yc` (администратор облака), один раз. Новые каталоги, SA, ключи и роли — только владелец;
`infra.py` их не создаёт. `YC_FOLDER_ID` и `YC_CLOUD_ID` берутся из `yc resource-manager folder get neral-sanbox` (команда ниже;
в документы и комментарии — не копировать).

```bash
cd /home/grin/project/Neral/neral_monorepo && yc resource-manager folder get neral-sanbox --format json      # id каталога и id облака — в inventory.env, не в документы
yc iam service-account create lab-ctl --folder-id <id каталога neral-sanbox> \
  --description "BI Lab: управление ВМ заданий в neral-sanbox"   # id SA — в следующую команду
# роли на каталог — без ролей IAM (SA не сможет привязать SA к ВМ и выдать себе прав):
cd /home/grin/project/Neral/neral_monorepo && for role in compute.editor vpc.publicAdmin vpc.securityGroups.admin; do
  yc resource-manager folder add-access-binding <id каталога neral-sanbox> \
    --subject serviceAccount:<id SA lab-ctl> --role "$role"
done
yc iam key create --service-account-name lab-ctl --output <путь вне git>/sa-lab-ctl.json
chmod 600 <путь вне git>/sa-lab-ctl.json
```

Ключ лежит на машине разработки (здесь) и на `lab-ctl` (`LAB_CTL_YC_SA_KEY_FILE` в `servers/lab-ctl/inventory.env`).
Роль `vpc.privateAdmin` **не нужна**: группу `task-vm` и её правила `lab-ctl` создал ролями `vpc.publicAdmin` +
`vpc.securityGroups.admin` (подтверждено в блоке 2 на реальном облаке); сеть и подсети создаёт провайдер при создании
каталога, `infra.py` их не создаёт.

Затем — копия `inventory.env.example` в `inventory.env` с реальными значениями (права 600; файл в `.gitignore`).

## Запуск

```bash
cd /home/grin/project/Neral/neral_monorepo/devops/servers/neral-sanbox && python3 -I infra.py status      # 0 — контур в нужном состоянии; 3 — расхождение (что лишнее, чего не хватает); 2 — ошибка
cd /home/grin/project/Neral/neral_monorepo/devops/servers/neral-sanbox && python3 -I infra.py apply       # создать группу, правила привести к ожидаемым; повтор — только чтение
cd /home/grin/project/Neral/neral_monorepo/devops/servers/neral-sanbox && python3 -I infra.py status      # после apply — 0
```

`inventory.env` берётся рядом со скриптом (права 600); другой путь — `NERAL_SANBOX_INVENTORY=<путь>` перед командой.

`infra.py` работает только через `yc` CLI (проверен 1.29.0) с `--format json`: весь CLI идёт через одну точку (`run`),
которая запускает `yc` с `HOME=<временный каталог>` — конфиг и логи CLI лежат в `<HOME>/.config/yandex-cloud/`,
конфиг владельца `~/.config/yandex-cloud/config.yaml` не читается и не меняется; временный каталог удаляется по
завершении команды (`yc_session`, `finally`) — профиль с путём к ключу SA в `/tmp` не остаётся. (Переменной
`YC_CONFIG_PATH` в CLI 1.29.0 нет, `--profile` тоже пишет в конфиг владельца — проверено ведущим; поэтому только `HOME`.)
Профиль создаётся из ключа SA (`yc config set service-account-key|folder-id|cloud-id`). Ошибка CLI — ненулевой код без
«тихого» продолжения.

`apply`: находит единственную сеть каталога (если сетей не одна — остановка, код 2, не выбираем молча), показывает её
подсети, создаёт группу `task-vm` в этой сети — или находит имеющуюся — и сверяет правила с ожидаемыми. Идемпотентно:
недостающие правила добавляются, лишние снимаются, по одному изменению на вызов; повторный `apply` на неизменённом
облаке — только чтение. Сети или подсетей в каталоге нет — код 3, ничего не создаётся: сеть и подсети — владельцу.
Группа `task-vm` в другой сети каталога — код 2, вторую не создаём. Чужие объекты (сеть, подсети, `default-sg`,
посторонние группы) не изменяются и не удаляются.

Форма CLI (снята с реального облака в блоке 2): ответ `security-group get --format json` отдаёт правила в snake_case —
`direction` `INGRESS`/`EGRESS`, `protocol_name` `TCP`/`ANY`, `ports.from_port`/`to_port` **строками**,
`cidr_blocks.v4_cidr_blocks` списком; для правила без портов ключа `ports` нет. Исходящая спека `--add-rule` для
`protocol=any` обязана содержать `port=any` — иначе CLI 1.29.0 отвергает её («for rule spec port or [from/to]-port
fields is required»), хотя его справка говорит, что `port` только для tcp/udp.

`status` перечисляет сеть каталога, её подсети, группу и правила и сверяет с ожидаемыми. Расхождение (код 3): сети или
подсетей нет; группы нет; группа не в сети каталога; правило лишнее или его не хватает. Код 3 — текст «что лишнее, чего
не хватает» в stdout.

**Безопасный вывод.** `status` и `apply` печатают только имена объектов (`default`, `default-ru-central1-a`, `task-vm`), зоны и
правила — направление, протокол, порты и **роль** цели вместо адреса: `lab-ctl` (адрес из `inventory.env`), `любой адрес`
(`0.0.0.0/0`), `подсеть каталога <зона>`, `Self` (своя группа), `другая группа безопасности`, `другой CIDR`, `IPv6`. Адрес `lab-ctl`,
CIDR подсетей, ID сети, подсетей, групп и правил, ID каталога и облака, пути ключа и `inventory.env` в вывод не попадают — ни в
stdout, ни в stderr, ни при ошибке, — поэтому вывод можно сохранять в логи и CI; fake-тест проверяет это с подставными значениями.
Ошибка CLI — тоже без сырого stderr (в нём бывают все эти данные): `ОШИБКА: yc <команда>: код <выхода>, <код gRPC>`. По коду:
`PermissionDenied` — роли SA («Что делает владелец»), `ResourceExhausted` — квота («Квоты облака»); код 1 без кода gRPC — ошибка
формы запроса CLI или объект не найден, её точный текст смотрите сами через `yc` на чтение своим профилем владельца:
`yc vpc security-group get task-vm --format json`.

Проверка изоляции SA (ISO-04, часть): `yc` с ключом SA на чтение каталога `default` не находит его — `folder with id or name
"default" not found`, код 1 (`resource-manager folder get default`, `vpc network list --folder-name default`, `compute instance
list --folder-name default`), а `resource-manager folder list` возвращает только `neral-sanbox`. Отказ не 403, а «не найдено»:
каталог просто не виден SA без роли на нём. Проверено в блоке 2 тем же ключом SA с изолированным `HOME`; то же самое делает
`infra.py status`: читает только каталог из `YC_FOLDER_ID`.

## Проверки

Fake-тест без облака: фиктивный слой подменяет единственную точку запуска `yc` (`infra.run`) и держит каталог в памяти,
повторяющий реальный `neral-sanbox` — одна авто-сеть `default` с четырьмя подсетями и `default-sg`; создание сети и
подсетей фиктивным слоем не поддерживается (такой вызов — ошибка теста). Правила фиктивный слой отдаёт в фактической
форме `yc --format json`, а спеку без портов отвергает, как реальный CLI. Тест изоляции профиля идёт с **настоящим** `yc`
из PATH (`yc config set` — локальная запись, без облака; если `yc` нет — тест пропускается) и подставным `HOME`.

```bash
cd /home/grin/project/Neral/neral_monorepo/e2e && uv run --offline --no-project --with pytest python -m pytest tests/platform/lab-sandbox -q -p no:cacheprovider
cd /home/grin/project/Neral/neral_monorepo && python3 -m py_compile devops/servers/neral-sanbox/infra.py
```

`pytest` в окружении отдельно не установлен и venv `e2e` нет — команда выше запускает его из локального кэша `uv`,
без скачиваний; при наличии venv `e2e` — `cd /home/grin/project/Neral/neral_monorepo/e2e && .venv/bin/pytest tests/platform/lab-sandbox -q`.

Реальная приёмка в `neral-sanbox` (блок 2, 2026-12-02): `status` до `apply` → 3 (группы нет); `apply` создал только
`task-vm` с тремя правилами; повторный `apply` — ни одного изменяющего вызова, `status` → 0; лишнее правило, внесённое
руками через `yc` тем же SA, `status` → 3 с текстом «правило лишнее: …», `apply` его снял, `status` → 0. Сеть `default`,
её подсети и `default-sg` не изменены; ВМ, адресов и шлюзов — 0.

## Квоты облака

Квоты Яндекс Облака считаются **на облако целиком, не на каталог** ([лимиты VPC](https://yandex.cloud/ru/docs/vpc/concepts/limits),
[лимиты Compute](https://yandex.cloud/ru/docs/compute/concepts/limits)). Для этого контура существенна `vpc.networks.count`
= 2: она исчерпана сетями, которые уже есть в облаке, поэтому своя `sandbox-net` в `neral-sanbox` не создаётся —
`vpc network create` отклонялся с `code = ResourceExhausted desc = Quota limit vpc.networks.count exceeded` (найдено
в первом круге блока 2, ничего создано не было). Решение владельца — использовать авто-созданную сеть `default` каталога
(ADR-038); квоту не повышали. Группа безопасности и правила квот не потребляют. Число ВМ заданий ограничивают
Compute-квоты (`compute.instances.count`, `instanceCores.count`, `instanceMemory.size`, `vpc.externalAddresses.count`)
— их повышение до A3 делает владелец в консоли; SA `lab-ctl` прав на облако не имеет и квоты не меняет.

## Ограничения

- IPv6 в VPC не поддерживается — правила только IPv4.
- Metadata `169.254.169.254` доступен с ВМ всегда; защита — SA не привязан к ВМ и `MetadataOptions` без токенов (A3).
- Сужение egress после bootstrap — не обязательное требование, по измерениям B2/C1.
- Зона `ru-central1-b` в сети `default` каталога отсутствует; доступные зоны ВМ задания — `a`, `d`, `e`, `f`.
