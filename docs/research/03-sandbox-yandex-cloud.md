# Sandbox в Яндекс Облаке: прерываемые ВМ и изоляция

Дата: 2026-12-01. Задача: вынести untrusted-среду BI Lab из A2 Cloud в Яндекс Облако, на прерываемые ВМ.
Вопрос ресерча: даёт ли Яндекс Облако изоляцию, которой нет в A2 (общая группа `default`, общий роутер),
что стоит и какие ограничения накладывает прерываемость. Источники — официальная документация, дата
обновления страницы указана. Непроверенное помечено гипотезой.

## Что установлено

| Факт | Источник | Значение для решения |
| --- | --- | --- |
| Облачные сети изолированы: «трафик может передаваться между подсетями одной сети, но не может — между подсетями разных сетей»; для связи нужен публичный IP | [Облачные сети и подсети](https://yandex.cloud/ru/docs/vpc/concepts/network), обновлено 2026-10-05 | Закрывает ISO-02/ISO-03 на уровне сети: `lab-ctl`, Gitea, demo — в одной сети, ВМ заданий — в другой. Общий роутер A2 не нужен |
| IPv6 в VPC не поддерживается | там же | Проверка ISO-03 «metadata IPv6» сводится к IPv4 |
| SG по умолчанию разрешает весь ingress и egress; применяется только к объектам без пользовательской SG; нельзя удалить | [Группы безопасности](https://yandex.cloud/ru/docs/vpc/concepts/security-groups), обновлено 2026-10 | На каждую ВМ задания — пользовательская SG; без неё ВМ открыта наружу |
| SG: до 50 правил, неявный deny в конце, stateful; несколько SG на интерфейсе складываются; до 5 SG на интерфейс | там же; [Квоты и лимиты](https://yandex.cloud/ru/docs/overview/concepts/quotas-limits) | Egress ВМ задания описывается явно, deny по умолчанию |
| ВМ без публичного IP выходит в интернет только через NAT-шлюз (маршрут `0.0.0.0/0` → шлюз в таблице маршрутизации подсети); IP шлюза динамические, зарезервировать нельзя | [Шлюзы](https://yandex.cloud/ru/docs/vpc/concepts/gateways), обновлено 2026-10-02; [NAT-шлюз](https://yandex.cloud/ru/docs/vpc/operations/create-nat-gateway) | ВМ задания без публичного IP: страница задания недоступна кандидату напрямую — нужен вход через `lab-ctl` или ALB (см. `sandbox.md`) |
| Публичный IP: динамический — теряется при остановке ВМ, новый при запуске; статический — сохраняется | [Сетевые интерфейсы ВМ](https://yandex.cloud/ru/docs/compute/concepts/network), обновлено 2026-10-16 | После прерывания ВМ адрес меняется — `lab-ctl` перечитывает адрес перед каждым ssh/деплоем |
| Метаданные `169.254.169.254` доступны всегда, «независимо от сетевых настроек и наличия доступа в интернет» | [Метаданные ВМ](https://yandex.cloud/ru/docs/compute/concepts/vm-metadata), обновлено 2026-06-16 | Закрыть metadata сетью нельзя (в A2 ISO-03 требовал «нет доступа к metadata» — в YC это не достигается и не нужно, см. ниже) |
| Метаданные отдают IAM-токен **привязанного** сервисного аккаунта: `GET /computeMetadata/v1/instance/service-accounts/default/token` | [Работа изнутри ВМ](https://yandex.cloud/ru/docs/compute/operations/vm-connect/auth-inside-vm), обновлено 2026-10-15 | SA на ВМ задания — прямой путь к компрометации; SA не привязывать. Опция `gce-http-token=disabled` — второй рубеж |
| `MetadataOptions`: `gce-http-endpoint`, `gce-http-token`, `awsV1*`, `awsV2*` — `ENABLED`/`DISABLED`, по умолчанию enabled, задаются при создании и изменении ВМ | [Instance.Create](https://yandex.cloud/ru/docs/compute/api-ref/Instance/create); Метаданные ВМ | На ВМ задания: `gce-http-token=DISABLED`, `awsV1HttpToken=DISABLED`, `awsV2HttpToken=DISABLED`. `gce-http-endpoint` оставить enabled — он нужен cloud-init (`user-data`) при создании; гипотеза: после boot можно отключить, но cloud-init перезапускается при каждом старте — не отключаем |
| Прерываемая ВМ: `schedulingPolicy.preemptible=true` при создании или изменении; остановлена в любой момент: (а) прошло 24 ч с запуска, (б) нехватка ресурсов в зоне; после остановки не удаляется, данные сохраняются, запускается повторно `instance.start` | [Прерываемые ВМ](https://yandex.cloud/ru/docs/compute/concepts/preemptible-vm), обновлено 2026-10-16 | `vm_deadline = submit_deadline + 24 ч` с заданием 72 ч: ВМ остановится сама минимум дважды. Нужен внешний рестарт (reaper уже есть) |
| Остановка — ACPI shutdown, 30 с на завершение процессов; в госте systemd по умолчанию ждёт 90 с — рекомендовано `DefaultTimeoutStopSec=30s` | там же | В образ ВМ задания: `DefaultTimeoutStopSec=20s`; контейнеры compose — `stop_grace_period` ≤ 20 с |
| Прерываемая ВМ может не создаться (`not enough resources`) — минимальный срок жизни не ограничен; SLA не действует; нельзя на `highfreq-v3` | там же | `lab create` обязан обрабатывать отказ запуска: retry в другой зоне / обычная ВМ — решение владельца |
| Instance Groups сам перезапускает остановленные прерываемые ВМ (autohealing) и останавливает их в случайный момент 22–24 ч | там же | Не используем: группа — лишний слой; рестарт — внешний reaper |
| Тарификация ВМ — только в `RUNNING`; время остановки не тарифицируется; диск тарифицируется всегда | [Правила тарификации](https://yandex.cloud/ru/docs/compute/pricing), обновлено 2026-11-13 | Остановленная ВМ стоит только диск + статический IP (если есть) |
| Цена (регион Россия, 2026-05-01): прерываемая Intel Ice Lake 100% vCPU 0,34 ₽/vCPU·ч, RAM 0,083 ₽/ГБ·ч; обычная 1,24 и 0,33; сетевой SSD (3 реплики) 0,0332 ₽/ГБ·ч; публичный IP 0,26352 ₽/ч; NAT-шлюз 0,39528 ₽/ч; SG бесплатно; первые 100 ГБ egress/мес бесплатно | [Compute pricing](https://yandex.cloud/ru/docs/compute/pricing), [VPC pricing](https://yandex.cloud/ru/docs/vpc/pricing) | 4 vCPU / 8 ГБ: прерываемая 2,02 ₽/ч, обычная 7,60 ₽/ч; с диском 40 ГБ и IP — 3,62 и 9,19 ₽/ч; A2 `m1.medium` — 9,95 ₽/ч (без диска). Задание 72 ч: ≈260 ₽ против ≈716 ₽ |
| Квоты по умолчанию: 12 ВМ на облако; vCPU 2 и RAM 16 ГБ на зону; 2 сети, 12 подсетей, 8 публичных IP (2 статических), 10 SG, 20 NAT-шлюзов | [Квоты и лимиты](https://yandex.cloud/ru/docs/overview/concepts/quotas-limits) | Квоты vCPU/RAM надо поднять запросом (гипотеза: для нового облака — базовые значения выше, проверяется в консоли) |
| Права наследуются вниз: организация → облако → каталог; роль на каталог действует на все его ресурсы и не даёт прав в соседних каталогах | [Иерархия ресурсов](https://yandex.cloud/ru/docs/resource-manager/concepts/resources-hierarchy) | Каталог `neral-sanbox` — область прав SA `lab-ctl`; SA `lab-ctl` не видит каталоги demo/test |
| Роли: `compute.editor` — создавать/изменять/пускать/останавливать/удалять ВМ, привязывать SG и SA к ВМ, читать метаданные; `vpc.securityGroups.admin` — SG; `vpc.publicAdmin` — публичные IP; `iam.serviceAccounts.user` — привязывать SA к ВМ | [Справочник ролей](https://yandex.cloud/ru/docs/iam/roles-reference) | `lab-ctl`-SA: `compute.editor` + `vpc.publicAdmin` (ВМ с публичным IP) + `vpc.securityGroups.admin` на каталог `neral-sanbox`, без ролей IAM. Гипотеза: без `iam.serviceAccounts.user` SA к ВМ не привязать даже при компрометации `lab-ctl` — проверяется одним вызовом в A3 |
| Политики авторизации (`compute.denyPublicIpAssigning`, `compute.denyMultipleNic`) на уровне каталога/облака | Сетевые интерфейсы ВМ | Для ВМ заданий: `compute.denyMultipleNic` — чтобы код, вышедший из контейнера, не добавил интерфейс (гипотеза о применимости — проверить) |

## Что меняет в реализации

1. **Провайдер Sandbox — Яндекс Облако, каталог `neral-sanbox`, отдельная облачная сеть.** Это заменяет
   `Neral_sandbox` в A2 и закрывает «Сети — открытый вопрос»: изоляция от demo/test — свойством
   провайдера (разные сети), а не ручными правилами на общей группе.
2. **ВМ задания — прерываемая, без SA, с `MetadataOptions` без токенов.** Экономия ≈2,5–3 раза против A2
   на задание 72 ч. Цена — остановка каждые ≤24 ч: `lab-ctl` перезапускает ВМ по расписанию
   (reaper видит `STOPPED` до `vm_deadline` → `start`), адрес перечитывается.
3. **Клиент lifecycle** — `a2.py` не подходит (другой API, IAM/OAuth, gRPC/REST). Нужен минимальный клиент
   (`yc` CLI или REST `Instance.*`) с теми же командами create/status/destroy/reap; структура
   `lab-ctl`-state не меняется. Это задача A3/A5 — расширение, не новый сервис.
4. **Вход кандидата.** Без публичного IP на ВМ задания страница задания и Gitea недоступны из интернета.
   Поправка 2026-12-01: вариант «без публичного IP» не работает — `lab-ctl` в A2, а сети A2 и YC
   связаны только интернетом, NAT-шлюз пропускает только исходящий трафик. **Решение владельца:**
   динамический публичный IP на ВМ задания, группа пускает только `lab-ctl` (22, 443), кандидат входит
   через прокси на `lab-ctl` (ADR-036).
5. **ISO-03 переформулируется**: не «нет доступа к metadata», а «metadata не отдаёт токенов: SA не привязан,
   `*-http-token=DISABLED`, проверка из гостя». Согласовано владельцем 2026-12-01 (ADR-037).

## Что осталось неизвестным

- Квоты: таблица выше — значения по умолчанию из документации; по словам владельца, в облаке `cloud-neralbi`
  они уже не ограничивают. Отказ по квоте при create — ошибка с текстом API, вопрос владельцу.
- Частота прерываний по «нехватке ресурсов» в `ru-central1-a/b` для 4 vCPU/8 ГБ — измеряется на E03
  (лог `STOPPED` за неделю), не выдумывать.
- Применимость `compute.denyMultipleNic` к каталогу и её влияние на `lab-ctl` — проверить на стенде.
- Работает ли `gce-http-endpoint=DISABLED` после первого boot без нарушения cloud-init при рестарте —
  проверяется экспериментом; до этого не применять.

## Ссылки (дата обращения 2026-12-01)

- Прерываемые ВМ — https://yandex.cloud/ru/docs/compute/concepts/preemptible-vm
- Сделать ВМ прерываемой — https://yandex.cloud/ru/docs/compute/operations/vm-create/create-preemptible-vm
- Метаданные ВМ — https://yandex.cloud/ru/docs/compute/concepts/vm-metadata
- Работа изнутри ВМ — https://yandex.cloud/ru/docs/compute/operations/vm-connect/auth-inside-vm
- Instance.Create (REST) — https://yandex.cloud/ru/docs/compute/api-ref/Instance/create
- Облачные сети — https://yandex.cloud/ru/docs/vpc/concepts/network
- Группы безопасности — https://yandex.cloud/ru/docs/vpc/concepts/security-groups
- Шлюзы / NAT-шлюз — https://yandex.cloud/ru/docs/vpc/concepts/gateways, https://yandex.cloud/ru/docs/vpc/operations/create-nat-gateway
- Сетевые интерфейсы ВМ — https://yandex.cloud/ru/docs/compute/concepts/network
- Иерархия ресурсов — https://yandex.cloud/ru/docs/resource-manager/concepts/resources-hierarchy
- Квоты и лимиты — https://yandex.cloud/ru/docs/overview/concepts/quotas-limits
- Справочник ролей — https://yandex.cloud/ru/docs/iam/roles-reference
- Цены Compute / VPC — https://yandex.cloud/ru/docs/compute/pricing, https://yandex.cloud/ru/docs/vpc/pricing
