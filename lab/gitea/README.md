# Gitea (org `assignments`) — доступы и клиент API

Source of truth по назначению: `lab/docs/architecture.md` (разделы про Gitea) и
`lab/docs/requirements.md` (FR-02, FR-05, FR-06, NFR-03). Задача — neral_platform#12.

- Gitea self-hosted, управление только через REST API. **Webhooks и Actions отключены**,
  входящих webhook от Gitea нет; lab-ctl опрашивает Gitea раз в 30 с.
- Регистрация отключена, локальные аккаунты кандидатов, org `assignments`.
  Кандидат — write только своего приватного repo `assignments/<assignment_id>`.
- Admin-токен Gitea — только на `lab-ctl`, в защищённом окружении процесса, вне git.
- Отдельная Gitea VM в A2, compose и живая приёмка — следующие блоки #12.
- **Закреплённая версия для этого клиента — Gitea v28.4.0** (тег go-gitea/gitea, 2026-11-15, не pre-release).
  Все endpoints и правила auth ниже подтверждены чтением исходников этого тега; при смене версии
  их нужно перепроверить. Наличие образа и запуск не проверялись (живой приёмки не было).

## Состав блока

| Файл | Ответственность |
| --- | --- |
| `lab/scripts/gitea_api.py` | единственный клиент admin API Gitea (stdlib `urllib`), CLI `head` / `status` / `set-status` / `create-assignment` / `revoke` / `assignment-status` |
| `lab/scripts/test_gitea_api.py` | unittest с подменённым транспортом/opener и stateful `FakeGitea`; `socket.create_connection` и `socket.connect` запрещены в каждом тесте |

Сессии: блок 1 — base `31a0a99d31d82021005280a8ca2fc2419777eb6b`; блок 2 (create/revoke) —
base `c6657b538ba68b2ae6e625dd935138911217ba28`; ведущий openai-codex/gpt-6.1-sol,
исполнитель zai/glm-5.4:low.

## Что проверено локально, а что нет

**Проверено (fake evidence):** логика клиента — метод, путь, заголовки и payload запросов;
парсинг ответов; явные ошибки при 401/403/404/5xx/redirect/timeout/transport/malformed JSON/schema;
отклонение небезопасных `assignment_id`/`sha`/`state` до запроса; отсутствие токена в stdout/stderr
и в URL. Транспорт подменён, реального Gitea в тестах нет.

**Проверено (fake evidence, блок 2 + круги 1–2):** доказательство владения — только authenticated `/user`
(публичный профиль не считается), неверный пароль/блокировка/чужой id → отказ; state — отказ на каталоге
`0755`, файле `0644`, symlink файла и каталога без чтения цели и без chmod, новое дерево `0700/0600`;
ready-повтор — отказ при удалённом/заменённом/публичном repo, admin, потерянном collaborator; revoked не
оживает после ручного unblock; `create-assignment` — намерение записано до мутаций,
пароль сохранён в state `0600` и не выводится, server IDs сверяются; повтор после `ready` не обращается
к contents и не трогает кандидатские изменения; изменённый локальный шаблон и изменённый файл при частичной
инициализации → `409` без записи; потерянный ответ create пользователя восстанавливается проверкой
пароля, потерянный ответ create repo → `OwnershipError`; совпадающие имена без state → отказ до мутаций;
`revoke` без state / с другим user_id / для admin → отказ до запроса; блокировка
→ удаление PAT через Basic → удаление SSH-ключей, повтор, пагинация, fail-closed при отсутствии/ошибке
Basic, отказ трогать admin/чужого; secret-и не попадают в URL/stdout/stderr; cookie-сессия честно
описана как «заблокирована», а не «удалена».

**Не проверено:** отказ redirect реальным обработчиком urllib (в тестах — только статус 3xx от fake-транспорта); совместимость с реальным Gitea REST API (версия API, точные поля ответов
`/branches/{branch}` и `/statuses/{sha}`), TLS с самоподписанным сертификатом, реальный
clone/push/revoke/restore кандидата, период опроса 30 с; **поведение реального Gitea v28.4.0** для
`create-assignment`/`revoke` (все ответы — из fake, совпадение полей ответов с реальным сервером —
только по исходникам); что старая cookie/токен/ключ реально перестают работать после `revoke` —
живая приёмка. Шаблон B3 не интегрирован (не в main); в тестах — синтетический fixture. Тесты не доказывают ничего про 30 с —
это требование к будущему опрос-демону, а не к этому клиенту.

