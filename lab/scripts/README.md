# `lab/scripts` — доверенные команды `lab-ctl`

| Файл | Назначение |
| --- | --- |
| `gitea_api.py` | клиент admin API Gitea: head, статусы, создание/отзыв задания (C2), read-only deploy-доступ для fetch (F) |
| `solution_snapshot.py` | подготовка снимка каталогов решения на точном SHA для доставки на ВМ задания (C1) |
| `fetch_solution.py` | получение точного commit задания из Gitea в закрытый временный mirror и снимок (C1) |
| `deliver_solution.py` | SSH-доставка проверенного снимка на подготовленную ВМ задания (C1, блок 3a) |
| `receive_solution.py` | доверенный приём payload из stdin и атомарная публикация release на ВМ (C1, блок 3a) |
| `activate_solution.py` | активация доставленного release в рабочем runtime ВМ и честный state деплоя (C1, блок 3b) |
| `install_runtime.py` | идемпотентная установка платформенных файлов и каталогов на уже подготовленной ВМ (C1, блок 4a) |
| `render_page.py` | статическая страница задания `state/page/index.html`: только реквизиты кандидата из allowlist (FR-12, ADR-029; #37 блок 2a) |
| `deploy_assignment.py` | автодеплой на `lab_ctl`: точный SHA → снимок → доставка → активация на ВМ → commit status; `poll-once` для таймера 30 с (#37 блок 2b) |
| `lab_dispatch.py` | entrypoint ВМ задания (узкий sudo): активация release и обновление страницы задания (#37 блок 2b) |
| `install_entry.py` | внешний HTTPS-вход задания на `lab_ctl`: рендер ssh/Caddy конфигурации и установка/остановка юнитов ([`lab/deploy/entry.md`](../deploy/entry.md); #37 блок 2c) |
| `lab_lifecycle.py` | операторская сдача/проверка/удаление Lab (#42): фиксация submitted/deployed SHA, отзыв доступа, закрытие входа, STOPPED с дисками, ручные `review-start`/`destroy`, сдача по `candidate_deadline` |
| `examiner_review.py` | операторский просмотр сданного решения после `review-start` (#49): SSH-туннель с loopback на `lab_ctl`, проверки сдачи/SHA/входа/host key, закрытие туннеля |

## Снимок решения: `solution_snapshot.py`

~~~bash
python3 lab/scripts/solution_snapshot.py \
  --repo /var/lib/neral/mirror/retail-demo.git \
  --assignment-id retail-demo \
  --sha 2dc320d07d6c545895e0b70f68f2ea479d775859 \
  --output-parent ~/.local/state/neral/deploy
~~~

Результат — каталог `<output-parent>/<assignment_id>/<sha>/` с содержимым поддерживаемых путей
решения и `manifest.json`; в stdout печатается JSON `{"destination", "manifest", "reused"}`,
отказ — код 2 и сообщение в stderr без содержимого файлов и адресов.

- Вход — **локальный** bare/обычный Git mirror; получения mirror из Gitea и credentials здесь нет
  (следующий блок C1). SHA — полные 40 hex; ветка, тег, дерево или блоб отказом, объект должен быть
  `commit`.
- Доставляются только обычные файлы путей `airflow/dags/`, `dbt/`, `bi/`. Прочие файлы корня
  (`docker-compose.yml`, `Dockerfile`, `README.md`) не попадают. Внутри разрешённых каталогов
  symlink, gitlink/submodule и опасные/неоднозначные имена (управляющие символы, `.`/`..`, `.git`,
  регистровые коллизии) — отказ, а не пропуск. Строгий allowlist BI из `lab/runtime/lab.sh
  bi-deploy` (только `api/*.py`, `frontend/src`, `frontend/public`) применяется runtime-ом при
  деплое; подготовка его не ослабляет и не дублирует.
- Mirror недоверенный: дерево не checkout-ится, читаются только объекты (`ls-tree` +
  `cat-file --batch`), поэтому `.gitattributes`, фильтры, hooks и конфиг mirror не исполняются
  и не меняют байты. Git запускается без shell, с `GIT_CONFIG_NOSYSTEM`, пустым `GIT_CONFIG_GLOBAL`,
  `--no-replace-objects` и без унаследованного `GIT_DIR`. Repo-local config зеркала не даёт внешних
  эффектов: `GIT_NO_LAZY_FETCH=1` запрещает неявную загрузку отсутствующих объектов из
  promisor-remote (partial clone), `GIT_ALLOW_PROTOCOL` без значений запрещает любой транспорт.
  Недостающий объект — отказ, а не загрузка (проверено на локальном promisor-clone, без сети).
- Права: каталоги ровно 0700, файлы и `manifest.json` 0600. `output-parent` — существующий каталог
  вне репозитория, ровно 0700, не symlink; существующий каталог задания тоже должен быть ровно
  0700 — другой режим (0755/0750 и др.) и чужой владелец отказ, права чужой структуры молча не
  меняются. Подготовка идёт в staging внутри `<output-parent>/<assignment_id>/` и публикуется
  только после сверки всех путей, размеров и sha256. Публикация — атомарный
  `renameat2(RENAME_NOREPLACE)`; POSIX `rename` заменял существующий ПУСТОЙ каталог, поэтому
  предварительной проверки `exists` было недостаточно. Теперь занятый destination (в том числе
  чужой пустой каталог) не заменяется и не удаляется: он либо сверяется с объектами commit, либо
  даёт явный отказ; при отказе staging удаляется. Нужен Linux с `renameat2` (glibc ≥ 2.28);
  система без него — явный отказ, а не замена.
- Повтор того же задания/SHA безопасен: существующий снимок сверяется не с собственным
  `manifest.json`, а с блобами текущего commit (`ls-tree` + `cat-file`) — размеры и sha256. Согласованная
  подмена файла вместе с его записью в manifest, удаление записи с файлом, дополнение или чужой
  destination не выдаются готовыми: явный отказ. Той же сверкой принимается снимок, появившийся при
  конкурентной публикации (`reused: true`).
- Deadline: чтения pipe git (`ls-tree -r`, `cat-file --batch`) ограничены общим deadline
  (`GIT_TIMEOUT`, в API — параметр `git_timeout`), чтение stdout ограничено по размеру, зависший
  дочерний процесс завершается и собирается на любой ошибке.
- Лимиты: 2000 файлов, 1 МиБ на файл, 20 МиБ суммарно (те же значения, что у шаблона в
  `gitea_api.py`); список дерева читается с пределом 4 МиБ.
- Отсутствие `airflow/dags/`, `dbt/`, `bi/` — не ошибка: снимок может быть пустым. Предметные
  формулы, качество решения и обязательность компонентов подготовка не проверяет.
- Требуется системный `git`, сторонних пакетов нет. Тесты:
  `python3 -m unittest discover -s lab/scripts -p 'test_*.py'`.

## Получение commit задания из Gitea: `fetch_solution.py`

~~~bash
export GITEA_URL=https://<gitea-host>                 # голый https://host[:port]
export GITEA_CA_FILE=/etc/neral/gitea.crt            # необязательно: только штатный CA
export GITEA_DEPLOY_USER=lab-deploy                  # read-only пользователь
export GITEA_DEPLOY_TOKEN_FILE=/var/lib/neral/state/gitea-deploy-token   # 0600, свой uid
python3 lab/scripts/fetch_solution.py --assignment-id retail-demo \
  --sha 2dc320d07d6c545895e0b70f68f2ea479d775859 --output-parent ~/.local/state/neral/deploy
~~~

- Команда сама получает объекты ровно одного commit из приватного repo `assignments/<assignment_id>`
  и вызывает принятый `solution_snapshot.create_snapshot`; снимок и его сверка не дублируются.
  URL repo строит программа (`<GITEA_URL>/assignments/<assignment_id>.git`): remote, ветка, тег,
  сокращённый SHA и токен аргументами не принимаются. Ветка/тег вместо полного 40-hex SHA —
  отказ до запуска git. Получение идёт по SHA, а не по head ветки.
- Токен читается только из `GITEA_DEPLOY_TOKEN_FILE`: обычный файл ровно 0600, владелец — текущий
  uid, не symlink, одна строка без пробелов и управляющих символов. Значение не попадает в argv,
  URL, окружение, временные файлы и результат: пароль читает одноразовый askpass-скрипт 0700,
  которому передаётся только путь к файлу. `GITEA_URL` — голый `https://host[:port]` без path,
  userinfo, query и fragment; неоднозначный host отвергается.
- Получение: собственный bare mirror 0700 в закрытом временном каталоге. Каталог mirror
  создаётся программой с правами 0700 до `git init` и проверяется после него, поэтому `umask`
  пользователя его не раскрывает (остальное содержимое закрыто родителем 0700).
  `git fetch --no-tags --depth=1 <https-url> <sha>` без checkout, submodules, LFS, smudge, hooks и
  фильтров. Затем объект обязан быть `commit` (тег/дерево/блоб — отказ), после чего готовится снимок.
  Повтор того же задания/SHA даёт `status: reused`; mirror между вызовами не сохраняется.
- Лимиты недоверенного получения (простое Linux-средство, не квота ФС):
  - Приём — всегда одним pack: `-c fetch.unpackLimit=1 -c transfer.unpackLimit=1` (константа
    `PACK_UNPACK_LIMIT`). Проверено на git 2.43: значение `0` этот Git **не** применяет и
    распаковывает мелкий fetch в россыпь loose objects, а при `1` любой непустой fetch остаётся
    одним pack (`objects/pack/*.pack` + `.idx`, loose objects нет — есть регрессия на локальном
    origin). Распаковка объектов в память/CPU снимка — отдельная граница.
  - Hard-лимит отдельного файла — 64 МиБ (`HARD_FILE_LIMIT`): каждый дочерний git запускается
    через системный `prlimit --fsize=<N> -- <git…>` и наследует `RLIMIT_FSIZE` всей своей process
    group (index-pack, askpass). Поэтому pack больше лимита обрывается на записи (index-pack
    погибает по SIGXFSZ, в `objects/pack` остаётся усечённый `tmp_pack_*` не больше лимита) и
    получение отказывает до снимка. Лимит задаётся только дочернему git: `RLIMIT_FSIZE` самого
    Python-процесса и других процессов не меняется. Перед первым git выполняется самопроверка
    `prlimit --fsize=<N> -- prlimit --fsize`: если системного `prlimit` нет или лимит не применился,
    — явный отказ, а не загрузка без границы.
  - Soft-лимиты своего временного каталога — 128 МиБ суммарно и 4096 файлов
    (`WORKDIR_TOTAL_LIMIT`, `WORKDIR_FILE_LIMIT`): проверяются опросом примерно раз в 100 мс
    (`LIMIT_POLL_INTERVAL`) во время работы дочернего git и ещё раз перед снимком. Ожидание pipe
    никогда не дольше интервала опроса, поэтому проверка работает и при молчащем stdout, и при
    постоянном потоке stderr; после EOF обоих pipe процесс ждётся такими же короткими шагами с
    проверкой каталога до своего выхода, плюс финальная проверка перед возвратом — иначе git мог бы
    закрыть оба pipe и продолжать писать. Обход не открывает файлы и не следует symlink (спецфайл
    или symlink проверку не подвешивает и не считается файлом). Ошибка обхода — отказ, а не «размер
    0»: пропускается только гонка с уже удалённым дочерним entry, а `PermissionError`/`EIO`,
    исчезновение или подмена самого каталога означают, что подтверждённых границ нет. Превышение
    любой границы и ошибка проверки — отказ, `SIGKILL` по всей своей process group (в том числе
    когда лидер уже вышел, а потомок продолжает писать) и уборка своего workdir; чужие процессы и
    файлы не затрагиваются.
  - Меньшие лимиты доступны только внутренним API (`FetchLimits`) для тестов; production
    принимает фиксированные значения и аргументами CLI не переопределяются.
- Честные ограничения этой границы: soft-лимиты не являются строгой квотой (между опросами
  возможен overshoot, ограниченный сверху размером одного файла и числом уже открытых записей),
  жёстко ограничен только отдельный файл; сетевой объём не считается строго ограниченным
  (лимит применяется к записи на диск, а не к трафику), а лимиты снимка (2000 файлов / 20 МиБ)
  остаются отдельной проверкой `solution_snapshot.py`. Это граница текущего R&D, а не production
  защита: для внешнего пилота по-прежнему нужна изоляция C6.
- Окружение git чистое: `GIT_CONFIG_NOSYSTEM`, отсутствующий `GIT_CONFIG_GLOBAL`,
  `GIT_ATTR_NOSYSTEM`, `GIT_NO_REPLACE_OBJECTS`, `GIT_TERMINAL_PROMPT=0`; наследованные `GIT_*`,
  credential helpers, пользовательский и системный config не используются. Запрещены
  file/ext/ssh-протоколы (`GIT_ALLOW_PROTOCOL=https`), redirects на другой origin
  (`http.followRedirects=false`), отключение проверки TLS (`http.sslVerify=true`), рекурсия
  submodules (`fetch.recurseSubmodules=false`) и неявная загрузка отсутствующих объектов
  (`GIT_NO_LAZY_FETCH=1`). CA — только `GIT_SSL_CAINFO` из `GITEA_CA_FILE`. Токен не передаётся
  следующему процессу подготовки снимка, mirror и askpass удаляются при успехе и при отказе.
- Deadline `GIT_TIMEOUT` (120 с, в API — параметр `git_timeout`) на каждый git-вызов, чтение pipe
  ограничено по размеру. Каждый git запускается лидером отдельной POSIX-сессии: timeout, ошибка и
  отмена завершают **всю свою** process group (`SIGKILL` по группе) и собирают процесс, в том числе
  когда лидер уже вышел, а его потомки (`git-remote-https`, `index-pack`, askpass) ещё держат pipe;
  чужие процессы не трогаются. Свой временный каталог загрузки (mirror, askpass, template)
  удаляется в `finally` — и при успехе, и при отказе, и при `KeyboardInterrupt`, и при `SIGTERM`
  в CLI (обработчик превращает его в `SystemExit`, код выхода 128+15); отмена при этом не выдаётся
  за `FetchError`, а значимая ошибка очистки не глотается и не теряется: при отказе получения она
  добавляется в сообщение `FetchError`, при успешной публикации — отказ с путём уже
  опубликованного снимка, при отмене и неожиданном исключении — одна строка `предупреждение:` в
  stderr (тип исключения и код выхода сохраняются, текст — только путь и `strerror`, без токена,
  URL и сырого stderr). `SIGKILL` процесса не перехватывается —
  после него временный каталог может остаться (его путь вне state, содержимое не исполняется).
  Наружу отдаётся только классификация отказа (доступ, отсутствующий объект, сеть/TLS, код), сырой
  stderr не печатается: в нём бывают host и URL.
- Результат — JSON `{"assignment_id", "commit", "destination", "manifest", "reused", "status"}`
  без токена и URL; отказ — код 2 и сообщение без секретов. `output-parent` проверяется
  `create_snapshot` (ровно 0700, свой uid, не symlink, вне репозитория).
- Границы проверки: локально проверены конфигурация и валидация входа, безопасность файла токена,
  чистота окружения git, получение точного старого SHA с собственного локального git origin,
  отказ на отсутствующем объекте и на объекте-не-commit, deadline на зависшем и «залившем stderr»
  fake git, отсутствие токена в argv/выводе, повтор и очистка, завершение process group fake git
  при timeout, точные 0700 mirror под `umask 022`, очистка workdir при `KeyboardInterrupt`/
  неожиданном исключении, `SIGTERM` в CLI, сочетания сбоя очистки с успехом, отказом,
  `KeyboardInterrupt`, `SystemExit` и неожиданным исключением (код выхода и тип не меняются,
  сообщение видно в stderr; в сообщениях нет токена и адресов). Лимиты проверены локально:
  production-значения фиксированы, нормальный локальный origin даёт ровно один pack без loose
  objects; pack больше hard-лимита (настоящий git и fake git) отказывает до снимка, а его
  усечённый `tmp_pack_*` не больше лимита; потомок git наследует `RLIMIT_FSIZE`; soft-лимиты
  объёма и числа файлов срабатывают во время работы git, без stdout и под потоком stderr; опрос
  продолжается после закрытия обоих pipe и даёт отказ по лимиту раньше timeout; ошибка обхода
  (`scandir` EACCES/EIO, `stat` EACCES, исчезновение/подмена самого workdir) — явный отказ без
  запуска «вслепую», а удалённый дочерний entry — ожидаемая гонка, а не отказ;
  потомок, продолживший писать после выхода лидера, убивается вместе с группой; отсутствие
  `prlimit` и неприменённый лимит — явный отказ без запуска git; своего workdir и test-процессов
  после отказа не остаётся. Настоящая Gitea, TLS, права
  read-only токена и поведение
  её upload-pack (`want` по произвольному SHA, shallow) не проверялись: это отдельная живая
  приёмка. Тесты не доказывают настоящую аутентификацию и TLS.
- Остаточный риск живой приёмки: `git fetch --depth=1` скачивает все blobs commit, включая пути вне
  allowlist снимка; жёсткая граница здесь — 64 МиБ на файл (RLIMIT_FSIZE) и soft-лимиты 128 МиБ /
  4096 файлов на свой workdir. Soft-лимиты не строгая квота: overshoot между опросами возможен,
  а трафик (сетевой объём) этими лимитами не ограничивается. Снимок имеет собственные лимиты
  (2000 файлов / 20 МиБ / 1 МиБ на файл), но распаковку объектов в память/CPU не ограничивает;
  изоляция недоверенного исполнения — отдельный блок C6.

## SSH-доставка снимка: `deliver_solution.py`

~~~bash
python3 lab/scripts/deliver_solution.py \
  --repo /var/lib/neral/mirror/retail-demo.git \
  --assignment-id retail-demo \
  --sha 2dc320d07d6c545895e0b70f68f2ea479d775859 \
  --snapshot-parent ~/.local/state/neral/deploy \
  --assignment-state /var/lib/neral/state/yc-vm/retail-demo.json \
  --ssh-key /var/lib/neral/state/ssh/lab-task-vm_ed25519 \
  --known-hosts /var/lib/neral/state/ssh/lab-task-vm_known_hosts
~~~

Результат — JSON `{"assignment_id", "commit", "files", "bytes", "status", "snapshot_reused"}`,
где `status` — `delivered` или `reused` от receiver; отказ — код 2 и безопасное сообщение в stderr
без адреса ВМ, путей конфигурации, ключей и сырого вывода гостя. Команда **не** переключает runtime,
не пишет `deployed_sha` и не является готовым деплоем задания: runtime, страница и прокси —
следующие блоки C1.

- Вход — локальный Git mirror, assignment id и полный 40-hex SHA. Снимок готовится принятым
  `solution_snapshot.create_snapshot`; затем CLI независимо читает `manifest.json` снимка, сверяет
  каждый файл (размер, sha256, права 0600, каталоги 0700, отсутствие symlink/лишних файлов и путей
  вне allowlist) и ещё раз сверяет размер/хеш при потоковой отправке. Подменённый снимок не
  передаётся.
- `--assignment-state` — защищённый JSON 0600 нашего uid: `vm_id` (непустая строка), `public_ip`
  (literal IPv4/IPv6, не hostname и не ssh-опция), необязательный `assignment_id` (при наличии
  обязан совпасть), необязательный `status` (при наличии обязан быть `ready`). Это **кэш** A3:
  живое перечитывание адреса перед каждым ssh добавляет orchestration-блок; здесь cached IP не
  выдаётся за реализацию refresh.
- `--ssh-key` и `--known-hosts` — отдельные обычные файлы ровно 0600 нашего uid, не symlink.
  Host key обязан быть заранее закреплён bootstrap в отдельном known_hosts; при отсутствии pin для
  канонического literal-адреса — явный отказ **до** запуска ssh. Hashed known_hosts-записи не
  поддерживаются; bootstrap пишет обычную строку.
- SSH: `-F /dev/null`, `BatchMode=yes`, `IdentitiesOnly=yes`, `ForwardAgent=no`, `ForwardX11=no`,
  `StrictHostKeyChecking=yes`, `UpdateHostKeys=no`, `GlobalKnownHostsFile=/dev/null`, собственный
  `UserKnownHostsFile`, без ControlMaster и ProxyCommand, `ConnectTimeout=10`, `LogLevel=ERROR`.
  Логин по умолчанию — платформенный `ubuntu`; другой только через `--ssh-user` и проверку простого
  имени. Порт не настраивается (22). Удалённая команда — фиксированная
  `/usr/bin/sudo -n /usr/bin/python3 -I /usr/local/lib/neral/receive_solution.py`, без подстановки
  assignment/SHA и без shell-текста кандидата. `sudo -n` нужен потому, что release root принадлежит
  root; drop-in `/etc/sudoers.d/neral-receiver` ставит `install_runtime.py` — ровно эта команда с
  этими аргументами, без wildcard/SETENV и без `--release-root` (нестандартный `--ssh-user` такого
  правила не получит). Это ограничение пути доставки, а не снижение прав: A3 уже даёт логину
  `ubuntu` `NOPASSWD: ALL`. Payload уходит только в stdin; ключи, токены, cloud-конфиг и
  пользовательское SSH-окружение в него и в дочерний env не добавляются.
- Весь ssh-вызов ограничен deadline (300 с; внутренний API принимает меньшее значение для тестов),
  запускается лидером отдельной POSIX-сессии и при timeout/ошибке завершает **всю свою** process
  group (`SIGKILL` по группе) и собирает процесс. stdout ограничен 64 КиБ, stderr не накапливается
  и не печатается. Payload пишется в stdin и ответ читается одновременно, без deadlock. Это
  локальная граница: удалённый receiver имеет **свой** deadline (240 с) и сам убирает staging по
  нему; остановка локального ssh не доказывает удалённую очистку.
- Заголовок payload проверяется до запуска ssh: 2000 коротких путей снимка помещаются (общий предел
  4 МиБ, как предел списка дерева снимка), разрешённые 2000 файлов с патологически длинными путями,
  превысившими wire-заголовок, получают явный отказ до SSH.
- Успех требует structured ack receiver: ровно один JSON
  `{"status": delivered|reused, "assignment_id", "sha", "files", "bytes"}` с совпавшими
  assignment/SHA/числом файлов/объёмом. `exit 0` без корректного ack недостаточен. Потерянный,
  оборванный или несовпавший ack, timeout и ненулевой код — явный отказ «состояние неизвестно»:
  release мог быть доставлен, повтор безопасен, `deployed_sha` не записывается. Код 255 (соединение,
  аутентификация или host key) классифицируется так же, а не как «доставка не подтверждена»:
  обрыв связи возможен уже после успешной публикации.
- Повтор того же SHA безопасен на обоих концах: снимок переиспользуется после сверки с объектами
  commit, receiver принимает только совпавший release как `reused`. Другой SHA — отдельный каталог.
  Подмена или чужой каталог на ВМ не перезаписываются.
- Требуется системный `ssh`; сторонних пакетов нет. Тесты:
  `python3 -m unittest lab.scripts.test_deliver_solution`.

## Приём snapshot на ВМ: `receive_solution.py`

Это платформенный доверенный код ВМ задания, устанавливаемый `install_runtime.py` (блок 4a) в
`/usr/local/lib/neral/receive_solution.py`; доставка не передаёт ни путь, ни параметры receiver-а.
Корень release — фиксированный `/srv/lab/solutions` (0700, владелец root), его создаёт bootstrap;
receiver запускается через `sudo -n` и сам корень не создаёт; на настоящей ВМ в этом блоке он не
запускался. `--release-root` предусмотрен только установке/локальным тестам, кандидат его не задаёт,
и через sudo этот аргумент не разрешён.

- Вход — один payload на stdin: строка JSON-заголовка (`assignment_id`, `commit`, `files[]` с
  `path/size/sha256`, `total_bytes`, `total_files`) и сразу за ней содержимое файлов в порядке
  заголовка. Формат внутренний, без версии и совместимости; заголовок ≤4 МиБ (как предел списка
  дерева снимка), поэтому 2000 коротких путей доставляются. Заголовок, число файлов (≤2000),
  размер файла (≤1 МиБ), сумма (≤20 МиБ), SHA, пути и дубли проверяются до записи. Разрешены только
  относительные пути `airflow/dags/`, `dbt/`, `bi/` без traversal, `.git`, управляющих/неоднозначных
  имён и регистровых коллизий. Лишние байты после объявленных файлов — отказ.
- Весь приём ограничен собственным deadline CLI (240 с, меньше SSH-таймаута 300 с): alarm
  прерывает ожидание заголовка, тела и EOF, поэтому оборванный или зависший канал не удерживает
  receiver и staging. Малые значения deadline передаются только внутренним API/тестам, payload его
  не задаёт.
- Публикация: staging 0700 внутри `/srv/lab/solutions/<assignment_id>/`, каталоги 0700, файлы и
  `manifest.json` 0600, затем `renameat2(RENAME_NOREPLACE)` на `<assignment_id>/<sha>`. Существующий
  release не удаляется и не перезаписывается: совпавший с заголовком и своими хешами принимается
  как `reused`, пустой/чужой/подменённый — отказ. Ошибка убирает только свой staging; система без
  `renameat2` — явный отказ. Сбой уборки своего staging не глотается: при отказе он добавляется в
  сообщение, при отмене — предупреждение в stderr, успешный ack без уборки (в том числе в гонке за
  `reused`) не выдаётся; наружу идёт только относительное имя staging. Настоящий runtime не
  переключается: release — только каталог данных.
- Payload не импортируется и не исполняется: receiver только пишет байты и сверяет хеши; формулы,
  обязательность DAG/dbt/BI и качество решения не проверяются, пустые компоненты допустимы.
- Успех — одна строка structured ack в stdout; отказ — код 2 и безопасное сообщение в stderr без
  абсолютных путей окружения. Настоящие SSH/host key/TLS/ВМ и `/srv/lab/solutions` локальными
  тестами не проверяются: тесты подменяют SSH инертным fake-процессом, receiver запускают настоящим
  Python на временном каталоге и stdin (включая удержанный stdin с малым deadline: остановка на
  заголовке, теле и ожидании EOF с последующей уборкой staging), содержимое решения инертное;
  сбой уборки staging проверяется и прямым вызовом, и через подмену `_remove_staging` (включая
  успешную гонку за `reused`, где успешный ack не выдаётся).

## Активация release: `activate_solution.py`

Платформенная доверенная команда ВМ задания. Устанавливается bootstrap в `/opt/neral/lab/scripts`
рядом с копией receiver-а (для импорта; фиксированный путь receiver-а для доставки —
`/usr/local/lib/neral/receive_solution.py`), запускается как root платформы; `lab.sh`, `compose.yml`
и `state/base.env` к этому моменту разложены runtime B2. Полная orchestration fetch→A3
refresh→delivery→activate — следующий блок C1; здесь только activation path уже доставленного
release.

~~~bash
python3 lab/scripts/activate_solution.py \
  --assignment-id retail-demo \
  --sha 2dc320d07d6c545895e0b70f68f2ea479d775859 \
  --release-root /srv/lab/solutions \
  --runtime-dir /opt/neral/lab/runtime \
  --state-dir /var/lib/neral/state/deploy \
  --components dags,dbt,bi
~~~

Успех — JSON `{"assignment_id", "status": "ready", "attempted_sha", "deployed_sha", "step",
"partial", "blocked", "selected", "components"}` без путей окружения; отказ — код 2 и безопасное
сообщение в stderr. Команда не делает предметной оценки (формул/качества ROMI) и не является
бизнес-проверкой задания.

- Вход — assignment id, полный 40-hex SHA, платформенные пути (runtime/state/release-root) и
  **явный** `--components` (`dags,dbt,bi`; пустой выбор допустим). Release уже опубликован
  receiver-ом; команда заново сверяет manifest/файлы/размеры/хеши/права 0700/0600/allowlist и
  отсутствие symlink принятыми `receive_solution._verify_release/_scan_release`. Независимого
  набора хешей от commit на ВМ нет (delivery сверяет снимок на lab-ctl), поэтому проверяется
  согласованность release и его файлов; host-подмена файла вместе с manifest вне границы доверия
  этой команды. Ничего из release не импортируется и не исполняется на хосте.
- Рабочие bind-каталоги заданы платформой в `state/base.env` (`LAB_SOLUTION_DAGS`,
  `LAB_SOLUTION_DBT`). Команда проверяет абсолютный реальный путь, отсутствие symlink, владельца
  контейнера (DAG 50000:50000, dbt 10001:10001) и права без записи группе/другим; сами каталоги
  создаёт bootstrap, команда их не переименовывает. Код копируется **внутрь** существующего
  каталога (bind mount видит новые файлы), файлы 0644/каталоги 0755 с владельцем контейнера;
  прежний код компонента убирается, сгенерированное контейнерами (`__pycache__` у DAG, `target/`
  у dbt) сохраняется. Недоверенные symlink не создаются: рабочие каталоги открываются по шагам
  (`O_NOFOLLOW|O_DIRECTORY`, файлы — через `dir_fd`), подменённый symlink/спецфайл — явный отказ,
  а не запись наружу. Сохраняемый entry обязан остаться настоящим каталогом, а пути release
  внутри сгенерированных каталогов (`dags/__pycache__`, `dbt/target`) отвергаются до мутаций:
  это не код решения и они не перезаписываются.
- Порядок: при изменении DAG — `lab.sh stop`, копирование DAG/dbt, `lab.sh start`; затем
  `lab.sh health`; выбранный dbt — `lab.sh dbt -- parse --project-dir /solution` в контейнере;
  выбранный DAG — фиксированный DagBag-чек внутри `airflow-scheduler` через
  `docker compose … exec -T … python3 -c '<константа>'` (exit 1 при import errors; ни кандидатская
  строка, ни путь не подставляются в команду); выбранный BI — штатный `lab.sh bi-deploy
  <release>/bi` и финальный `lab.sh health`. Все подпроцессы ограничены deadline, своей process
  group (SIGKILL по группе при timeout/ошибке) и не печатают сырой stdout/stderr (там бывает
  кандидатский текст). `reset-raw`, `destroy`, `down -v` не вызываются: данные ClickHouse/Postgres
  и секреты не затрагиваются.
- BI отсутствует в новом release/выборе, а прежний BI был развёрнут — точный контрактный блокер
  `blocked_missing_bi_reset`: команда ОТКАЗЫВАЕТ до мутаций, сохраняет `deployed_sha` и не выдаёт
  старый BI за новую версию (B2 не умеет безопасно отключать BI; `bi-reset` — отдельное
  согласованное расширение B2). Первый деплой без BI допустим только при **подтверждённой**
  нейтральной среде: в запущенном контейнере `bi` нет `/solution/current` (фиксированный
  read-only чек). Нет запущенного `bi`/прежний `current` — тот же отказ; предположение
  нейтральности не принимается.
- State активации — `<state-dir>/<assignment_id>/deploy.json` (каталог 0700, файл 0600, атомарная
  запись через временный файл и `rename`, flock на задание; отдельно от A3/C2). Поля:
  `attempted_sha`, `deployed_sha`, `status` (`deploying`/`ready`/`deploy_failed`/`unknown`), `step`,
  `partial` (runtime мог частично обновиться), `blocked`, `components`, `selected`, `touched`,
  метки времени.
  `deploying` пишется до мутаций, `deployed_sha` — только после успешных технических проверок; при
  отказе прежний `deployed_sha` сохраняется, статус `deploy_failed` с кодом шага; отмена
  (`KeyboardInterrupt`/`SIGTERM`) и неожиданное исключение дают `unknown`, а не ложный `ready`.
- `components` описывает только последнее успешное состояние, поэтому рядом ведётся `touched`:
  компоненты, чей рабочий код попытка могла изменить, — поле пишется **до** соответствующей
  мутации, по одному компоненту. Неразрешённые компоненты **переносятся** в следующие попытки:
  `deploying`, отказ precheck/`release_verify`/`bi_neutral_check`/`blocked_missing_bi_reset`,
  `deploy_failed` и `unknown` сохраняют неопределённость runtime, пока компонент не заменён или не
  убран и не подтверждён проверками. Поэтому ни промежуточный отказ до мутаций, ни SIGKILL в окне
  между первым `deploying` и копированием не теряют сведения о нереконсилированном коде. После
  `deploy_failed`/`unknown`/`deploying` состояние не считается чистым: следующий запуск заменяет
  такой компонент содержимым нового release, а невыбранный — убирает из bind-каталога и отмечает
  `absent`. Без этого старый код оставался бы в рабочем каталоге, а новая версия получала бы
  ложный `ready`. `touched` не блокирует следующую версию: исправленный SHA разворачивается,
  отсутствие DAG/dbt допустимо. Компонент, уже убранный ранее (`absent`), сверяется повторно:
  код, появившийся в его bind-каталоге заново, убирается до `ready` (`absent` не выдаётся за
  пустой каталог).
- Повтор того же подтверждённого SHA и того же выбора — health, технические проверки и повторный
  штатный `bi-deploy` того же release (identity работающего BI runtime не отдаёт, поэтому health
  сам по себе не доказывает, какой release активен) — но только после сверки рабочих source-файлов
  с release: подменённый, удалённый или лишний файл DAG/dbt (сгенерированные `target/`,
  `__pycache__` не считаются) даёт повторное применение компонента (stop→копирование→start), а не
  `ready` поверх чужого кода. Неподтверждаемое рабочее дерево — symlink или спецфайл вместо файла,
  ошибка обхода — не считается пустым каталогом: такой компонент применяется/убирается заново, а
  не принимается молча. Повреждённый release при повторе отвергается.
- Локальные тесты: `python3 -m unittest lab.scripts.test_activate_solution` (инертные fake
  `lab.sh`/`docker`, настоящая временная ФС, uid текущего euid). Проверены: основной сценарий
  DAG+dbt+BI (копирование в bind, права/владелец, удаление прежнего кода, сохранение
  `target/`/`__pycache__`, порядок платформенных команд, фиксированный DagBag-чек), повтор SHA,
  новый SHA, уборка компонента, которого нет в новом release, отказ выбранного компонента →
  `deploy_failed` → исправленный SHA, manifest/хеш/права release, lock, права state, symlink и
  чужой владелец bind-каталога, timeout с убийством process group, отмена → `unknown`,
  `blocked_missing_bi_reset` до мутаций, подтверждение нейтрального BI, безопасный вывод CLI.
  Учёт частичных компонентов: неудачная копия DAG → `touched: [dags]` → следующая пустая версия
  выдаёт `ready` без старого кода; промежуточные отказы `release_verify`/`precheck`/
  `blocked_missing_bi_reset` и отмена в окне `deploying` до первой мутации сохраняют `touched`
  (проверено снимком state на диске), и только следующая подтверждённая попытка разрешает его;
  ошибка записи state не теряет прежнюю неопределённость на диске; прежний `ready` → отказ нового
  с другим компонентом → следующая версия убирает оба; оставленный `deploying` сверяется перед
  `ready`. Повтор SHA: подменённый/удалённый/лишний файл DAG или dbt восстанавливается,
  сгенерированные entry ремонт не вызывают, BI повторно разворачивается тем же release; symlink
  или спецфайл в убранном компоненте не принимается за пустой каталог (компонент убирается
  заново). Symlink: путь release внутри сохраняемого `target` и подменённый symlink сам `target` —
  отказ без записи наружу (inert marker вне bind-каталога), symlink вместо рабочего подкаталога не
  преследуется при копировании.
- Не проверено (этот блок): настоящие Docker/compose/Airflow/DagBag/dbt/bi-deploy, реальный
  `chown` 50000/10001, bootstrap bind-каталогов и установка файлов на ВМ, ВМ/SSH/облако. Fake
  Docker/lab.sh не доказывают работу настоящего runtime; критерий «отсутствие BI допустимо»
  (переход BI→без BI) остаётся блокером до `bi-reset` в B2. `partial` не обещает отката всех
  сервисов; `SIGKILL` процесса оставляет state `deploying` (сверка такого state проверена локально
  подменённым файлом, а не настоящим SIGKILL).

## Сдача, проверка и удаление: `lab_lifecycle.py` (#42)

Отделяет завершение работы кандидата от удаления; всё вызывается на `lab_ctl` существующими
компонентами, без второго оркестратора:

~~~bash
python3 lab/scripts/lab_lifecycle.py finish --deploy-config <private.json> [--entry-config <entry.json>]
python3 lab/scripts/lab_lifecycle.py review-start --deploy-config <private.json>
python3 lab/scripts/lab_lifecycle.py destroy --deploy-config <private.json>
python3 lab/scripts/lab_lifecycle.py status --deploy-config <private.json>
python3 lab/scripts/lab_lifecycle.py deadline --deploy-config <private.json> [--entry-config <entry.json>]
python3 lab/scripts/examiner_review.py open --deploy-config <private.json> [--yc-state-dir <dir>] [--port 18080]
python3 lab/scripts/examiner_review.py close --deploy-config <private.json>
~~~

- Все смены фазы (`finish`/`review-start`/`destroy`) идут под одним lock-ом задания — тем же, что у
  автодеплоя: `finish`, `review-start` и `destroy` не переплетаются между собой и с деплоем; занятый
  lock — отказ без ожидания, повтор безопасен.
- `finish`: под lock-ом один раз фиксирует `submitted_sha` (HEAD Gitea) и `deployed_sha`
  (последний успешный деплой) в `<state_dir>/<assignment>/lifecycle.json` (0600); затем
  **immutable снимок кода сдачи** (`fetch_solution.fetch_snapshot(..., submission=True)` в
  `submission_snapshot_parent`) — ДО любых stop/revoke/close_entry, затем `yc_vm.py finish`
  (метка `awaiting_review`, STOPPED, диски сохранены), `GiteaClient.revoke` (идемпотентный отзыв с
  ownership; cookie остаётся `unverified`) и закрытие входа: `install_entry.py stop` при
  `--entry-config` либо read-only проверка `install_entry.verify_absent`. Ошибка снимка — не сдача:
  stop/revoke/close не выполняются, фаза `finishing` с шагом snapshot failed; повтор доводит шаги и
  переиспользует уже сохранённый снимок того же SHA с реальной сверкой manifest/файлов.
- **Архив очищенной диагностики** (#45 C1b, `archive_diagnostics.py`): сразу после снимка кода и
  тоже ДО любых stop/revoke/close_entry `lab_ctl` читает одно доступное поколение очищенной
  диагностики с существующего HTTPS basic-auth входа задания и сохраняет его immutable вне ВМ в
  `diagnostics_archive_parent/<assignment>/<generation>/` (0700/0600). Последовательность: latest
  `manifest.json` один раз → immutable `<generation>-manifest.json` того же поколения → только
  имена страниц из этого manifest. Refresh на ВМ во время скачивания не меняет выбранное поколение;
  если поколение истекло до фиксации ссылки — ограниченный повтор (3) на новое поколение, страницы
  разных поколений не смешиваются. Источник недоверенный: фиксированные имена, лимиты manifest
  4 MiB / страница 256 KiB / суммарно 64 MiB и 512 файлов, без redirect/proxy, TLS с явным CA, без
  путей из payload. Уже известные `lab_ctl` значения повторно исключаются ДО записи — и в
  значениях, и в ключах объектов (источник мог отразить их в metadata/manifest): пароль входа
  всегда (его знает сам archiver), реквизиты кандидата из `gitea_state`; коллизия двух разных
  ключей после очистки — отказ, а не молчаливая потеря данных. Произвольные неизвестные секреты
  не гарантированы.
  В `archive-manifest.json`: `assignment_id`/`submitted_sha` (привязка архива к сдаче), `generation`,
  `collected_at`, `stale`, `evidence_status` (`complete`/`partial`/`source_failures`),
  `evidence_partial`, статусы/причины/bounds источников, `gap`/`retention`/`redaction`/`limits`
  и sha256 каждого файла. Attempted SHA есть только у записей активации (`sha_attribution`):
  архив НЕ приписывает Docker stdout сданному SHA. Это НЕ дамп ClickHouse/таблиц/runtime-файлов
  и НЕ гарантия полных логов.
- Ошибка архива (auth/TLS/сеть/небезопасный/целостность/истёкшее поколение) — не сдача:
  stop/revoke/close не выполняются, шаг `diagnostics failed`, повтор доводит шаги. Partial/stale
  поколение (в т. ч. всегда недоступный `controller-delivery`) сохраняется с явным
  `evidence_partial=true` и НЕ блокирует finish — известный пробел не превращается ни в «все логи
  собраны», ни в вечный блокер. Повтор того же поколения reuse с реальной сверкой байтов каждого
  файла; подмена/чужой/повреждённый архив — отказ без перезаписи. После уже подтверждённой сдачи
  повторная неудачная сверка сохраняет прежние шаги и фиксирует `diagnostics revalidation`.
  `review-start`/`destroy`, как и для снимка кода, требуют архивированный архив этого задания/SHA.
- **Frozen-ссылка до stop.** Сразу после архивирования и ДО первого `yc finish`/revoke/`close_entry`
  в `lifecycle.json` устойчиво записывается ссылка на архив: `status`/`assignment_id`/
  `submitted_sha`/`generation`/`destination`/`manifest_sha256` (без содержимого и секретов). Сбой
  или crash на stop/revoke/entry её не теряет. Повтор `finish` по этой ссылке сверяет ЛОКАЛЬНЫЙ
  архив без сети: catalog/manifest — наш private 0700/0600, manifest совпадает с frozen digest,
  состав файлов строго плоский по manifest, каждый файл — обычный 0600 нашего uid с проверкой
  size ДО чтения и sha256 в существующих лимитах. После остановленной ВМ её HTTPS-вход не нужен,
  поколение не подменяется (даже если ВМ успела опубликовать новое). Расхождение — отказ без
  перезаписи архива и без скачивания нового поколения.
- **Ограничение накопления:** автоматической уборки архивов диагностики на `lab_ctl` нет. Каталог
  растёт с каждым новым поколением по сдачам (повтор того же поколения reuse, не дублирует);
  общий disk bound не реализован — очистка `diagnostics_archive_parent` выполняется вручную
  оператором. Это известный незакрытый технический пункт, а не выполненное требование.
- Конфигурация источника — поле `diagnostics_credentials` конфига задания (см. `lab/deploy/README.md`):
  private JSON 0600 `origin`/`ca_file`/`password_file`; значение пароля только из отдельного файла
  0600. Forced refresh API/нового сервера нет: читается только то, что уже опубликовано.
- Снимок сдачи включает каталоги решения (`airflow/dags`, `dbt`, `bi`) и инертные материалы
  репозитория (`README.md`, `AGENTS.md`, `docs/`, `sql/`, `.agents/skills/`) как отдельный
  ограниченный allowlist; deploy-allowlist (`airflow/dags`/`dbt`/`bi`) не ослабляется, submission-
  снимок на ВМ не доставляется и не исполняется. В lifecycle фиксируются ссылка/commit/размеры и
  канонический manifest hash без содержимого файлов и секретов.
- Вход не считается отсутствующим по одному лишь отсутствию `--entry-config`: если файла входа нет,
  `finish` проверяет `LoadState` юнитов `neral-lab-tunnel@<id>`/`neral-lab-entry@<id>`
  (`systemctl show`, без прав и изменений) и отказывает, если они установлены. Ошибка запроса — тоже
  отказ, а не «входа нет».
- `review-start`: только по ПОДТВЕРЖДЁННОЙ сдаче (`phase=finished` и шаги: снимок заархивирован
  и относится к этому заданию/SHA с валидной ссылкой и каноническим manifest digest, ВМ STOPPED,
  revoke `blocked`, вход `stopped`/`absent_verified`). При `finishing` (частичный revoke или отказ
  stop входа) запуск ВМ запрещён — иначе среда вернулась бы вместе с неостановленным туннелем.
  Старая terminal-запись без снимка (созданная до C1a) подтверждённой НЕ считается: `review-start`
  отказывает, а не молча обходит обязательный архив — такой записи нужен повторный `finish`, чтобы
  заархивировать снимок и перепроверить шаги.
  Candidate-доступ (Gitea, вход/туннель, автодеплой) не возвращается. Доступ экзаменатора к работающей
  среде — операторский туннель `examiner_review.py` (следующий раздел), не candidate-вход.
- **Сданный код ≠ работающая версия.** `status` (и результат `examiner_review.py open`) отдаёт `sha`:
  `match` (на ВМ работает сданная версия), `mismatch` (развёрнут другой commit — соответствие НЕ
  подтверждено) или `not_deployed` (успешного деплоя до сдачи не было). `RUNNING` среды ничего не
  доказывает. Для просмотра решения нужен успешный деплой точного SHA **до** сдачи; автоматического
  redeploy после сдачи нет, материалы сдачи не меняются. Кнопочный путь (`submission_http.py`)
  покажет оба SHA в статусе: при расхождении сдайте задание только после успешного статуса деплоя
  нужного commit.
- Повторный `finish` из `review_running`/`destroyed` терминальную фазу назад не переписывает: это
  отказ без облачных вызовов. Повтор из `finished` только подтверждает шаги и фазу не откатывает;
  если при таком повторе повторная сверка снимка не удалась, подтверждённые прежние шаги
  (снимок/ВМ/revoke/вход) сохраняются и фиксируется явная ошибка `snapshot revalidation` —
  противоречивый terminal success с «пустыми» шагами не создаётся.
- `destroy`: только после подтверждённой сдачи; `yc_vm.py destroy` с ownership, доступ кандидата не
  восстанавливается; повтор после удаления безопасен.
- `deadline`: штатная сдача по сроку. Читает `candidate_deadline` из state доверенного контроллера
  `yc_vm` (`YC_VM_STATE_DIR`, запись 0600 текущего uid, вне git; чужой/небезопасный файл или другой
  lifecycle — fail closed). До срока — `not_due` без действий; начатая (`finishing`) сдача доводится
  каждой попыткой; после срока выполняется тот же полный `finish`. `destroy` этим путём не
  вызывается никогда: ВМ остаётся STOPPED с сохранёнными дисками. Таймер
  `neral-lab-lifecycle@` проверяет раз в 5 минут с `AccuracySec=30s`, поэтому отключение идёт не
  точно в момент `candidate_deadline`, а в пределах ~5,5 минут после него; точный срок не
  обещается; ~5,5 минут — ориентир при нормальной работе, сбои fetch/cloud/revoke и retry увеличивают задержку.
- После фиксации сдачи автодеплой задания закрыт: `deploy`/`poll-once` отказывают (`lifecycle`),
  последующий push не подменяет сданную версию. Таймер `neral-lab-poll@` этим не
  останавливается — guard дешёвый и видимый; останавливать его нужно штатной
  `systemctl disable --now neral-lab-poll@<id>.timer` при уборке.
- Legacy A3/A4 (без `--mode review-retained`) живёт по прежней `vm_deadline`/reaper семантике; решение
  владельца отменяет автоудаление только для нового managed режима. Сканирование malware/prompt
  injection в этот блок не входит и безопасность не заявляет.
- Проверено локально (`python3 -m unittest lab.scripts.test_lab_lifecycle lab.scripts.test_install_entry`):
  настоящие конфигурация, общий lock, фиксация SHA, guard деплоя, разбор state срока и запись
  sudoers-строки; Gitea, `yc_vm.py`, `systemctl`/`visudo` — инертные подмены. Не проверено: живые
  Gitea/облако/SSH/systemd, реальный `sudo -n` и настоящий timer (отдельная приёмка после ревью).

Ограничения интеграции #42/C1a/C1b: таблицы/дампы БД и все runtime-файлы, веб-сдача и scanner
не входят в снимок/архив и не реализованы этим операторским путём. State reference и manifest digest
не заменяют повторную реальную integrity verify перед безопасной проверкой (#44). Диски retained
оплачиваются до ручного удаления. Для существующих конфигов нужно явно добавить обязательные
`submission_snapshot_parent` и `diagnostics_archive_parent`/`diagnostics_credentials` (абсолютные
private пути вне Git и HTTP); silent legacy finish без архива не поддерживается. Архив диагностики
сохраняет только уже очищенное поколение в своих bounds; file-only scheduler/manager logs,
`controller-delivery` и точный Docker event-period остаются пробелами collector-а. Живые TLS/auth/
refresh/revoke входа и реальная длительность скачивания этим блоком не проверялись.

ADR-041 сохраняется: кандидатская выдача требует отдельного DNS и публично доверенного HTTPS.
Остановка tunnel/entry закрывает транспорт, но этот CLI не создаёт/удаляет DNS-записи и не управляет
ACME. Адресная уборка DNS и маршрута — отдельный операторский шаг по `lab/docs/decisions.md`;
DNS не заменяет revoke. Исторический тестовый TLS в примерах не является кандидатской выдачей.

## Просмотр сданного решения экзаменатором: `examiner_review.py` (#49)

Операторский доступ к среде в `review_running` без candidate-входа и без новых публичных портов.
Не сервис и не API: одна команда на `lab_ctl` запускает доверенный `ssh -N` до Caddy ВМ задания
(тот же ключ задания, pinned host key и политика ssh, что у туннеля входа: `BatchMode`,
`StrictHostKeyChecking=yes`, без agent forward, `LocalForward` **только на `127.0.0.1`**).
Экзаменатор получает loopback-порт единственным путём — своей операторской SSH-авторизацией на
`lab_ctl` (`ssh -N -L`). Экзаменаторский браузер открывает недоверенные ответы решения: смотреть в
изолированном профиле/машине без административных секретов и не вводить там реквизиты `lab_ctl`.

~~~bash
# на lab_ctl, от lab (тот же владелец private state); env Gitea не нужен
sudo -u lab python3 -I /opt/neral/lab/scripts/examiner_review.py open --deploy-config /var/lib/neral-lab/assignments/<id>.json
python3 -I /opt/neral/lab/scripts/examiner_review.py open --deploy-config <private.json> --port 18080   # из checkout
python3 -I /opt/neral/lab/scripts/examiner_review.py close --deploy-config <private.json>
~~~

`open` под общим lock-ом задания (тем же, что lifecycle/деплой) проверяет, иначе отказ без туннеля
(код 2, `шаг:` в stderr):

- **сдача** (`review`): `finish` выполнен и подтверждён, фаза `review_running` (`review-start`);
- **SHA** (`sha`): `deployed_sha == submitted_sha`. `mismatch` — явный отказ: запущенная среда не
  объявляется сданной версией; `not_deployed` — развёрнутого решения нет. Исходники всегда доступны
  из immutable снимка сдачи (`submission_snapshot` в результате, просмотр без исполнения);
- **candidate-вход** (`entry`): юниты `neral-lab-tunnel@<id>`/`neral-lab-entry@<id>` отсутствуют или
  остановлены (`ActiveState=inactive`) СЕЙЧАС — `stop` не делает `disable`;
- **адрес** (`address`): актуальный адрес ВМ после resume — из state контроллера `yc_vm`
  (`YC_VM_STATE_DIR` / `--yc-state-dir`, `review_running`/`ready`); A3-кэш адресом не служит;
- **host key** (`host_key`): pin этой ВМ из `assignment_state`; после смены адреса ssh сверяет ключ
  сервера с прежним pin (`HostKeyAlias`) — TOFU/`ssh-keyscan` нет;
- **порт** (`port`): loopback-порт на `lab_ctl` свободен.

Готовность подтверждается по факту: порт слушается и Caddy ВМ через туннель отвечает 401 без basic-auth
(`tunnel`). Запись туннеля (`pid`, `port`, `endpoint`) пишется сразу после запуска ssh, **до** готовности;
любой отказ после запуска (выход ssh, неподтверждённая готовность, неудача записи) — откат: процесс
остановлен и дождан, запись убрана, поэтому `close`/`destroy` не сталкиваются с потерянным процессом.
Если процесс пережил SIGKILL — запись сохраняется (явный отказ `tunnel`), чтобы `close`/`destroy`
нашли его по pid. В stdout — JSON без адреса ВМ и секретов: `port`, `urls` (страница задания,
`/airflow/`, `/bi/`, `/clickhouse/`), `sha`, `candidate_entry`, `basic_auth_user`, **путь** private файла
пароля страницы (`password_file`, из `diagnostics_credentials`) и `submission_snapshot`. Пароль
экзаменатор читает на `lab_ctl` штатно (`sudo -u lab cat <password_file>`), не через issue/лог.

На машине экзаменатора: `ssh -N -L 18080:127.0.0.1:18080 <оператор>@lab-ctl`, затем
`http://127.0.0.1:18080/` (basic-auth: пользователь `candidate`, пароль из private файла). HTTP на
loopback: между браузером и `lab_ctl` канал — SSH экзаменатора.

Повторный `open` отвечает `already_open` (без второго процесса) только когда существующий туннель
подтверждён **сейчас**: процесс жив, Caddy ВМ отвечает 401 через него и записанный при запуске адрес
равен актуальному адресу ВМ из state контроллера. Живой ssh сам по себе доступом не считается: после
обрыва/остановки ВМ порт не отвечает, а после resume со сменой адреса туннель идёт на прежний адрес.
Такой туннель контролируемо закрывается (`close`-логика, `SIGTERM`→`SIGKILL`) и открывается заново;
если он не остановился — отказ `tunnel`, второй процесс не запускается. Если state контроллера не
подтверждён (`address`), отказ возвращается без остановки существующего туннеля и записи: их найдёт
`close`.

Завершение: `close` останавливает процесс туннеля (сверяет argv с конфигурацией этого задания: чужой
pid с тем же номером не трогается), повтор безопасен, устаревшая запись после перезагрузки `lab_ctl`
убирается. `lab_lifecycle.py destroy` закрывает туннель **до** облачного destroy и пишет
`review_tunnel` в lifecycle; если туннель не остановился — `destroy` отказывает (`review_tunnel`).
Отдельной команды «pause» нет: после просмотра выполните `close`.

Проверено локально (`test_examiner_review.py`, 28 тестов): настоящие lock, запись lifecycle, рендер
ssh-конфигурации, pin/адрес, закрытие туннеля и destroy, откат после неудачи записи, повторный `open`
при живом, но не отвечающем туннеле и после смены адреса; подменены ssh-процесс, loopback-порт/ответ
Caddy, `systemctl show` и `yc_vm.py`. Не проверено: живые SSH/systemd/ВМ, браузерный вход
экзаменатора, смена адреса после resume и реальный отзыв (пункт 3 плана #49 — отдельный допуск).

## Автодеплой: `deploy_assignment.py` и `lab_dispatch.py`

Соединение `push → deploy` (#37 блок 2b). `deploy_assignment.py` работает на `lab_ctl`:

~~~bash
python3 lab/scripts/deploy_assignment.py deploy --config <private.json> --sha <40hex>
python3 lab/scripts/deploy_assignment.py poll-once --config <private.json>
~~~

- `deploy` — одна команда точного SHA: `fetch_solution.fetch_snapshot` →
  `deliver_solution.deliver_prepared` (готовый снимок, без второго mirror/clone) →
  `deliver_solution.run_remote_deploy` → `lab_dispatch.py deploy` на ВМ задания. Штатный
  `deliver_snapshot` не вызывается, поэтому повторного git нет; тест это проверяет подменой
  `deliver_snapshot` на исключение.
- `poll-once` — один цикл опроса: `GiteaClient.head` → сравнение с локальным успешным SHA (повтор —
  `skipped`) → `pending` → тот же деплой → `success`/`failure`. Один `flock` на задание: параллельный
  цикл получает `busy`. Отказ кода/доставки/активации не становится `success`, а локальная запись
  успешного SHA при отказе не меняется.
- Конфигурация — private JSON (0600) с фиксированным набором полей: `assignment_id`, `components`,
  `snapshot_parent`, `submission_snapshot_parent`, `diagnostics_archive_parent`,
  `diagnostics_credentials`, `assignment_state`, `ssh_key`, `known_hosts`,
  `gitea_state`, `task_file`, `state_dir`. Это не registry: одно задание — один файл в защищённом
  state `lab_ctl`; Gitea-доступы —
  env-файл сервиса (`GITEA_URL`, `GITEA_ADMIN_TOKEN`, `GITEA_DEPLOY_USER`,
  `GITEA_DEPLOY_TOKEN_FILE`). На страницу уходит только документ allowlist (реквизиты кандидата +
  текст задания + адрес Gitea), admin-токен и state Gitea целиком — никогда.
- `lab_dispatch.py` — entrypoint ВМ задания: тот же SSH-допуск, что у доставки (sudoers строка
  `... /opt/neral/lab/scripts/lab_dispatch.py deploy` без wildcard и лишних аргументов), документ
  только по stdin, пути — фиксированный layout (`/srv/lab/solutions`, `/opt/neral/lab/runtime`,
  `/srv/lab/deploy-state`, `<runtime>/state/page`). Вызывает принятый
  `activate_solution.activate_release` и `render_page.render_candidate_page`; итог — structured ack
  (`status`, `assignment_id`, `sha`, `attempted_sha`, `deployed_sha`, `step`, `page`):
  `status=failed` — известный отказ активации (state уже записан), код 0; ненулевой код — попытка не
  выполнялась или состояние неизвестно.
- Таймер и стендовая подготовка (пользователь `lab`, env-файл, права, команда включения) —
  `lab/deploy/README.md`, `lab/deploy/neral-lab-poll@.service`/`.timer` (30 с, один цикл на задание).
- Проверено локально (`python3 -m unittest lab.scripts.test_deploy_assignment
  lab.scripts.test_lab_dispatch`): настоящие fetch/delivery/receiver/activation/render на tempFS,
  точный git-репозиторий, Gitea/SSH/`lab.sh` — инертные подмены внешних границ. Не проверено: живые
  Gitea/SSH/Docker/ClickHouse/ВМ, внешняя выдача и TLS `lab_ctl`, refresh A3 после `start` прерываемой
  ВМ.

## Установка платформенных файлов: `install_runtime.py`

Шаг bootstrap блока 4a C1 на **уже подготовленной** ВМ (Ubuntu с Python и Docker): раскладывает
только платформенные файлы этого checkout в фиксированные пути и создаёт пустые каталоги состояния.
Пакеты, образы, `docker`, генерация секретов, `lab.sh init/start`, облако/TLS/прокси и код
кандидата не затрагиваются — это следующие блоки C1; команда не является готовым provision.

~~~bash
python3 lab/scripts/install_runtime.py --source-root /path/to/platform-checkout
~~~

Требуется root (`/opt`, `/usr/local/lib`, `/srv`, `/etc/sudoers.d`); результат — JSON
`{"status": "installed|unchanged", "changed", "unchanged", "created_dirs", "sudoers"}` с
платформенными путями и без секретов/адресов. Отказ — код 2 и безопасное сообщение в stderr.

- Layout фиксирован и совпадает с ожиданиями принятых модулей: `lab/runtime` → `runtime/`,
  `lab/gen` → `gen/` рядом (это ищет `lab.sh`), `lab/scripts/*.py` → `scripts/`; библиотека
  receiver-а дублируется в `/usr/local/lib/neral/receive_solution.py` — точный путь из
  `deliver_solution.REMOTE_RECEIVER`; dispatcher активации ставится в `scripts/lab_dispatch.py` —
  точный путь из `deliver_solution.REMOTE_DISPATCHER`. Плоско файлы не копируются, весь репозиторий не
  копируется.
- Manifest — явный список исходных файлов (runtime/gen/скрипты, `.env.example` как безопасный
  шаблон), без рекурсивных glob. В `gen/` входит и `larch_valley.py`: `loader` импортирует его
  безусловно (выбор контракта по `manifest.case`), поэтому без него установленный загрузчик не
  импортируется даже для retail. В список не входят `.env`, `state/`, `secret.env`, inventory,
  тесты и fixtures; отсутствие или symlink вместо обязательного файла — отказ **до** первой
  мутации, поэтому недописанная установка не появляется. Проверяются все компоненты пути: каталоги
  открываются по шагам от открытого корня через `dir_fd`/`O_NOFOLLOW`, symlink в любом компоненте
  (в том числе в родительских каталогах самого `--source-root`) — отказ без мутаций; сквозь
  подставленный каталог файл снаружи checkout не читается.
- Права: платформенные каталоги `/opt/neral/lab/{runtime,gen,scripts}` и `/usr/local/lib/neral` —
  0700 root, скрипты 0755, конфиги/библиотеки 0644 root; собранные контейнерами `target/`,
  `__pycache__` в установку не входят. Родительские каталоги назначения обязаны принадлежать
  платформенному uid и быть недоступны на запись группе/другим (иначе sudo grant не ставится).
- State/release/bind создаются **только при отсутствии**: `/srv/lab/solutions` 0700 root (release
  root receiver-а), `/srv/lab/deploy-state` 0700 root (state активации), `/srv/lab/work/{dags,dbt}`
  0755 владельцев контейнеров 50000:50000 / 10001:10001. Существующие данные, владелец/права
  чужих объектов и volume'ы не меняются: symlink/спецфайл/чужой владелец/неверный режим — отказ,
  а не `chmod`/`chown` чужого. `base.env` создаёт `lab.sh init` в следующем блоке — installer
  state не трогает и `LAB_SOLUTION_*` не пишет.
- Sudoers drop-in `/etc/sudoers.d/neral-receiver` (root:root 0440) содержит ровно две строки:
  `ubuntu ALL=(root) NOPASSWD: /usr/bin/python3 -I /usr/local/lib/neral/receive_solution.py` и
  `ubuntu ALL=(root) NOPASSWD: /usr/bin/python3 -I /opt/neral/lab/scripts/lab_dispatch.py deploy`:
  без wildcard, SETENV и дополнительных аргументов (без `--release-root` и без чужих подкоманд).
  Перед публикацией
  выполняется `visudo -cf` временного файла 0600, затем атомарная замена; ошибка visudo/записи —
  явный отказ, grant не появляется. Ограничение угроз названо прямо: A3 уже даёт входу `ubuntu`
  `NOPASSWD: ALL`, поэтому drop-in не сужает существующие права и не является снижением
  привилегий — он фиксирует штатный путь доставки; кандидатского SSH-доступа новых прав это не
  даёт, receiver валидирует недоверенный payload.
- Идемпотентность: файлы сравниваются по содержимому и правам, совпавший файл не перезаписывается
  (mtime/inode сохраняются), изменённый заменяется атомарно (temp 0600 в том же каталоге, `fsync`,
  права/владелец, `rename`); sudoers при отсутствии изменений `visudo` повторно не вызывает.
  Верный владелец с **неверным** режимом (0755→0777 у платформенного файла, 0644 у sudoers) — отказ
  до замены: чужой объект не перезаписывается и содержимое сохраняется; обновление байтов
  выполняется только при ожидаемом режиме.
- Не проверено этим блоком: настоящая Ubuntu/VM, настоящий `/etc/sudoers.d` и `visudo`, `chown`
  50000/10001, docker/образы, `lab.sh init/start`, SSH/облако. Локальные тесты
  (`python3 -m unittest lab.scripts.test_install_runtime`) идут на временном корне (`prefix`),
  владельцы — текущий euid/egid, `visudo` — инертный fake; настоящие системные пути не
  затрагиваются. Проверены первый install/repeat без перезаписи/изменение файла/сохранение state и
  bind-данных/symlink источника (конечный файл, промежуточный `lab/runtime` и `lab/scripts`,
  родительский каталог `--source-root`) и назначения/чужой владелец bind/неверный режим файла и
  sudoers/отсутствие файла/ошибка visudo до публикации/точная строка sudoers и manifest без
  секретов.

## Подготовка установленного runtime: `initialize_runtime.py`

Блок 4b C1: команда применяет готовые команды runtime B2 к дереву, разложенному
`install_runtime.py` (блок 4a), при **уже загруженных** образах. Это не provision ВМ и не установка
Docker/образов: пакеты, `docker build`/`pull`, TLS/прокси, страница задания, облако и код кандидата
здесь не затрагиваются; реальный прогон требует ВМ и разрешённого Docker (отдельный блок C1).

~~~bash
python3 /opt/neral/lab/scripts/initialize_runtime.py            # подготовка; повтор безопасен
python3 /opt/neral/lab/scripts/initialize_runtime.py --reload-raw  # только если raw прерван (intent без маркера)
~~~

Порядок (фиксированный, без «умных» обходов):
проверка установки и bind-каталогов → классификация state → образы через `docker image inspect`
→ `lab.sh init` ТОЛЬКО при отсутствии state → bind-параметры решения в `state/base.env`
→ `lab.sh start` → `lab.sh health` → однократная загрузка raw → `ready`.

- **Образы не скачиваются.** До `init`/`start` каждый нужный образ обязан быть в локальном
  хранилище: `docker image inspect` (сырой вывод не печатается, проверяется код). Нужны
  `CLICKHOUSE_IMAGE`, `POSTGRES_IMAGE`, `AIRFLOW_IMAGE`, `CADDY_IMAGE`, `BI_IMAGE`, `LOADER_IMAGE`
  (Caddy — одноразовый `docker run` для bcrypt-хеша в `init`, остальные — сервисы `start` и
  загрузчик raw). `DBT_IMAGE` (профиль `tools`) и `BI_BUILDER_IMAGE` (только `lab.sh bi-deploy`)
  этой командой не используются: их отсутствие подготовку не ломает. Значения образов берутся из
  `state/base.env` (полный state; там же можно закрепить digest), иначе из `.env.example`
  установленного runtime. `lab.sh` берёт образ загрузчика не из `base.env`, а из `.env.example`
  (или `LAB_LOADER_IMAGE`), поэтому проверенный ref передаётся подпроцессам явно как
  `LAB_LOADER_IMAGE`: `image inspect` проверяет ровно тот образ, который будет запущен, а
  расхождение `base.env`/`.env.example` не подменяет проверенный образ.
  Граница честно: precheck гарантирует наличие байтов образа до `start`, поэтому `compose up` с
  политикой по умолчанию (`missing`) не тянет их из сети, но **жёсткой** блокировки неявного
  пула нет — `pull_policy: never` задаётся только в `compose.yml`, а runtime B2 в этом блоке не
  меняется (`--pull never` — флаг `docker compose up`, а `lab.sh start` вызывает `up` без него;
  переменной окружения для политики Compose не поддерживает). Отказ `docker image inspect`
  одинаково означает «образа нет» и «Docker недоступен» — сообщение называет это прямо, а не
  угадывает причину.
- **State: полный, отсутствующий, неполный.** Полный state — `base.env`, `secret.env`,
  `page-password` (обычные файлы 0600 нашего uid, все обязательные ключи, непустой пароль) и
  `dataset/manifest.json`. Полный state — `init` не нужен (секреты остаются байт в байт). State
  отсутствует — `init` вызывается ровно один раз. Неполный/испорченный state (нет файла, чужие
  права/владелец, symlink, потерянный ключ или пароль) — **отказ без пересоздания секретов**:
  `lab.sh init` при частичном state пересоздаёт `base.env`/`secret.env`, а это потеря доступа к
  данным в томах. Права/владелец/содержимое чужого state не «лечатся» молча. Ошибка проверки
  объекта — тоже отказ: отсутствием считается только `FileNotFoundError`, а `PermissionError`/
  `EIO`/прочие ошибки `lstat` дают `blocked`/`state` до любых команд — недоступный state не
  превращается в `absent` с новым `init`, а недоступный маркер raw — в `new` с повтором
  `reset-raw`.
- **Bind-каталоги решения.** После успешного `init` и до `start` в `state/base.env` дописываются
  `LAB_SOLUTION_DAGS=/srv/lab/work/dags` и `LAB_SOLUTION_DBT=/srv/lab/work/dbt` (те же пути и
  владельцы, что создаёт bootstrap; ключи совпадают с `activate_solution.BIND_ENV`). Значения env
  не интерполируются и не исполняются — файл читается как текст; уже заданное **другое** значение
  не перетирается: отказ, ручное решение. Файл переписывается атомарно (temp 0600 + `rename`), при
  отсутствии изменений не переписывается.
- **Повтор** после успеха: `init` не вызывается, секреты остаются байт в байт, `start`/`health`
  идемпотентны, raw не перезагружается — данные рабочих таблиц кандидата и raw сохраняются.
  `destroy`, `down -v`, `reset-raw` без явного `--reload-raw` и смена секретов не вызываются
  никогда.
- **Raw однократно и без слепого повтора.** Перед `lab.sh reset-raw --yes` пишется intent-файл,
  маркер `raw-loaded` — только после успешной загрузки. Если intent есть, а маркера нет (обрыв,
  отмена, ненулевой код), повтор **не** выполняется: raw мог изменить кандидат, и слепой
  `reset-raw` уничтожил бы его работу. Итог — статус `incomplete` с явной инструкцией;
  осознанное решение оператора — `--reload-raw` (заменяет только 7 raw-таблиц фиксированным
  набором seed 42, рабочие таблицы кандидата не трогает — семантика принятого `reset-raw --yes`).
  Опция `--reload-raw` ограничена именно этим случаем: если маркер `raw-loaded` уже подтверждает
  загрузку, команда отказывает (`blocked`, фаза `raw`) без `reset-raw`; общий reset raw остаётся
  за `lab.sh reset-raw --yes`. Маркеры проверяются как учётные файлы (обычный файл нашего uid,
  ровно 0600, содержимое `started=<UTC>`/`loaded=<UTC>`): пустой, испорченный, чужой по
  владельцу/режиму или symlink маркер — отказ, а не `done` и не `new`.
- **State подготовки** — вне git, `<state>/initialize/` (0700; файлы 0600; атомарная запись;
  `flock` на всю подготовку, занятый lock — явный отказ без ожидания): `.lock`, `raw-intent`,
  `raw-loaded`, `state.json` (последний итог: статус, фаза, что сделано). Маркеры — учёт шагов, а
  **не** проверка базы: готовность доказывает только `lab.sh health` (healthcheck контейнеров);
  содержимое raw в ClickHouse маркер не подтверждает.
- **Секреты и вывод.** Значения `state/*.env` и `page-password` не печатаются и не возвращаются
  (читаются только для проверки полноты). Вывод подпроцессов не транслируется и не накапливается
  (stdout/stderr — `/dev/null`): `lab.sh` ведёт свой маскированный журнал `<state>/lab.log`, туда и
  смотреть при ошибке. Окружение подпроцессов минимальное: `PATH`, `LC_ALL`/`LANG`, `LAB_STATE` и
  проверенный `LAB_LOADER_IMAGE`; унаследованные `LAB_*`, `COMPOSE_*`, `DOCKER_HOST`/контексты,
  `GIT_*` и токены окружения вызывающего не передаются (иначе они меняли бы образ и адресатов,
  которые проверяет команда). Каждый подпроцесс ограничен deadline и своей process group:
  `SIGKILL` по группе при таймауте, при любом исключении и при `SIGTERM` CLI — потомки не остаются.
  При `SIGTERM`/прерывании статус — `unknown`, intent raw сохраняется, повтор даёт `incomplete`.
  Остаточный риск: `SIGKILL` клиента `docker` не гарантирует остановку уже созданного контейнера
  Swarm/compose; адресный cleanup контейнера — в будущем контракте, до живой приёмки не обещан.
- **Итог** — JSON `{"status", "phase", "init", "bindings", "raw", "detail"}` без значений env;
  статусы: `ready`, `blocked` (установка/state/образы/lock), `incomplete` (raw не подтверждён),
  `failed` (команда runtime вернула ошибку), `unknown` (deadline/состояние определить нельзя).
  Коды выхода: 0 (`ready`), 2 (`blocked`), 3 (`incomplete`), 4 (`failed`), 5 (`unknown`).
  Неуспех по `exit 0` не выдаётся: `ready` пишется только после успешных `health` и загрузки raw.
- Локальные тесты (stdlib, temp-FS, инертные fake `lab.sh`/`docker`, без Docker/SSH/сети):
  `python3 -m unittest lab.scripts.test_initialize_runtime`. Проверены: первый прогон
  (`init`→`start`→`health`→raw, bindings, права/режимы state и маркеров, порядок и `--yes`), повтор
  (секреты и `base.env` байт в байт, без `init` и без повтора raw), отсутствующий образ → отказ до
  `init` и без `pull/build`, значения образов из `base.env` (digest), timeout `docker image
  inspect`, неполный state/неверный режим/symlink `page-password`/потерянный ключ → отказ без
  пересоздания, `init`, оставивший неполный state, чужое значение `LAB_SOLUTION_*`, права
  bind-каталога, отсутствующий `compose.yml`, неудачный `health` без raw, timeout `start` с
  убийством process group, занятый lock, ошибка/отмена raw → `failed`/`incomplete` без слепого
  повтора → `--reload-raw`, отсутствие секретов и вывода подпроцессов в stdout/stderr/fd и в
  результате, соответствие ключей блокам `.env.example`, наличие файла в manifest установки,
  обязательный root и коды выхода. Круг исправлений 1 добавил: минимальное окружение подпроцессов
  (canary-переменные `LAB_LOADER_IMAGE`/`COMPOSE_*`/`DOCKER_*`/`GIT_*`/токенов не наследуются),
  совпадение проверенного и переданного образа загрузчика при расхождении `base.env`/`.env.example`,
  `SIGKILL` группы при неожиданном исключении, `SIGTERM` CLI в фазе raw (`unknown`, intent
  сохранён, потомок мёртв, повтор → `incomplete`), отказ на пустой/битый/неверного режима/symlink
  маркер, отказ `--reload-raw` после подтверждённой загрузки. Круг исправлений 2 добавил: только
  `FileNotFoundError` означает отсутствие, а `EACCES`/`EIO` на каталоге state, файле state и
  маркерах `raw-intent`/`raw-loaded` — `blocked`/`state` до `init`/`reset-raw` (с `mock lstat`,
  без настоящих прав).
- Не проверено этим блоком: настоящие Docker/образы/`lab.sh init/start/health/reset-raw`/ClickHouse,
  реальные `/opt/neral`, `/srv/lab/work` и владельцы 50000/10001, ВМ/SSH/облако, `systemd`-перезапуск.
  Защищённый перенос секретов на `lab-ctl` не обещается: пока секреты только на ВМ, это отдельный
  блок orchestration C1. Запуск — от root (state и `lab.sh` наследуют root), поэтому последующие
  платформенные команды runtime тоже должны идти от root.

## Статическая страница задания: `render_page.py`

Страница задания (FR-12, ADR-029; #37 блок 2a) — файл `state/page/index.html`, который Caddy ВМ
отдаёт по корню `:8080` под basic-auth (каталог монтируется read-only как `/srv/page`). Рендерер
запускается после создания задания в Gitea:

~~~bash
lab/runtime/lab.sh render-page \
  --task lab/template/larch_valley/README.md \
  --gitea-state <GITEA_STATE_DIR>/<assignment>.json \
  --gitea-url https://<gitea-host> \
  [--deploy-status <deploy.json>]
~~~

- Вход — только явные пути и только allowlist полей: из `state/secret.env` берутся пароль ClickHouse
  candidate, логин и пароль Airflow; из state задания Gitea (`gitea_api create-assignment`) — логин и
  пароль кандидата и `assignments/<id>`; `--task` — текст задания (README кандидатского комплекта);
  `--deploy-status` (необязательно) — state активации (`activate_solution` пишет
  `<state-dir>/<assignment>/deploy.json`): `attempted_sha`, `deployed_sha`, `status`, `step`,
  `attempted_at`, `deployed_at`; ключи вне списка игнорируются, поэтому сырые тексты ошибок/секреты
  на страницу не попадают.
  Пароли загрузчика, Postgres, ключи Airflow, bcrypt-хеш и пароль самой страницы на страницу не
  попадают; кандидатский код не импортируется и не исполняется.
- Выход — файл 0600 (атомарная замена) и строка статуса в stdout: значения секретов не печатаются.
  Коды: 0 — страница записана, 2 — отказ (нет/небезопасный вход, нет каталога страницы — его создаёт
  `lab.sh init`). Ссылки на сервисы на странице относительные (`/clickhouse/play`, `/airflow/`,
  `/bi/`): реквизиты в URL не попадают, адрес прокси `lab-ctl` не зашит. Вход в ClickHouse — через
  встроенный интерфейс запросов `/clickhouse/play` (basic-auth страницы до ClickHouse не доходит; в
  Play вводятся `candidate` и пароль) и проверочный `SELECT count() FROM larch_valley.fact_sale`;
  из кода — HTTP POST с заголовками `X-ClickHouse-User`/`X-ClickHouse-Key`.
- Рядом атомарно пишется `state/page/candidate-credentials.json` (0600): только
  `CLICKHOUSE_CANDIDATE_PASSWORD`, `AIRFLOW_USERNAME`, `AIRFLOW_PASSWORD`, `GITEA_USERNAME`,
  `GITEA_PASSWORD`, `GITEA_REPOSITORY_URL`. Пароля страницы там нет: человек вводит его через
  `getpass`, клиент сохраняет его локально при bootstrap. Caddy отдаёт endpoint на том же
  basic-auth входе, без новых портов; `Cache-Control: no-store` распространяется на страницу и
  реквизиты. Скрытые временные файлы закрыты. Существующий read-only mount каталога страницы
  доставляет оба файла, изменений compose/lab.sh и документа dispatcher не требуется. Отзыв
  HTTPS-входа/туннеля закрывает этот endpoint вместе со страницей; один Gitea revoke НЕ отзывает
  basic-auth страницы. Lifecycle/submit здесь не реализуется. Настоящие TLS/auth/revoke ещё
  требуют отдельно разрешённой живой приёмки.
- Без файла `--deploy-status` страница честно сообщает, что деплой ещё не выполнялся, а не выдаёт его за
  выполненный.
- Второй вход — `render_candidate_page`: его вызывает entrypoint ВМ `lab_dispatch.py` после каждой
  попытки активации (автодеплой, `lab/deploy/README.md`), потому что state Gitea остаётся на `lab_ctl`.
  На ВМ приходит только документ allowlist: `assignment`, `user`, `password`, `gitea_url`, текст
  задания; админ-токены и state Gitea целиком не передаются.
- Тесты — `python3 -m unittest discover -s lab/scripts -p 'test_*.py'` (синтетические фикстуры, без
  сети, Docker, БД и настоящих реквизитов).

### B2a: task/query diagnostic snapshots (not full B2)

`collect_diagnostics.py` and `setup_diagnostics.py` are delivered by `install_runtime.py`.
The explicit operator procedure is in `lab/deploy/README.md`, section B2c. On an authorized
assignment VM, after runtime init and candidate page rendering, install the binding/units,
then separately start the timer. Nothing is started by installation or candidate Git.
The fixed runtime state is `/opt/neral/lab/runtime/state`, page is its `page/` directory.
Custom `LAB_STATE`/`LAB_PAGE_DIR` layouts are not supported by this installer.

```sh
python3 /opt/neral/lab/scripts/setup_diagnostics.py install --assignment <assignment-id>
python3 /opt/neral/lab/scripts/setup_diagnostics.py start
python3 /opt/neral/lab/scripts/setup_diagnostics.py status
python3 /opt/neral/lab/scripts/setup_diagnostics.py stop
```

These are root operator commands on the assignment VM, NOT candidate commands or permission
to execute on the owner's development machine. `install` checks the trusted installed Compose
name against lab.sh's `neral-lab` default, and refuses ambiguous path/project keys in base.env.
For runtime actually started with a different explicit `LAB_COMPOSE_PROJECT`, pass the SAME
`--project <actual-project>` to install. The assignment id is never used as project by inference;
base.env `COMPOSE_PROJECT_NAME` cannot override lab.sh's explicit `docker compose -p`.
Only trusted operator configuration is accepted; no candidate config, Docker execution or
resource adoption occurs during setup. Actual container labels/mounts are checked on collection.
Binding is private0600, atomic and immutable on repeat except identical configuration. A
binding change is refused; operators must not repurpose this VM for another assignment.

Updating old VMs requires an explicitly authorized platform installation and Caddy configuration
reload; neither happens through candidate Git. New candidate repositories include `logs.py`;
existing repositories/digests are not migrated.

The collector verifies the private binding, runtime secret files and candidate credential
artifact, then finds exactly one container for each fixed Compose project/service pair
and verifies its labels before reading Docker retained logs. Sources: scheduler stdout/stderr,
webserver stdout/stderr, ClickHouse stdout/stderr and BI stdout/stderr (API/runtime combined).
No global Docker logs, arbitrary selectors or request-controlled paths/commands are supported.
A container label is a platform ownership convention, not protection against a compromised
Docker administrator. The collector runs on the assignment VM, not the controller.

Supported additional sources:
- `airflow-task`: the exact `<project>_airflow-logs` local Docker volume, verified against
  scheduler `/opt/airflow/logs` Mounts and volume project/name labels. No host bind mounts,
  candidate-selected paths, container exec/tar or code execution. The host reader opens
  every path component with dir_fd/O_NOFOLLOW, rejects hardlinks/symlinks/special files,
  refuses changed files, and fails the whole source rather than publish an incomplete tree.
  Only fixed `dag_id=*` task roots are traversed. Top-level `scheduler` and
  `dag_processor_manager` are explicitly excluded in source metadata (including their
  `latest` symlinks); file-only scheduler/parser/manager diagnostics remain an uncovered
  B2 source, not claimed to be covered by container stdout. Unknown top-level layouts fail.
  Structure confirmed from upstream `apache/airflow` `airflow/config_templates/config.yml`
  at `2.9.3`: logging.log_filename_template and scheduler.child_process_log_directory /
  logging.dag_processor_manager_log_location. Runtime does not override these defaults.
  This requires the existing trusted VM operator's Docker/volume-read access, not new rights
  for the candidate. A hostile Docker administrator/root is outside this boundary.
- `clickhouse-query`: fixed candidate-only exception SELECT from `system.query_log`, with
  query id, UTC microsecond timestamp, code and multiline exception (not loader SQL).
  Config explicitly enables candidate query logging (probability 1), query_log flush 7500ms
  and TTL `event_date + INTERVAL 7 DAY DELETE`. TTL deletion is asynchronous and date-based;
  recent errors may not be flushed yet. No `SYSTEM FLUSH LOGS`/GRANT/admin user is used.
  Query diagnostics use the verified ClickHouse container's existing candidate credential
  through `CLICKHOUSE_PASSWORD` env, never a password argv. Fixed client sets `log_queries=0`
  to avoid recursive collection. Env support is confirmed in upstream
  `ClickHouse/ClickHouse`, `programs/client/Client.cpp` lines 305-307 at `v24.8.14.39-lts`;
  no client/Docker/SQL was executed locally. Actual system.query_log permission/config/schema
  and TLS integration still require authorized VM acceptance; query failure is `failed`, not empty.

**B2b adds** per-SHA build/activation pipe capture below. B2c adds explicit binding/timer setup.
Controller-only delivery errors and full B2 remain unavailable. A BI container log can span several
deployed SHAs and never inherits the activation artifact SHA.

Pages now carry `text` plus `records` with timestamp/source/file/query_id, record number and
continuation flag. Candidate `logs.py --json` exposes this record metadata (plain text is
still the default); JSON encoding escapes terminal controls. Docker ISO timestamps and Airflow's `[date, time UTC]` are recognized;
unrecognized/undated initial text is included with null timestamp, never silently dropped.
Non-timestamped traceback lines inherit their preceding record's time. `--since`/`--until`
accept timezone-aware ISO times (normalized to UTC), inclusive endpoints; inverted/naive
ranges refuse. Task/query event filtering preserves every continuation with its record time.
Docker timestamps represent physical lines, not reliably bounded multiline events: for these
four sources a requested period deliberately returns the ENTIRE retained snapshot, not an
approximate/truncated event. Machine-readable `period.requested_period`, `applied=false`,
`reason=physical-line timestamps cannot guarantee event boundaries` and a CLI warning make
this explicit. Exact Docker event-period filtering remains unresolved; never claim it works.
A task/query page may be empty after
filtering but still have `next`: follow every cursor with the same period/service until null.
The CLI does not auto-fetch or claim that one filtered empty page means no errors.
Legacy text-only snapshots remain readable without a period; filtering them requires refresh.

Snapshots are published at `/diagnostics/manifest.json` under existing basic-auth/no-store;
individual JSON pages and per-generation manifests are `0600`. Only named artifacts are served,
not hidden locks/temporary files. Publication is serialized and the latest pointer is replaced
last after the immutable generation manifest/pages are complete; only redacted complete pages
are public. Continuation cursors are bound to the immutable manifest of their generation, so a
refresh does NOT break in-flight pagination: a superseded generation is retained for an explicit
`read_window_seconds` (600s) starting at supersede time (persisted as `retained_until` in trusted
latest metadata), with `max_retained_generations` (2) and a byte budget; if a new
publication would violate that window/budget the refresh is postponed with an explicit status
instead of silently deleting a still-readable snapshot. After the window a generation is expired
and its cursor refuses explicitly. A failed publication leaves the old manifest readable; clients
report its age. Freshness threshold is 120 seconds, not an unconditional promise of refresh (see
B2c timeout/failure semantics). No full-history promise: history before the retained window,
Docker json-file 10m x 3, deleted task files or query TTL may be lost; container recreation loses
prior container logs. No live stream or complete historical coverage is promised.

Query/metadata commands remain limited to 8 MiB and 30 seconds; task total reads to 8 MiB,
4096 entries/16 directory levels; non-Docker records to 16384/source and pages to 1024/source.
Docker log capture has a separate bounded window (see B2d below), not the query/capture limit.
Oversized/timeouts/unsafe or rotated task entries are explicit whole-source failures,
not truncated successes. Each HTTP response is bounded; pagination preserves multiline text.
Known values from the assignment's private runtime/candidate/page credentials, auth/cookie
headers and URL credentials are redacted; the manifest marks the policy and each source marks
whether redaction happened. This does NOT guarantee removal of arbitrary application secrets,
encoded values, or secrets unknown to this runtime. Raw subprocess output is spooled only to
private unnamed temporary files, never exposed by Caddy or printed in exceptions.

Exit codes: collector `0` only for complete supported manifest coverage (currently never, because
controller delivery is explicitly unavailable), `2` for expected controller-only partial coverage, `3` for published source failures,
`1` for refusal/publication failure. A postponed refresh returns the exit mapping of the current
retained manifest (`0`/`2`/`3`), not a blanket success, and persists a machine-readable
`status.json` (separate from the immutable manifest, never served by Caddy) so `setup_diagnostics.py status`
reports `refresh=postponed` and snapshot staleness instead of hiding them. Client `0` for one fresh page (not proof of full B2), `2`
for a stale page, `1` for source/auth/TLS/format/cursor/invalid-period failure. Source failure
still allows reading another supported source. Caddy route assertions are static tests, not
live TLS/auth/HTTP evidence. Lifecycle revocation remains the existing HTTPS tunnel/auth boundary.

Docker snapshots above 8 MiB are supported by the separate B2d path below. Retention is
still bounded, not unlimited history; overflow remains an explicit source failure.
Known-value redaction is applied before pages and across record boundaries; raw source text
never becomes an HTTP artifact. Unknown/encoded secrets remain outside its guarantee.

### B2d: large Docker snapshots, explicit bounded window (not full B2)

Only `docker logs --timestamps` has a **64 MiB combined stdout/stderr capture bound**.
The verified project/service/container/json-file 10m x 3 ownership checks are unchanged.
30 MiB of ordinary retained json-file text fits with headroom for timestamps; this is NOT
a mathematical guarantee for every retained file: max-size rotation is not a hard cap on
one huge record, timestamps expand physical lines, and invalid UTF-8 is replaced. Such
expansion can exceed the explicit window and is `oversized`, never silently tailed/truncated.
Container records do not acquire a deployment SHA. Docker periods still return the entire
snapshot with `applied=false`: physical timestamps cannot prove traceback event boundaries.

Implementation is **bounded whole-text redaction, not streaming raw redaction**. The
subprocess uses a pipe drained in <=64 KiB reads into a private unnamed temporary file,
with strict file size <=64 MiB (other commands <=8 MiB). It merges stderr, enforces the
existing 30s command deadline, kills/waits on failure/timeout, and closes the spool on every
exit. Raw spool is never in the HTTP tree. Docker sources are fetched and published one at
a time, not four retained strings. Whole-text secret/header/URL redaction precedes record
splitting, so page/chunk boundaries and arbitrarily long auth headers cannot leak known
values. Each redaction pass is bounded to **64 MiB UTF-8 output**, including expansion;
regex matches are iterated rather than collected into a list. Timestamp records and pages
are generators, with no 16384-line limit or millions of retained dicts. Only current page
entries, the current capture/redacted strings, and page filenames remain in memory.

Numeric publication bounds:
- Docker: <=256 MiB serialized JSON/source, <=8192 pages/source, <=256 KiB/page.
  Page packing targets 64 KiB record metadata, with <=16 Ki-character fragments; `text`
  remains duplicated for legacy readers and contributes to the actual serialized cap.
- Generation page bytes: <=1408 MiB (4 x256 MiB Docker +4 x96 MiB reserve for unchanged
  task/query/build/deploy paths), excluding the small bounded manifest/lock files.
  Retention keeps the latest plus the previous generation for a 600s read window counted from
  supersede time (`max_retained_generations=2`, byte budget <=2816 MiB); a refresh that would
  exceed this is postponed, not a silent deletion. Raw subprocess spool adds <=64 MiB on the
  temporary filesystem. SIGTERM cleans an unpublished generation; a SIGKILL/host crash leaves
  orphan pages that recovery removes under the collection lock before the next collection,
  only after verifying owned/private generation markers (ambiguous or foreign paths fail
  closed, never unlink).
- Client: <=8192 pages/source, <=4 MiB manifest, unchanged <=512 KiB individual HTTP page.
  Cursors are bound to an immutable per-generation manifest and survive refresh until the
  read window expires; `next=null` ends continuation. The larger manifest bound covers all
  four 8192-name Docker lists plus unchanged non-Docker sources.

Capture/redaction/output/page bound overflow removes this source's staged pages and publishes
`oversized` with no partial `ok`; other sources remain independently readable. The generation
budget is checked before each page write. Publication I/O/manifest failure keeps the previous
manifest and removes unpublished cleaned pages on handled exceptions. Known ownership/private
mode, atomic manifest-last publication, terminal escaping and no raw error-body output remain.
`source.bounds`, `source.gap`, and the generation budget are machine readable; the CLI returns
source bounds/gap metadata. Raw/decoded/working strings may coexist: for 64 MiB input, Python
four-byte Unicode storage may use ~256 MiB per full string, with additional temporary copies.
This is not a 64 MiB RAM promise, and no new systemd MemoryMax was guessed.

Synthetic Linux `resource.getrusage(RUSAGE_SELF).ru_maxrss` measurements (separate Python3
process per case, `publish()` with only one synthetic Docker source, no Docker/network):
64 MiB ASCII long line => 1366 pages /128.6 MiB serialized /143.5 MiB peak RSS;
30 MiB short timestamped lines =>2575 pages /193.7 MiB serialized /75.4 MiB peak;
32 MiB repeated known-secret text =>1073 pages /101.0 MiB serialized /147.4 MiB peak;
64 MiB almost-ASCII plus one non-BMP character =>1366 pages /128.6 MiB serialized /
335.3 MiB peak. These are measured examples, NOT a worst-case upper bound or service-load
acceptance. Other non-Docker sources and runtime services also consume memory.

**Runtime risk:** the existing oneshot service still has a 45s TOTAL deadline; command I/O
alone is allowed 30s per command. Large short-line snapshots require substantial CPU, JSON
and filesystem work; multiple sources/slow storage can exceed 45s. No interval or refresh
readiness is claimed without separately authorized live measurement. On SIGTERM the collector
runs cleanup and exits non-zero (not a swallowed success); rollback checks the durable latest
pointer so a signal after the atomic latest replace never deletes an already-published snapshot.
On SIGKILL recovery runs before the
next collection, so repeated 45s timeouts do not grow the orphan disk bound. The old atomic
snapshot is retained and status reports failure/staleness; freshness remains 120s. A postponed
refresh is explicit in `status.json` and exits with the retained manifest's summary code,
never a false success. No unit
timeout/memory setting was increased blindly. The bounded window is supported locally,
not unconditional live capture of every retained record.

Remaining B2 gaps are unchanged: task/query/activation 8 MiB limits and their own record/page
limits, file-only scheduler/manager exclusions, controller-delivery unavailable, unknown or
encoded secret policy limits, exact Docker event-period filtering, and live Docker/Caddy/
TLS/systemd/load/revocation acceptance. B2 is not closed by this block.

### B2b: private per-attempt activation/build diagnostics (not full B2)

`activate_solution.py` now captures its actual platform subprocess pipes, not offsets in
mixed `lab.log`. Artifacts are stored ONLY in `<runtime-state>/activation-diagnostics/`
(owned 0700, regular 0600, atomic replace), outside the HTTP page tree. Installation includes
`activation_diagnostics.py`; no new service, privileges or automatic collector refresh.
The existing assignment activation lock serializes attempts. A new random attempt id is
allocated even for a repeated SHA, with exact assignment/attempted SHA, UTC start/end,
step, stream, exit code and timeout/start-failure/interruption outcome. Failed prechecks
have attempt metadata/failure_step even with no subprocess output. Activation state,
unknown-result, process-group cleanup and rollback semantics are unchanged.

`deploy` publishes the available activation pipes and step metadata. `bi-build` is the
`bi_deploy` pipe subset: it contains storage/build/snapshot/restart AND rollback messages,
not a falsely isolated builder-only log. The existing lab.sh builder and rollback
`2>&1 | mask | tee` pipelines already forward their complete available output to activation
stdout. Original Docker stdout vs stderr identity and exact cross-stream interleaving are
NOT recoverable. Other platform pipe stdout/stderr are distinguished; order is per stream.
No code from logs or candidate files is executed by capture/collector/client.

Records expose `sha`, `attempt`, `step`, `stream`; manifest source `attempts` also lists
empty-output steps, outcomes and provenance. Container/task/query logs are NOT assigned
this SHA. `logs.py --service bi-build --sha <full-40-hex-sha> --json` selects matching
records; repeat service/SHA/period on every continuation until next=null. Attempt metadata
remains visible even when selected records are empty. Activation timestamps are STEP START
times, not timestamps of individual output events; period selection is by that attribution.
`controller-delivery` remains explicitly unavailable: controller-only fetch/SSH/delivery
errors are not transported to this VM; existing dispatch/controller attempted/deployed SHA
and failure-step handling is reused unchanged.

Capture retains at most 8 MiB total pipe bytes per attempt, at most 16 private attempts;
all excess output is still drained to preserve subprocess behavior, but the whole capture
is explicitly oversized (never a truncated success). Private serialized artifacts have a
shared writer/reader bound of 49 MiB (8 MiB * 6 JSON escaping + 1 MiB metadata reserve).
Serialized overflow saves a small explicit failure artifact without records/steps.
Collector still refuses retained text over 8 MiB as a whole; large-history streaming is
not implemented. Raw buffers/artifacts remain private and are never HTTP resources.
Running, interrupted, oversized and failed attempts no longer disable healthy attempts:
metadata remains visible, and selection containing incomplete captures returns partial=true
and CLI exit 2 with any available text. A healthy SHA alone is unaffected by a bad different
SHA; repeated attempts for one SHA are selected together. Unknown SHA is unavailable,
not empty success. Process failure with complete pipe capture is not itself missing output.

Under the existing assignment lock, retention is checked/pruned BEFORE a new running marker.
Malformed/oversized owned private UUID artifacts are preserved, consume retention slots,
and contribute a safe history issue (partial even for healthy selections because their SHA
is unknown). Only validated matching completed attempts are pruned. If ambiguous/running
artifacts occupy all 16 slots, initialization refuses before writing a marker; operator
recovery is required. Foreign assignment, unsafe modes/links and unexpected filenames fail
closed without deletion. Capture write failures do not change deploy semantics; failed
initialization leaves no new marker. Absence of an attempt is not evidence of no deploy.
Completed private history is not a guaranteed complete controller/deploy audit.

Collector validates private ownership/modes/no symlink/hardlink, assignment and attempt/SHA
consistency, redacts the complete records (including chunk-boundary secrets) BEFORE atomic
HTTP publication. It never serves raw artifacts. Unknown/encoded secrets remain outside the
known-value policy. No real build/Docker/rollback/TLS/HTTP or installation has been tested by
this block; synthetic tests alone are not integration evidence. B2c binding/refresh is implemented
locally only; large-source streaming, file-only scheduler/manager and live acceptance remain outstanding.


## Доверенная веб-сдача (issue #45)

`submission_http.py` — controller-only WSGI application на stdlib: `/submission` показывает
срок UTC, подтверждение и кнопку «Я закончил»; `/submission/status` возвращает allowlisted JSON.
POST вызывает существующий `lab_lifecycle.finish`, GET не меняет lifecycle. Индивидуальный Basic
пароль проверяется локально контроллером из `diagnostics_credentials`; ВМ для авторизации и
чтения статуса не нужна. Форма требует Origin и HMAC CSRF token со сроком, ответы no-store.
Долгий POST синхронный; повтор после разрыва безопасен благодаря lifecycle lock/frozen references.
Автоматическая проверка обозначена `blocked_by_44`, scanner не запускается.

Контроллер запускается отдельным `lab/deploy/neral-lab-submission@.service`, от пользователя lab,
с теми же Gitea/lifecycle env и scoped sudo rights, что у deadline unit. Private файл
`/etc/neral-lab/submission/<assignment>.env` задаёт только пути/несекретную конфигурацию:
`DEPLOY_CONFIG`, `ENTRY_CONFIG`, `SUBMISSION_ORIGIN`, `SUBMISSION_PORT`, `YC_VM_STATE_DIR`.
Root-owned env-файлы не должны быть доступны на запись кандидату. Origin — отдельный постоянный
HTTPS origin конкретного задания; один instance/порт на assignment, без multi-tenant registry.
Код установлен в `/opt/neral`, как существующий lifecycle. CLI слушает только 127.0.0.1.

Пример постоянного маршрута — `lab/deploy/submission.Caddyfile.example`: `SUBMISSION_HOST` и
`SUBMISSION_PORT` задаются proxy-процессу. Это ОТДЕЛЬНЫЙ Caddy service, который не включается в
entry/tunnel units, останавливаемые finish. DNS/публичный TLS настраиваются оператором заранее;
не использовать тестовый VM tunnel как маршрут статуса. Кандидату передаётся полный постоянный
URL `/submission` и его пароль страницы. При новой выдаче оператор передаёт
`create-assignment --submission-url https://<persistent-host>/submission`: ссылка добавляется
в README ДО фиксации template digests, повтор не меняет готовый репозиторий. Передавать параметр
можно только после установки маршрута. Для существующего репозитория ссылка передаётся отдельно,
без молчаливой перезаписи шаблона. В основной VM-карточке ссылка пока не показывается.

Запуск и installation здесь НЕ выполнялись. Caddy binary отсутствует, пример Caddyfile не
проверен живым Caddy. Systemd/TLS/auth/browser/cloud E2E требуют отдельно разрешённой приёмки.
WSGI runner рассчитан на текущий одиночный R&D-сценарий: во время долгой сдачи один instance
последовательно обслуживает запросы. Полноценный автоматический pipeline #44 отсутствует.

Проверка без сети: `PYTHONPATH=lab/scripts python3 -m unittest test_submission_http -q`.
Тесты покрывают inert GET/status, auth/Origin/CSRF/confirmation/body limits, санитизированный
failure и связку HTTP -> настоящий finish -> frozen state с doubles внешних эффектов.
