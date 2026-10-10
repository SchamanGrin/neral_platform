# e2e-stand-a2 — актуальная практика

Собрано 2026-10-10 (WebSearch, WebFetch: git-scm.com, docs.docker.com, manpages.ubuntu.com для noble, Ubuntu
Discourse, Launchpad). Для спеки `tasks/e2e-stand-a2/spec.md`. Черновики, к которым относятся выводы, —
`tasks/e2e-stand-a2/draft/` (`prep.sh`, `run.sh`, `reg.sh`).

**Дополнение 2026-10-10 — временная ВМ.** Владелец сменил схему: прогон — на временной ВМ в отдельном проекте A2 Cloud
(создать → поставить Docker → код веток → образы → тесты задачи, регрессия `neral-e2e` `main` и `make check` разом →
забрать итоги → удалить). Вопросы Q10–Q17, выводы В8–В15. Чтение API A2 — ключом тестового проекта, только `GET`
(ничего не создавалось). **Для новой схемы неактуальны** Q2–Q3, Q6–Q7 и выводы В2–В4, В7 (`ufw`, соседство с демо,
общий замок и память общей машины): на чистой ВМ нет ни демо, ни включённого `ufw`. Оставлены для ручного стенда на
A2-демо. Частично актуальны: В1 (бандлы — без инкремента, см. В11), В5 (только таймаут замка `dpkg`), В6 (прогон вне ssh).

## Вопросы
- Q1. Как доставлять код веток на A2 без удалённого репозитория: `git bundle` (полный / инкрементальный) или `git push` по ssh?
- Q2. Почему `ufw` режет трафик из контейнеров к процессу на хосте и как открыть его узко?
- Q3. Какие адреса берут сети Docker — хватает ли `172.16.0.0/12` в правиле?
- Q4. Насколько надёжно снятие временного правила через `trap EXIT` и чем его подстраховать?
- Q5. Как гарантировать один прогон за раз на общей машине?
- Q6. Как убирать за прогоном, не задев боевое демо?
- Q7. Как не уронить демо по памяти (4 ГБ на всё)?
- Q8. Неинтерактивный `apt` на Ubuntu 24.04: `DEBIAN_FRONTEND`, `needrestart`, блокировка `dpkg`.
- Q9. Как пережить обрыв ssh на долгом прогоне и забрать лог и код выхода?

Временная ВМ (дополнение):
- Q10. Порядок создания в пустом проекте A2: сеть, роутер, группа, ВМ с публичным IP — что один раз, что на прогон; выход в интернет; ожидание готовности.
- Q11. Ключ хоста новой ВМ без cloud-init и консоли: `accept-new` в отдельном `UserKnownHostsFile` — практика и риски.
- Q12. Быстрая установка Docker CE на чистую Ubuntu 24.04: apt-репозиторий Docker или `get.docker.com`.
- Q13. Доставка кода на одноразовый хост: `git push` в голый репозиторий + `worktree` или `git bundle`.
- Q14. Гарантированное удаление ВМ: `trap`, уборщик при каждом запуске, предельный срок жизни.
- Q15. Docker Hub: лимиты анонимных pull на 2025–2026 и что это значит для свежей ВМ с новым IP.
- Q16. Несколько pytest-сессий одновременно на одной машине: изоляция без новых зависимостей.
- Q17. Сбор артефактов (логи, JUnit XML) до удаления ВМ.

## Ответы

