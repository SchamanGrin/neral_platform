# e2e-stand-a2 — актуальная практика

Собрано 2026-10-10 (WebSearch, WebFetch: git-scm.com, docs.docker.com, manpages.ubuntu.com для noble, Ubuntu
Discourse, Launchpad). Для спеки `tasks/e2e-stand-a2/spec.md`. Черновики, к которым относятся выводы, —
`tasks/e2e-stand-a2/draft/` (`prep.sh`, `run.sh`, `reg.sh`).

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
