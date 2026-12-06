# `lab/scripts` — доверенные команды `lab-ctl`

| Файл | Назначение |
| --- | --- |
| `gitea_api.py` | клиент admin API Gitea: head, статусы, создание/отзыв задания (C2) |
| `solution_snapshot.py` | подготовка снимка каталогов решения на точном SHA для доставки на ВМ задания (C1) |
| `fetch_solution.py` | получение точного commit задания из Gitea в закрытый временный mirror и снимок (C1) |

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
  сообщение видно в stderr; в сообщениях нет токена и адресов). Настоящая Gitea, TLS, права
  read-only токена и поведение
  её upload-pack (`want` по произвольному SHA, shallow) не проверялись: это отдельная живая
  приёмка. Тесты не доказывают настоящую аутентификацию и TLS.
- Остаточный риск живой приёмки: `git fetch --depth=1` скачивает все blobs commit, включая пути вне
  allowlist снимка, поэтому лимиты снимка (2000 файлов / 20 МиБ) **не** являются лимитом сети/диска
  загрузки. Для недоверенного репозитория безопасную границу (фильтр/квота) должен определить
  ведущий до живого запуска.