Эти пункты закрываются живой приёмкой в A2 (отдельные блоки #12): Gitea VM + compose,
create-assignment (аккаунт, приватный repo из шаблона), revoke/restore, опрос-демон.
До этой приёмки C2 и ISO-05 не считаются принятыми.

## Запуск

Переменные окружения (значения — только в защищённом окружении lab-ctl, не в командной строке
и не в git):

| Переменная | Назначение |
| --- | --- |
| `GITEA_URL` | только `https://<host>[:<port>]` (порт 1–65535); path (кроме `/`), userinfo, query, fragment и malformed URL отклоняются до запроса |
| `GITEA_ADMIN_TOKEN` | admin-токен; уходит только в header `Authorization: token …` |
| `GITEA_CA_FILE` | необязательно: PEM-файл CA для самоподписанного TLS тестового этапа |
| `GITEA_STATE_DIR` | абсолютный путь каталога защищённого state назначений, вне git. Файлы `<assignment_id>.json` `0600`, атомарная замена. Хранит реквизиты кандидата и доказательство владения; значения не печатаются. Существующий каталог должен быть `0700`, принадлежать текущему пользователю и не быть symlink — иначе отказ, права чужого каталога **не меняются**; недостающие уровни создаются с `0700` (как `secure_state_dir` в `e2e/stand/yc`) |
| `GITEA_ADMIN_USERNAME` / `GITEA_ADMIN_PASSWORD` | логин/пароль **существующего** администратора Gitea; нужны только `revoke` для удаления personal access tokens (`/users/{u}/tokens` принимает только Basic auth). Задаются вместе, только из защищённого окружения lab-ctl. Без них `revoke` блокирует аккаунт и завершается с ошибкой «revoke is incomplete» (rc 1), полный успех не сообщается |

Тесты (без сети — socket.connect/create_connection замоканы на падение, артефактов и секретов):

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s lab/scripts -p 'test_gitea_api.py' -v
python3 -B lab/scripts/gitea_api.py --help
```

CLI (из корня репозитория; переменные уже заданы окружением):

```sh
python3 -B lab/scripts/gitea_api.py head <assignment_id>                 # SHA main
python3 -B lab/scripts/gitea_api.py status <assignment_id>               # доступность repo
python3 -B lab/scripts/gitea_api.py set-status <assignment_id> <sha> <state> <text>
python3 -B lab/scripts/gitea_api.py create-assignment <assignment_id> --template-dir <dir>
python3 -B lab/scripts/gitea_api.py revoke <assignment_id>
python3 -B lab/scripts/gitea_api.py assignment-status <assignment_id>
```

`--template-dir` — доверенный локальный каталог (в будущем — распакованный на точном ref шаблон B3,
в тестах — синтетический fixture). Каталог только читается в память: `.git` и symlink пропускаются,
ничего не исполняется и не импортируется; лимиты — 1 МиБ на файл, 20 МиБ и 2000 файлов на шаблон.

### Защищённый state назначения и реквизиты кандидата

Реквизиты кандидата (login `cand-<id>` и пароль) **сохраняются** в `GITEA_STATE_DIR/<assignment_id>.json`
и выдаются кандидату штатной защищённой выдачей lab-ctl — CLI их не печатает, в argv и выводе их нет.
Файл содержит: `phase` (`planned` → `ready` / `revoked`), `password`, `template` (sha256 каждого файла
исходного шаблона), `user_id`, `repo_id`.

Порядок `create-assignment`:
1. **До любых мутаций** — запись `planned`: запланированный случайный пароль и sha256 исходного шаблона.
2. Сверка существующих объектов ДО мутаций. Совпадение имени `cand-*`/`assignments/*` **не доказывает владение**:
   - пользователь существует, а `user_id` в state нет (типично после потерянного ответа `POST /admin/users`) —
     единственная проверка: **authenticated** `GET /api/v1/user` (`reqToken`, v28.4.0) с Basic login/password
     кандидата возвращает этого же пользователя (`login` и `id` совпадают с профилем). Публичный профиль
     `/users/{u}` читается анонимно и доказательством **не является**. Принял — сохраняем его `id` и продолжаем;
     иначе (чужой аккаунт, неверный пароль, блокировка, 2FA, любая ошибка) — `OwnershipError`, STOP без мутаций;
   - repo существует, а `repo_id` в state нет — `OwnershipError` (неоднозначный create после потерянного
     ответа `POST /orgs/.../repos`): STOP для ручного разбора, без присвоения и удаления;
   - admin-аккаунт или публичный/чужой пользователь — отказ.
3. Создание (org → пользователь → приватный repo с `auto_init:false` — первый коммит contents API создаёт `main`).
   Server `id` сохраняются в state сразу после ответа; повторно они сверяются с ответом.
4. Доставка шаблона — только пока `phase != ready`. Уже существующий файл возобновляется только при точном
   совпадении с исходным шаблоном (по sha256 из state); изменён кем-то — `409`, STOP без записи.
5. Write-доступ, `phase = ready`.

**Повтор завершённого (`ready`) create — read-only:** сверяются пользователь (тот же `id`, не admin,
не blocked), repo (тот же `id`, owner `assignments`, private) и collaborator write; любое несовпадение
(repo удалён/заменён/стал публичным, аккаунт стал admin, доступ потерян) — STOP без единого запроса на
мутацию. Шаблон не доставляется заново — ни GET, ни PUT/POST contents, кандидатская работа не затрагивается.
**`phase = revoked` необратим этим клиентом**: даже если администратор вручную снял `prohibit_login`,
create возвращает `409` без запросов; `planned`-назначение с обнаруженным `prohibit_login` помечается `revoked`. Изменённый локальный
шаблон после планирования — `409` без записи (намерение не переписывается). Пароль существующего
кандидата повторным create **не меняется**. `create-assignment` для revoked — `409`.

`revoke` требует доказательства владения: state есть, `user_id` совпадает с сервером, пользователь не admin.
Иначе `OwnershipError` до единого запроса — чужой `cand-*` не блокируется и его PAT/ключи не удаляются.

## Контракт операций

Все команды печатают JSON в stdout. При любой ошибке — код выхода 1, одна строка `error: …` в stderr.

| Операция | REST | stdout | ошибки |
| --- | --- | --- | --- |
| `head` | `GET /api/v1/repos/assignments/<id>/branches/main` | `{"assignment","branch","sha"}` | 404 — repo или ветка нет; schema — нет `commit.id` |
| `status` | `GET /api/v1/repos/assignments/<id>` | `{"available","full_name","private"}` | repo нет → `{"available": false, "full_name": null, "private": null}` с кодом 0; 401/403 — ошибка |
| `set-status` | `POST /api/v1/repos/assignments/<id>/statuses/<sha>` | `{"id","state"}` | 404 — repo или commit нет; schema — нет `id` |

`status` наружу отдаёт только признак доступности и имя repo; остальные поля ответа Gitea
(clone URL, внутренние ссылки) не печатает.

`set-status` payload: `{"state", "target_url", "description", "context": "lab/deploy"}`.
`state` ∈ `pending | success | error | failure` (статусы деплоя lab-ctl), `description` ≤ 255 символов.
Gitea хранит **историю** статусов коммита: каждый `set-status` добавляет новую запись,
итоговый статус коммита — последний по `context`. Поэтому повтор с тем же state безопасен
и не меняет видимый результат; более ранний статус после позднего (например, `pending` после
`success`) откатит видимый статус — вызывающий код обязан посылать статусы по порядку.
Клиент не ретраит запросы: при таймауте `POST` состояние на стороне Gitea неизвестно,
вызывающий повторяет вызов только по своему решению.

## Контракт create-assignment / revoke (Gitea v28.4.0)

Подтверждено по исходникам тега `v28.4.0` (raw.githubusercontent.com/go-gitea/gitea/v28.4.0/…):

| Шаг | Endpoint | Источник |
| --- | --- | --- |
| org | `GET/POST /api/v1/orgs[/{org}]`, visibility `private` | `routers/api/v1/api.go` (`/orgs`), `routers/api/v1/org/org.go` `Create` |
| кандидат | `POST /api/v1/admin/users` (`username`, `email`, `password`, `admin:false`, `visibility:private`, `must_change_password:false`) | `routers/api/v1/admin/user.go` `CreateUser` |
| приватный repo | `POST /api/v1/orgs/assignments/repos` (`private:true`, `auto_init:false`, `default_branch:main`; пустой repo — `services/repository/files/update.go` разрешает отсутствующую ветку при `repo.IsEmpty`) | `routers/api/v1/org/org.go`, `modules/structs/repo.go` `CreateRepoOption` |
| шаблон → main | `GET/POST/PUT /api/v1/repos/assignments/<id>/contents/<path>` (base64, `sha` при update) | `routers/api/v1/repo/file.go` `CreateFile`/`UpdateFile` |
| write только свой repo | `PUT /repos/assignments/<id>/collaborators/<user>` (`{"permission":"write"}`) + подтверждение `GET …/permission` | `routers/api/v1/repo/collaborators.go` `AddOrUpdateCollaborator` |
| блокировка | `PATCH /api/v1/admin/users/<u>` `{"prohibit_login": true}` + подтверждение `GET /api/v1/users/<u>` | `admin/user.go` `EditUser`, `routers/common/auth.go` `CheckSignedInUser` |
| PAT | `GET /api/v1/users/<u>/tokens?page=&limit=` → `DELETE /api/v1/users/<u>/tokens/{id}` — **только Basic admin** | `api.go` (`reqSelfOrAdmin(), reqBasicOrRevProxyAuth()`), `user/app.go` `DeleteAccessToken` |
| SSH-ключи | `GET /api/v1/users/<u>/keys` → `DELETE /api/v1/admin/users/<u>/keys/{id}` (admin token) | `admin/user.go` `DeleteUserPublicKey` |

Имена устойчивые: пользователь `cand-<assignment_id>` (при длине > 40 — `cand-<sha256[:35]>`),
repo `assignments/<assignment_id>`. Но имя — **не доказательство владения**: доказательство —
запись в защищённом state (см. ниже). Списки токенов/ключей пагинируются (`page`/`limit=50`).

### Что такое «revoke» и чем он не является

- `prohibit_login` заставляет Gitea отвергать **каждый** запрос заблокированного пользователя: web
  (`routers/web/web.go` `verifyAuthWithOptionsWeb`) и API (`api.go` `verifyAuthWithOptionsAPI`) отвечают
  запретом. Старая cookie-сессия, PAT и SSH-ключ перестают работать.
- **Cookie-сессия физически не удаляется** из session store — записи остаются, пока Gitea сам их не
  приберёт. Штатного admin API для этого нет (в v28.4.0 `prohibit_login` не трогает session store).
  После административного снятия блокировки старая cookie может снова стать действительной —
  снятие блокировки и «restore» вне этого контракта.
- Personal access tokens и SSH-ключи **удаляются реально** (списки после удаления перепроверяются
  пустыми). Пароль кандидата не меняется.
- Порядок и fail-closed: сначала `prohibit_login` (подтверждается повторным GET), затем PAT, затем ключи.
  Если после блокировки любой шаг не удался — `PartialRevokeError`: в stdout печатается фактически
  достигнутое (`blocked`, счётчики), в stderr — ошибка, rc 1. **Полный успех не сообщается**, пока все
  шаги не подтверждены. Повторный `revoke` безопасен.
- Клиент не ретраит запросы сам.

## Границы TLS и секретов

- Разрешён только `https://`; `http://`, userinfo в URL, query/fragment отклоняются.
- `--timeout` — конечное положительное число; `nan`, `±inf`, `0` и отрицательные отклоняются до транспорта.
- Проверка сертификата всегда включена. Для самоподписанного сертификата тестового этапа —
  `GITEA_CA_FILE`; `verify=false` не предусмотрен.
- Redirect не выполняется: ответ 3xx — ошибка, токен не уйдёт на другой origin.
- Токен читается только из окружения, уходит только в header, не попадает в URL, argv и вывод.
- Basic-заголовок строится только для `/users/<u>/tokens` (и их DELETE); на остальных запросах — admin token.
  Заголовки `Authorization` не смешиваются; Basic-пары в URL, argv и выводе нет.
- Пароль кандидата генерируется случайно (`secrets.token_urlsafe(32)`), сохраняется только в state-файле
(`0600`) и не печатается. Basic-заголовок строится: для `/users/<u>/tokens` — администратора (revoke),
для `/users/<u>` — один раз кандидата с запланированным паролем (только проверка владения).
  Сообщения об ошибках не включают тело ответа, URL с userinfo и текст transport-исключений;
  `__cause__` подавлен, traceback не печатается.
- Один запрос — ограниченный timeout (по умолчанию 10 с, `--timeout`), без retry.
- Сетевых вызовов на import нет.

## Исправления после ревью (круг 1)

- `head`: ответ с `commit: null`/списком/строкой или другими неверными формами даёт `GiteaError`
  «schema error» и rc 1 вместо AttributeError.
- `GITEA_URL`: malformed URL (`https://[invalid`), порт вне 1–65535 или не числовой, path, userinfo,
  query, fragment — контролируемый `ConfigError` без вывода значения. `--timeout nan/±inf/<=0` — rc 1 до транспорта.
- Тест реального соединения к `127.0.0.1:9` удалён (нарушал запрет сети): настоящий `_urllib_transport`
  проверяется с подменённым opener; все тесты блока блокируют socket.

## Блок 2: известные ограничения

- Basic auth на сервере должен быть включён (`ENABLE_BASIC_AUTHENTICATION`, по умолчанию `true`).
  Если он выключен, `revoke` сообщает partial.
- Совпадение fake с реальным Gitea проверено только по исходникам; живой приёмки не было.
- Compose, provisioning и облако в этом блоке не затрагивались.

## Круг ревью 1: дефект старого теста

`test_repeat_is_idempotent` разрешал повторный create обновлять изменённый локальный шаблон (ожидал `PUT`).
Это был дефект теста: он закреплял разрушительное поведение — повторный create перезаписывал бы и
кандидатские изменения. Ожидаемое поведение изменено по ревью (повтор не доставляет шаблон), тест заменён на
`test_repeat_after_ready_does_not_touch_template` и `test_repeat_with_changed_local_template_is_refused`.