### Q1. Перенос кода веток
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Бандл — пакет + список ссылок; `clone`, `fetch`, `ls-remote` читают его как удалённый; записи (`push`) в бандл нет | [git-bundle](https://git-scm.com/docs/git-bundle) (текущая) | бандл — штатный способ «офлайн-удалённого» |
| Бандл без предпосылок (`<ветка>`, `--all`) разворачивается в пустой репозиторий; диапазон `old..new` требует `old` на приёмнике | там же | первый перенос — полный, дальше — инкрементальный от метки последнего переноса |
| `git bundle verify` проверяет формат и что предпосылки есть и связаны в текущем репозитории; ненулевой код при ошибке | там же | `verify` обязателен перед `fetch` на A2; при отказе — откат на полный бандл |
| Лишние объекты в бандле безвредны («err on the side of caution») | там же | диапазон можно брать с запасом (`main~N..ветка`) |
| Рецепт: полный бандл → `git tag -f lastR2bundle` → далее `lastR2bundle..ветка` | там же | метка на машине разработчика, по одной на репозиторий |
| Бандл несёт только ссылки и коммиты: не несёт индекс, рабочее дерево, конфиг, хуки, `stash`; без ссылки — `Refusing to create empty bundle` | там же | незакоммиченное в прогон не попадает — это и требуется (прогон по SHA); бандл создавать с именем ветки, не с SHA |
| Файлы git-lfs в бандл не входят | [git-lfs #1755](https://github.com/git-lfs/git-lfs/issues/1755) | проверить, что в `reports`/`e2e`/`devops` нет LFS (гипотеза: нет) |
| Альтернатива — `git push` по ssh в голый репозиторий на A2 (или в рабочий с `receive.denyCurrentBranch=updateInstead`) | git-config (по памяти модели, текст раздела не дочитан) | работает, но заводит на A2 «удалённый» для каждого репозитория в локальном конфиге разработчика; бандл проще и не меняет `git remote` у разработчика |

### Q2. `ufw` и трафик контейнер → хост
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Цепочка `INPUT` — пакеты «destined to local sockets», `FORWARD` — «routed through the box» | [iptables(8), noble](https://manpages.ubuntu.com/manpages/noble/man8/iptables.8.html) | пакет из контейнера на адрес шлюза моста (`host.docker.internal`) адресован хосту → `INPUT` → политика `ufw` `deny incoming` его режет. Совпадает с опытом на A2 |
| Документация Docker про `ufw` говорит только о публикуемых портах (они уходят в `nat` мимо `INPUT`); случай контейнер → хост не описан | [Docker: packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/) | готового рецепта у Docker нет; `ufw-docker` тоже про `FORWARD`/`DOCKER-USER` ([chaifeng/ufw-docker](https://github.com/chaifeng/ufw-docker)) |
| `host-gateway` по умолчанию = IPv4-адрес **моста по умолчанию** (`docker0`); меняется `host-gateway-ips` в `daemon.json` | [dockerd](https://docs.docker.com/reference/cli/dockerd/), [docker run --add-host](https://docs.docker.com/reference/cli/docker/container/run/#add-host) | контейнер из сети compose стучится на адрес `docker0`, но входит через свой `br-*`; правило по интерфейсу `docker0` не сработает — нужен фильтр по источнику или по `br-*` |
| `ufw` 0.36.2 (noble): синтаксис `allow in on <if> from <net> to <addr> port <p> proto tcp`, `comment`, удаление тем же правилом с префиксом `delete`, `--dry-run`; добавление/удаление правил не сбрасывает цепочки | [ufw(8), noble](https://manpages.ubuntu.com/manpages/noble/man8/ufw.8.html) | сузить правило: `ufw allow proto tcp from <сети Docker> to <адрес docker0> port <порт подменной модели> comment e2e-regression` вместо «весь 172.16/12 на все порты» |
| Процесс на хосте, слушающий только `127.0.0.1`, из контейнера недоступен вне зависимости от файрвола | [форум Docker](https://forums.docker.com/t/how-can-a-docker-container-reach-a-service-that-s-only-listening-on-localhost-of-the-host-machine/148364) | подменная модель должна слушать адрес шлюза (или `0.0.0.0`) — тогда узкое правило по `to <адрес docker0> port` особенно важно |
| Docker 29: бэкенд файрвола по умолчанию по-прежнему `iptables`, `nftables` — экспериментальный | [Docker Engine v29 blog](https://www.docker.com/blog/docker-engine-version-29/) | поведение `ufw` (iptables-nft) на A2 сохраняется; при переходе Docker на nftables по умолчанию — перепроверить |

### Q3. Адреса сетей Docker
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Пулы по умолчанию: `172.17/16`, `172.18/16`, `172.19/16`, `172.20/14`, `172.24/14`, `172.28/14` (по /16) и **`192.168.0.0/16` (по /20)**; Docker обходит уже занятые на хосте префиксы | [Docker networking overview](https://docs.docker.com/engine/network.md) | `172.16.0.0/12` покрывает 15 первых сетей; при исчерпании (сети демо + сети прогонов, забытые сети) новая сеть получит `192.168.x/20` — правило её не пропустит, тест упадёт «загадочно». Надёжнее брать подсети фактических сетей прогона (`docker network inspect`) или фильтровать по интерфейсам `br-*` проекта |

### Q4. Снятие временного правила
| Что есть | Источник | Для нас |
| --- | --- | --- |
| bash выполняет ловушку `EXIT` и при выходе по сигналу (INT, TERM, HUP); dash и др. — нет | [Austin Group bug 621](https://www.austingroupbugs.net/view.php?id=621), [wooledge SignalTrap](https://mywiki.wooledge.org/SignalTrap) | черновик на bash — `trap fw_close EXIT` достаточно для Ctrl-C, `kill`, обрыва с tty |
| SIGKILL не перехватывается; `OOM killer` бьёт SIGKILL | [Docker resource constraints](https://docs.docker.com/engine/containers/resource_constraints/) | при OOM на A2 (реальный риск, Q7) или перезагрузке правило останется — нужен второй рубеж |
| `systemd-run --on-active=<время>` — монотонный таймер, запускающий команду; `--unit` даёт имя, `--collect` выгружает и упавшие юниты; логи — `journalctl -u` | [systemd-run(1), noble](https://manpages.ubuntu.com/manpages/noble/man1/systemd-run.1.html) | страховка: при внесении правила `sudo systemd-run --on-active=<макс. время прогона> --unit=e2e-fw-close --collect ufw delete …`; по обычному выходу — `systemctl stop e2e-fw-close.timer` |
| Сохраняются ли временные (transient) юниты после перезагрузки — в man не сказано; лежат в `/run/systemd/transient` (tmpfs) | [systemd.unit(5), noble](https://manpages.ubuntu.com/manpages/noble/man5/systemd.unit.5.html) | после перезагрузки таймера нет, а правило `ufw` (оно постоянное, в конфиге `ufw`) — есть. Поэтому третий рубеж: каждый запуск скриптов стенда и проверка паспорта ищут правило с `comment e2e-regression` и снимают его |
| `ufw status` показывает только правила, внесённые командой `ufw` | ufw(8) | проверка остатков — `sudo ufw status \| grep e2e-regression` (пусто = чисто) |

### Q5. Один прогон за раз
| Что есть | Источник | Для нас |
| --- | --- | --- |
| `flock -n` — не ждать; `-w <сек>` — ждать с таймаутом; `-E` — код при занятом замке; форма с дескриптором `exec 9>файл; flock -n 9`; замок снимается при закрытии файла | [flock(1), noble](https://manpages.ubuntu.com/manpages/noble/man1/flock.1.html) | общий замок `~/e2e-run/.lock` во всех трёх скриптах (`prep`, `run`, `reg`): второй запуск сразу завершается с понятным сообщением. Закрытие дескриптора ядром при любой смерти процесса (в т.ч. SIGKILL) — свойство `flock(2)`; в man упомянуто только «dropped when the file is closed» |
| Идиома `FLOCKER` — скрипт сам себя перезапускает под замком | там же | короче, но замок на файле скрипта; для трёх скриптов нужен общий файл — форма с дескриптором |

### Q6. Уборка после прогона
| Что есть | Источник | Для нас |
| --- | --- | --- |
| `compose down` удаляет контейнеры и сети проекта; `-v` — именованные тома проекта; `--rmi local` — образы без собственного тега; `--remove-orphans` | [docker compose down](https://docs.docker.com/reference/cli/docker/compose/down/) | уборка — по имени проекта compose прогона, а не глобально |
| `image prune` по умолчанию — только висячие; `-a` — все неиспользуемые; `network prune` — **все** неиспользуемые сети; `system prune` — остановленные контейнеры, сети, висячие образы, кэш сборки; фильтры `label=`, `until=` | [Docker: prune](https://docs.docker.com/engine/manage-resources/pruning/) | **глобальные `prune` на A2 запрещены**: если демо в этот момент остановлено, уйдут его контейнеры и сети. Только с `--filter label=com.docker.compose.project=<проект прогона>` или явным списком; образы с хвостами-тегами (SHA веток) — удалять по шаблону репозитория, оставляя N последних |

### Q7. Память рядом с демо
| Что есть | Источник | Для нас |
| --- | --- | --- |
| При нехватке памяти ядро убивает любой процесс, «including Docker and other important applications»; демон Docker защищён сниженным `oom_score`, контейнеры — нет | [Docker resource constraints](https://docs.docker.com/engine/containers/resource_constraints/) | без лимитов прогон может убить контейнеры демо. Лимиты `--memory` / `mem_limit` на контейнеры прогона — в тестах `neral-e2e`, если их там нет; плюс проверка свободной памяти перед стартом |
| `systemd-run -p` ставит свойства ресурсов (`systemd.resource-control`) на юнит | [systemd-run(1)](https://manpages.ubuntu.com/manpages/noble/man1/systemd-run.1.html) | `MemoryMax` на юнит прогона ограничивает pytest и процессы на хосте (Chrome, подменная модель), но **не** контейнеры — они в cgroup `docker` |

### Q8. Неинтерактивный `apt` на 24.04
| Что есть | Источник | Для нас |
| --- | --- | --- |
| С 24.04 `needrestart` после `apt` **сам перезапускает** затронутые службы и в интерактиве, и без него | [Ubuntu Discourse, 2024-04-30](https://discourse.ubuntu.com/t/needrestart-changes-in-ubuntu-24-04-service-restarts/44671) | установка пакета из скрипта стенда может перезапустить службы (в т.ч. `docker`/`containerd`, если обновилась их библиотека) — то есть уронить демо |
| `NEEDRESTART_MODE=l` из `apt` на 24.04 игнорируется (баг) | [LP #2059337](https://bugs.launchpad.net/bugs/2059337), [LP #2068543](https://lists.snapcraft.io/archives/foundations-bugs/2024-June/517171.html) | `NEEDRESTART_MODE=l` из черновика `reg.sh` не защищает |
| `NEEDRESTART_SUSPEND=<непусто>` — хук `apt` не запускает `needrestart` вовсе; версия на noble 3.6-7ubuntu4.5 | [needrestart(1), noble](https://manpages.ubuntu.com/manpages/noble/man1/needrestart.1.html) | использовать `NEEDRESTART_SUSPEND=1` + `DEBIAN_FRONTEND=noninteractive`; `sudo` по умолчанию сбрасывает окружение — передавать через `sudo env …` или аргументами `sudo VAR=… apt-get` (так и в черновике) |
| `-o DPkg::Lock::Timeout=<сек>` — ждать замок `dpkg`; на замок списков (`apt-get update`) не распространяется | [Debian deity, 2024-04](https://lists.debian.org/deity/2024/04/msg00040.html) | `unattended-upgrades` на A2 может держать замок до ~10 мин; ставить таймаут; `update` — только если пакетов нет (идемпотентность через `dpkg -s`, как в `prep.sh`) |

### Q9. Долгий прогон и обрыв ssh
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Команда по ssh **без tty** при обрыве не получает SIGHUP и продолжает работать, сиротой; с `ssh -t` получает SIGHUP | [A. Ayer, 2012](https://www.agwa.name/blog/post/remote_ssh_commands_and_broken_connections), [dropbear, 2021](https://lists.ucc.gu.uwa.edu.au/pipermail/dropbear/2021q1/002288.html) | поведение неоднозначно: `run.sh` пишет в stdout через `tee` → при обрыве `tee` получает SIGPIPE на записи, конвейер рвётся посреди прогона, контейнеры теста остаются; `reg.sh` пишет в файл и доработает молча — разработчик не узнает итог |
| `systemd-run --unit=<имя>` запускает команду службой менеджера; `--wait` — ждать и вернуть код выхода; логи — `journalctl -u`; `--user` требует linger | [systemd-run(1), noble](https://manpages.ubuntu.com/manpages/noble/man1/systemd-run.1.html) | прогон — отдельным юнитом `e2e-run-<время>` (системным, с `--uid`, или пользовательским с `loginctl enable-linger`): обрыв ssh не задевает прогон; код выхода и лог — в `~/e2e-run/logs/<время>.{log,rc}`; машина разработчика переподключается и читает их (`tail -f`, затем `cat .rc`) |
| `tmux`/`nohup` | общая практика (по памяти модели) | рабочая альтернатива, но без кода выхода «из коробки» и без лимитов; `systemd-run` уже есть на Ubuntu, ничего не ставить |

### Q10. Создание в проекте A2 (API `v1`, прочитано 2026-10-10 ключом тестового проекта)
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Ключ тестового проекта: ограничен одним проектом, права включают `orders:create`, `servers:delete`, `networks:write`, `routers:write`, `security-groups:write`, `console:access`; нет `projects:read`; срок до 2027-01-08 | `GET /me` | прежний блок «нет `orders:create`/`servers:delete`» снят |
| Проект пуст: `GET /networks`, `/security-groups`, `/servers` — `[]` | `GET` | всё ниже ещё не создано |
| Роутер — **на тенант, один, уже есть**: `is_default: true`, `ACTIVE`; «ключ, ограниченный проектами, создавать [роутеры] не может»; `routers:write` — подключение/отключение сетей | `GET /routers`, `GET /networks/router`; openapi `POST /routers` | роутер **не создаём**: тестовая сеть подключается к роутеру тенанта (`POST /networks` с `router_id` или `POST /routers/{id}/networks`) |
| `POST /networks`: `name`, `cidr` (обяз.), `project_id`, `router_id` | openapi | сеть с подсетью — одним вызовом; CIDR не пересекать с сетью демо в том же тенанте (адрес — в `inventory.env`) |
| `POST /security-groups` (`name`, `project_id`) + `POST …/rules` (`direction`, `protocol`, `port_min/max`, `remote_ip`); группа `default` ставится всегда, в неё правил не добавить | openapi | своя группа `e2e-ssh`: `ingress tcp 22`. Исходящее — из `default` (в OpenStack `default` разрешает весь egress — по памяти модели, проверить на первой ВМ) |
| `POST /servers`: `tariff_id`, `image_id`, `username`, `extra_disks` (обяз.); `project_id` (обязателен для ключа с проектами), `network_ids` (`openstack_id` сетей; без них — «сеть проекта, создаётся автоматически»), `security_group_ids`, `assign_public_ip` (по умолчанию `true`), `public_key_auth`+`ssh_key_ids`, `password_auth`; имени ВМ в теле нет — `PATCH /servers/{id}` (`name`, `comment`) | openapi | на прогон: заказ + сразу `PATCH name=e2e-<время>-<sha>`, `comment`=срок жизни. `password_auth: false` |
| Публичный IP — плавающий адрес на порту приватной сети (у ВМ демо — так же, с `floating_ip_id`); выход ВМ наружу идёт через него | `GET /servers/{id}/interfaces`, `/external-ips` (ВМ демо, основной ключ) | выход в интернет есть и без SNAT роутера, если адрес выдан; у роутера тенанта `external_ips: []` — без публичного адреса выход не проверен |
| Ожидание: ответ `201` со статусом `creating` → `GET /servers/{id}` до `status=active` и `power_state=on`; `failed` — причина в кабинете; лимит API 60 запросов/с на пользователя, `429` + `Retry-After` | openapi (введение) | опрос раз в 5–10 с с общим таймаутом; затем ssh-цикл `BatchMode=yes ConnectTimeout=5 true` до успеха |
| Квоты тенанта: vCPU 2/15, RAM 4/50 ГБ, плавающие IP 0/5 (сеть); `compute.security_groups.limit: 0` при `network.security_groups.limit: -1` | `GET /tenant/quota` | 4 vCPU/16 ГБ помещаются (до 3 ВМ сразу). Странный лимит групп `compute` — проверить на первом создании группы |
| В кабинете у пользователя ключа один ssh-ключ (`home_grin`); `e2e_test_vm_ed25519` ещё не внесён | `GET /ssh-keys` | предусловие запуска — ключ ВМ в кабинете; скрипт находит его по имени |

### Q11. Ключ хоста новой ВМ
| Что есть | Источник | Для нас |
| --- | --- | --- |
| `accept-new`: новые ключи добавляются сами, **с изменённым ключом соединение отказывается**; `no` — пускает и с изменённым | [ssh_config(5)](https://man.openbsd.org/ssh_config#StrictHostKeyChecking) | `accept-new` защищает весь прогон после первого входа (TOFU); `no`+`/dev/null` — не защищает ничего |
| `UserKnownHostsFile` — список файлов, `none` отключает; `GlobalKnownHostsFile` — свой | там же | файл `known_hosts` в каталоге прогона: адреса пула повторяются — общий `~/.ssh/known_hosts` копил бы конфликты «host key changed» |
| cloud-init по умолчанию пишет ключи и отпечатки хоста в консоль (`emit_keys_to_console: true`) | [cloud-init modules](https://docs.cloud-init.io/en/latest/reference/modules.html) | в A2 есть `GET /servers/{id}/console-log` (ключ имеет `console:access`): если образ печатает отпечатки — сверить их до первого ssh и закрепить ключ вместо TOFU. Для ВМ демо основной ключ получил `403` — у тестовой ВМ проверить |

### Q12. Docker на чистой Ubuntu 24.04
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Штатно: ключ в `/etc/apt/keyrings/docker.asc`, `docker.sources` (deb822), пакеты `docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin`; версию можно закрепить; текущая 29.8.2 | [Docker: install on Ubuntu](https://docs.docker.com/engine/install/ubuntu/) (2026-10) | то же делает `devops/servers/a2-demo/setup.sh` — взять тот же блок |
| `get.docker.com`: «не рекомендуется для production», ставит последнюю версию без подтверждения (возможен скачок мажорной), не для обновления | там же; [docker/docker-install](https://github.com/docker/docker-install) | не брать: нет закрепления версии, расхождение с A2-демо |
| В архиве Ubuntu `docker.io` 29.1.3 (`noble-updates`) | [Launchpad docker.io-app](https://launchpad.net/ubuntu/noble/+source/docker.io-app) | запасной путь, если `download.docker.com` медленен из A2: зеркало Ubuntu ближе; но compose — отдельный пакет, версия отстаёт |
| Первая загрузка Ubuntu держит замок `dpkg` (`unattended-upgrades`) | Q8 выше | `-o DPkg::Lock::Timeout=600` остаётся; `NEEDRESTART_SUSPEND=1` — только ради скорости |

### Q13. Доставка кода на одноразовый хост
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Тестам нужен настоящий репозиторий, не снимок: `git grep` (T3 service-contract), `git diff <base>` в `reports/scripts/check.sh` | код `neral-e2e`, `reports` | `git archive` не подходит; нужен `git` на ВМ |
| Полные бандлы всех ссылок: `reports` 1,3 МБ, `demo` 6,7 МБ, `e2e` 0,2 МБ, `devops` 0,1 МБ; LFS нет | замер 2026-10-10 | ~8 МБ на прогон; инкремент (В1) на свежем хосте не нужен — каждый раз полный бандл нужных веток |
| `updateInstead` обновляет рабочее дерево при push в текущую ветку, если оно чисто; иначе отказ | `git help config` 2.43 | push в рабочий репозиторий возможен, но push требует `git init --bare` заранее и `GIT_SSH_COMMAND` с опциями прогона |
| Бандл — одним потоком по тому же ssh (`git bundle create - <ветки> \| ssh … 'cat > r.bundle'`), `verify`, `clone`, затем `git worktree add` для второй ветки `e2e` (`main` и `test/<задача>` из одного клона) | [git-bundle](https://git-scm.com/docs/git-bundle) | без настройки `remote` у разработчика, тот же механизм, что в черновиках |

### Q14. Гарантированное удаление ВМ
| Что есть | Источник | Для нас |
| --- | --- | --- |
| bash выполняет `trap … EXIT` и при INT/TERM/HUP; SIGKILL, сон/выключение машины разработчика — не перехватить | Q4 выше | рубеж 1: `trap` → сбор итогов (с таймаутом) → удаление |
| `DELETE /servers/{id}?delete_volumes=true` → `{"success": true}`; отдельно `DELETE /servers/{id}/external-ips/{ipId}` | openapi | удалять с дисками; дождаться `404`/`deleted` |
| В OpenStack удаление ВМ **отвязывает** плавающий IP, но он остаётся за проектом до явного удаления (поведение зависит от облака/версии) | [OpenStack ML, 2016](https://lists.openstack.org/pipermail/openstack/2016-February/015324.html), [RH bug 1379385](https://bugzilla.redhat.com/show_bug.cgi?id=1379385) | перед удалением ВМ — явный `DELETE …/external-ips/{id}`; после — проверка `GET /tenant/quota` → `network.floating_ips.used` (иного списка адресов в API нет) |
| Ключ ограничен тестовым проектом — видит только тестовые ВМ | `GET /me` | рубеж 2: уборщик в начале каждого запуска — удалить ВМ проекта старше срока жизни (по `created_at`/`comment`), не трогая ВМ живого параллельного прогона |
| Самоуничтожение изнутри ВМ требует положить на ВМ ключ с `servers:delete` и `orders:create` на весь проект; ключи выпускаются только в кабинете | openapi (введение) | **не делать**: ВМ исполняет сторонние образы, утечка ключа = право заказывать и удалять. Вместо этого `shutdown -P +<срок>` внутри ВМ — ограничивает работу, но списание за выключенную ВМ не подтверждено |
| `systemd-run --user --on-active=<срок>` на машине разработчика | [systemd-run(1)](https://manpages.ubuntu.com/manpages/noble/man1/systemd-run.1.html) | рубеж 3 (необязательный): переживает падение скрипта, но не выключение ноутбука |

### Q15. Docker Hub
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Анонимно — 100 pull / 6 ч на IPv4 или IPv6 /64; Personal — 200 / 6 ч; платные — без лимита; отдельный «abuse»-лимит — тысячи запросов/мин | [Docker Hub usage](https://docs.docker.com/docker-hub/usage/) (2026-10) | действующие числа |
| Объявленные 10 pull/ч для анонимных с 2025-04-01 **не введены**; будущие изменения — с уведомлением за 6 мес. | [Docker blog, 2025](https://www.docker.com/blog/revisiting-docker-hub-policies-prioritizing-developer-experience/), [The Register 2025-02-22](https://www.theregister.com/2025/02/22/docker_hub_pull_limits/) | на 2026-10 лимит прежний |
| Pull = манифест (GET); мультиархитектурный — по разу на архитектуру; `HEAD` не считается; остаток — заголовки `ratelimit-limit/remaining` на `ratelimitpreview/test` | [pull usage and limits](https://docs.docker.com/docker-hub/usage/pulls/) | счёт — в начале и конце прогона в лог, без расхода |
| Образов Hub в прогоне: `reports` compose ~11, `reports-llm` ~4, `demo` ~4, `check.sh` (hadolint, python, postgres, prometheus…), `docker:29-dind`; fakehost получает образы `docker save \| load`, не из Hub | код репозиториев | ~25–35 pull на прогон — под лимитом; риск — повторные прогоны с того же адреса за 6 ч и адрес из пула с чужим расходом. Тянуть всё в фазе подготовки, один раз, до параллельных сессий |

### Q16. Параллельные pytest-сессии
| Что есть | Источник | Для нас |
| --- | --- | --- |
| Для одновременных запусков `basetemp` должен быть свой у каждого; `--basetemp` очищается «вслепую» перед запуском | [pytest: tmp_path](https://docs.pytest.org/en/stable/how-to/tmp_path.html) | `--basetemp=<run>/<сессия>/tmp` у каждой сессии |
| Имя проекта compose: `-p` > `COMPOSE_PROJECT_NAME` > `name:`; уникальное имя — штатная изоляция копий | [Compose: project name](https://docs.docker.com/compose/how-tos/project-name/) | тесты уже так делают: `e2e-rs-<uuid>`, `e2e-fakehost-<uuid>`, `reports-schema-$$` |
| Порты: `127.0.0.1::5432` (ядро выбирает), `free_port()` через `bind(0)` | `e2e/lib/pg.py`, `rs_stand.py` | конфликтов почти нет; `free_port()` — гонка «узнал → занял» между сессиями, редкая |
| `pytest-xdist` — новая зависимость | — | не нужна: три процесса `&` + `wait <pid>` с кодом каждого; общий том кэша pip `neral-reports-pip` — допустимо |

### Q17. Сбор артефактов
| Что есть | Источник | Для нас |
| --- | --- | --- |
| `pytest --junit-xml=path` | [pytest: output](https://docs.pytest.org/en/stable/how-to/output.html) | у каждой сессии свой XML и лог |
| Поток `ssh vm 'tar czf - -C <run> logs reports' \| tar xzf - -C <локально>` | общая практика | не требует `rsync`; одна команда; в `trap` с `timeout` — неудачный сбор не мешает удалению |

## Выводы для спеки
- **В1 — доставка кода бандлами.** Полный бандл по имени ветки при первом переносе, далее инкрементальный от метки
  последнего переноса; на A2 — `git bundle verify` перед `fetch`, при отказе — полный бандл; прогон — по SHA из бандла.
  → требование к `push`-части скриптов стенда; ни `git remote` у разработчика, ни голых репозиториев на A2.
  → [git-bundle](https://git-scm.com/docs/git-bundle).
- **В2 — правило `ufw` сузить.** Вместо `allow from 172.16.0.0/12` (все порты хоста для всех сетей Docker) —
  `allow proto tcp from <подсети сетей прогона> to <адрес docker0> port <порт подменной модели> comment e2e-regression`;
  подсети брать из `docker network inspect` в момент прогона: пулы Docker по умолчанию включают `192.168.0.0/16`, и
  `172.16.0.0/12` при исчерпании не покрывает новые сети. → решение «узкое правило» и критерий приёмки «после прогона
  правила нет». → [iptables(8)](https://manpages.ubuntu.com/manpages/noble/man8/iptables.8.html),
  [ufw(8)](https://manpages.ubuntu.com/manpages/noble/man8/ufw.8.html), [Docker networking](https://docs.docker.com/engine/network.md).
  Требует согласия владельца: меняет его решение 2026-10-10 по форме правила (не по сути «временно»).
- **В3 — снятие правила в три рубежа.** (1) `trap EXIT` в bash; (2) страховочный таймер `systemd-run --on-active`
  со снятием правила — на SIGKILL/OOM; (3) проверка и снятие остатков `e2e-regression` при каждом запуске скриптов
  стенда — на перезагрузку. → риск «правило осталось» закрыт; проверка — `ufw status | grep e2e-regression`.
  → [systemd-run(1)](https://manpages.ubuntu.com/manpages/noble/man1/systemd-run.1.html), [Austin Group 621](https://www.austingroupbugs.net/view.php?id=621).
- **В4 — один прогон и уборка только своего.** Общий `flock -n` на `~/e2e-run/.lock` во всех скриптах; уборка — по
  проекту compose и шаблону тегов прогона; глобальные `docker * prune` на A2 запрещены (снесут остановленное демо).
  → [flock(1)](https://manpages.ubuntu.com/manpages/noble/man1/flock.1.html), [Docker prune](https://docs.docker.com/engine/manage-resources/pruning/).
- **В5 — `apt` без перезапуска служб демо.** `DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1`,
  `-o DPkg::Lock::Timeout=600`, установка только отсутствующих пакетов; `NEEDRESTART_MODE=l` на 24.04 не работает.
  → [Ubuntu Discourse](https://discourse.ubuntu.com/t/needrestart-changes-in-ubuntu-24-04-service-restarts/44671), [needrestart(1)](https://manpages.ubuntu.com/manpages/noble/man1/needrestart.1.html).
- **В6 — прогон отвязан от ssh.** Запуск юнитом `systemd-run`, лог и код выхода в файлах `~/e2e-run/logs/`;
  машина разработчика только запускает, следит и забирает итог. → требование «обрыв ssh не меняет исход прогона».
  → [systemd-run(1)](https://manpages.ubuntu.com/manpages/noble/man1/systemd-run.1.html), [Ayer 2012](https://www.agwa.name/blog/post/remote_ssh_commands_and_broken_connections).
- **В7 — память.** Перед стартом — проверка свободной памяти (порог задать в спеке после замера на A2);
  лимиты памяти на контейнеры прогона — вопрос к тестам `neral-e2e`; `MemoryMax` юнита ограничивает только хостовые
  процессы. → [Docker resource constraints](https://docs.docker.com/engine/containers/resource_constraints/).

Временная ВМ (дополнение):
- **В8 — инфраструктура проекта: один раз, идемпотентно.** Скрипт находит по имени или создаёт сеть `e2e-net`
  (CIDR не пересекается с сетью демо, подключена к роутеру тенанта) и группу `e2e-ssh` (`ingress tcp 22`); роутер не создаёт — он общий
  на тенант и ключу проекта недоступен. На прогон — только ВМ: `project_id`, `network_ids`, `security_group_ids`,
  `assign_public_ip: true`, вход только по ключу, затем `PATCH name/comment`. → требование «повторный запуск не
  плодит сетей и групп». → `GET /routers`, `/me`, openapi A2.
- **В9 — готовность в два шага с таймаутами.** `status=active` + `power_state=on` + публичный адрес (опрос 5–10 с, лимит
  API 60/с), затем ssh-цикл до входа, затем ожидание замка `dpkg`. Таймауты — в спеке; превышение = удалить ВМ и
  выйти с ошибкой. → openapi A2.
- **В10 — ключ хоста: свой `known_hosts` на прогон + `accept-new`**, с закреплением по отпечаткам из
  `console-log`, если образ их печатает. `StrictHostKeyChecking=no` и `/dev/null` — запрещены. → [ssh_config(5)](https://man.openbsd.org/ssh_config).
- **В11 — Docker из apt-репозитория Docker** тем же блоком, что `setup.sh` A2-демо, версия закреплена; `get.docker.com`
  — нет. Код — полными бандлами нужных веток одним потоком по ssh, `clone` + `worktree` (две ветки `e2e`); `git archive`
  не годится (тесты читают git). → [Docker install](https://docs.docker.com/engine/install/ubuntu/), [git-bundle](https://git-scm.com/docs/git-bundle).
- **В12 — удаление в три рубежа, и адрес тоже.** (1) `trap EXIT` → сбор итогов с таймаутом → снять внешний адрес →
  `DELETE ?delete_volumes=true` → дождаться исчезновения; (2) уборщик в начале каждого запуска удаляет ВМ проекта
  старше срока жизни; (3) внутри ВМ `shutdown -P +<срок>`. Ключ API на ВМ не класть. Проверка чистоты — ВМ проекта нет,
  `floating_ips.used` не вырос. → openapi A2, [OpenStack ML](https://lists.openstack.org/pipermail/openstack/2016-February/015324.html).
- **В13 — Docker Hub: анонимно, но один раз.** Лимит 100/6 ч на IP, прогон ~25–35 pull — помещается; все образы тянуть в
  фазе подготовки, остаток лимита писать в лог до и после. Вход в Docker Hub — только если упрёмся (решение владельца).
  → [Docker Hub usage](https://docs.docker.com/docker-hub/usage/).
- **В14 — три сессии одновременно без новых зависимостей**: сборка образов и pull — последовательно до старта; затем
  `pytest` задачи, регрессия и `make check` фоновыми процессами со своими `--basetemp`, `--junit-xml`, логом; итог —
  коды всех трёх. Изоляция compose и портов в тестах уже есть. → [pytest tmp_path](https://docs.pytest.org/en/stable/how-to/tmp_path.html), [Compose project name](https://docs.docker.com/compose/how-tos/project-name/).
- **В15 — обрыв связи не убивает прогон сразу.** Тесты на ВМ — юнитом `systemd-run` (В6); скрипт разработчика при
  обрыве ssh переподключается N раз, прежде чем `trap` удалит ВМ; итог — файлы `.rc` и логи на ВМ.

## Не подтверждено
- Сохраняются ли transient-юниты `systemd` после перезагрузки: man не говорит прямо; по расположению в
  `/run/systemd/transient` (tmpfs) — нет (вывод, не цитата). На В3 не влияет — рубеж (3) покрывает.
- Что `flock` снимается ядром при SIGKILL: свойство `flock(2)` по памяти модели; в `flock(1)` — только «при закрытии файла».
- Точный текст `receive.denyCurrentBranch=updateInstead` в git-config не дочитан (страница слишком длинная) —
  альтернатива В1 отвергнута по другим причинам, проверять не нужно.
- Используют ли репозитории git-lfs — не проверено (гипотеза: нет); проверить `git lfs ls-files`/`.gitattributes`.
- Может ли `needrestart` на A2 перезапустить именно `docker`/`containerd` при установке пакетов из `reg.sh` —
  гипотеза; зависит от того, какие библиотеки обновятся. `NEEDRESTART_SUSPEND=1` снимает вопрос.
- Порог свободной памяти для старта прогона — замер на A2 (демо + прогон), источника нет.

Временная ВМ (дополнение):
- Выход ВМ в интернет без публичного адреса через роутер тенанта (`external_ips: []`) — не проверен; со схемой «публичный
  адрес на ВМ» не нужен.
- Разрешает ли группа `default` тестового проекта весь исходящий трафик — по умолчанию OpenStack да (память модели); группы в
  проекте пока нет в списке.
- Освобождает ли A2 плавающий адрес при `DELETE /servers` — не документировано; В12 снимает адрес явно.
- `compute.security_groups.limit: 0` — может помешать созданию группы; проверить на первом вызове.
- Печатает ли образ Ubuntu 24.04 A2 отпечатки ключей хоста в `console-log` и какое право нужно (`console:access`?).
- Списывает ли A2 деньги за выключенную ВМ; `min_period: 24` у тарифов — уточняет владелец.
- Время установки Docker и подготовки ВМ, скорость `download.docker.com` из A2 — замер на первом прогоне; источника нет.
- Есть ли `git` в образе Ubuntu A2 (в cloud-образах Ubuntu обычно есть — память модели); ставить явно.

## Источники
- [git-bundle](https://git-scm.com/docs/git-bundle) — 2026-10-10
- [git-lfs issue #1755](https://github.com/git-lfs/git-lfs/issues/1755) — 2026-10-10
- [Docker: packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/) — 2026-10-10
- [Docker networking overview (default address pools)](https://docs.docker.com/engine/network.md) — 2026-10-10
- [dockerd reference](https://docs.docker.com/reference/cli/dockerd/) — 2026-10-10
- [docker run --add-host](https://docs.docker.com/reference/cli/docker/container/run/#add-host) — 2026-10-10
- [Docker Engine v29 blog](https://www.docker.com/blog/docker-engine-version-29/) — 2026-10-10
- [docker compose down](https://docs.docker.com/reference/cli/docker/compose/down/) — 2026-10-10
- [Docker: prune unused objects](https://docs.docker.com/engine/manage-resources/pruning/) — 2026-10-10
- [Docker: resource constraints](https://docs.docker.com/engine/containers/resource_constraints/) — 2026-10-10
- [chaifeng/ufw-docker](https://github.com/chaifeng/ufw-docker) — 2026-10-10
- [Docker forum: service on host localhost](https://forums.docker.com/t/how-can-a-docker-container-reach-a-service-that-s-only-listening-on-localhost-of-the-host-machine/148364) — 2026-10-10
- [iptables(8), noble](https://manpages.ubuntu.com/manpages/noble/man8/iptables.8.html) — 2026-10-10
- [ufw(8), noble](https://manpages.ubuntu.com/manpages/noble/man8/ufw.8.html) — 2026-10-10
- [systemd-run(1), noble](https://manpages.ubuntu.com/manpages/noble/man1/systemd-run.1.html) — 2026-10-10
- [systemd.unit(5), noble](https://manpages.ubuntu.com/manpages/noble/man5/systemd.unit.5.html) — 2026-10-10
- [flock(1), noble](https://manpages.ubuntu.com/manpages/noble/man1/flock.1.html) — 2026-10-10
- [needrestart(1), noble](https://manpages.ubuntu.com/manpages/noble/man1/needrestart.1.html) — 2026-10-10
- [needrestart changes in Ubuntu 24.04](https://discourse.ubuntu.com/t/needrestart-changes-in-ubuntu-24-04-service-restarts/44671) — 2026-10-10
- [Launchpad #2059337](https://bugs.launchpad.net/bugs/2059337), [#2068543](https://lists.snapcraft.io/archives/foundations-bugs/2024-June/517171.html) — 2026-10-10
- [Debian deity: apt lock timeout](https://lists.debian.org/deity/2024/04/msg00040.html) — 2026-10-10
- [Austin Group bug 621 (EXIT trap on signals)](https://www.austingroupbugs.net/view.php?id=621) — 2026-10-10
- [Greg's wiki: SignalTrap](https://mywiki.wooledge.org/SignalTrap) — 2026-10-10
- [A. Ayer: remote ssh commands and broken connections (2012)](https://www.agwa.name/blog/post/remote_ssh_commands_and_broken_connections) — 2026-10-10
- [dropbear list: remote program after ssh ends (2021)](https://lists.ucc.gu.uwa.edu.au/pipermail/dropbear/2021q1/002288.html) — 2026-10-10
- [A2Cloud API v1 (openapi.json), `GET /me`, `/routers`, `/networks/router`, `/tenant/quota`, `/ssh-keys`](https://my-api.a2-cloud.ru/api/v1) — 2026-10-10
- [ssh_config(5): StrictHostKeyChecking, UserKnownHostsFile](https://man.openbsd.org/ssh_config) — 2026-10-10
- [cloud-init: modules (ssh, keys to console)](https://docs.cloud-init.io/en/latest/reference/modules.html) — 2026-10-10
- [Docker: install Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu/) — 2026-10-10
- [docker/docker-install](https://github.com/docker/docker-install) — 2026-10-10
- [Launchpad: docker.io-app в noble](https://launchpad.net/ubuntu/noble/+source/docker.io-app) — 2026-10-10
- [git-config: receive.denyCurrentBranch](https://git-scm.com/docs/git-config) (локально `git help config`, 2.43) — 2026-10-10
- [OpenStack ML: floating ip (2016)](https://lists.openstack.org/pipermail/openstack/2016-February/015324.html), [Red Hat bug 1379385](https://bugzilla.redhat.com/show_bug.cgi?id=1379385) — 2026-10-10
- [Docker Hub usage and limits](https://docs.docker.com/docker-hub/usage/), [pull usage](https://docs.docker.com/docker-hub/usage/pulls/) — 2026-10-10
- [Docker blog: Revisiting Docker Hub policies (2025)](https://www.docker.com/blog/revisiting-docker-hub-policies-prioritizing-developer-experience/) — 2026-10-10
- [The Register: Docker delays Hub pull limits (2025-02-22)](https://www.theregister.com/2025/02/22/docker_hub_pull_limits/) — 2026-10-10
- [pytest: tmp_path](https://docs.pytest.org/en/stable/how-to/tmp_path.html), [pytest: output / JUnit XML](https://docs.pytest.org/en/stable/how-to/output.html) — 2026-10-10
- [Docker Compose: project name](https://docs.docker.com/compose/how-tos/project-name/) — 2026-10-10
