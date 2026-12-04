# Gitea (org `assignments`) — доступы и клиент API

Source of truth по назначению: `lab/docs/architecture.md` (разделы про Gitea) и
`lab/docs/requirements.md` (FR-02, FR-05, FR-06, NFR-03). Задача — neral_platform#12.

- Gitea self-hosted, управление только через REST API. **Webhooks и Actions отключены**,
  входящих webhook от Gitea нет; lab-ctl опрашивает Gitea раз в 30 с.
- Регистрация отключена, локальные аккаунты кандидатов, org `assignments`.
  Кандидат — write только своего приватного repo `assignments/<assignment_id>`.
- Admin-токен Gitea — только на `lab-ctl`, в защищённом окружении процесса, вне git.
- Отдельная Gitea VM в A2, compose и живая приёмка — следующие блоки #12.

## Состав блока

| Файл | Ответственность |
| --- | --- |
| `lab/scripts/gitea_api.py` | единственный клиент admin API Gitea (stdlib `urllib`), CLI `head` / `status` / `set-status` |
| `lab/scripts/test_gitea_api.py` | unittest с подменённым транспортом/opener; `socket.create_connection` и `socket.connect` запрещены в каждом тесте |

Сессия: ветка `feature/c2-gitea` от base `31a0a99d31d82021005280a8ca2fc2419777eb6b`;
ведущий openai-codex/gpt-6.1-sol/pi, исполнитель zai/glm-5.4:low/pi.

## Что проверено локально, а что нет

**Проверено (fake evidence):** логика клиента — метод, путь, заголовки и payload запросов;
парсинг ответов; явные ошибки при 401/403/404/5xx/redirect/timeout/transport/malformed JSON/schema;
отклонение небезопасных `assignment_id`/`sha`/`state` до запроса; отсутствие токена в stdout/stderr
и в URL. Транспорт подменён, реального Gitea в тестах нет.

**Не проверено:** отказ redirect реальным обработчиком urllib (в тестах — только статус 3xx от fake-транспорта); совместимость с реальным Gitea REST API (версия API, точные поля ответов
`/branches/{branch}` и `/statuses/{sha}`), TLS с самоподписанным сертификатом, реальный
clone/push/revoke/restore кандидата, период опроса 30 с. Тесты не доказывают ничего про 30 с —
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
```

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

## Границы TLS и секретов

- Разрешён только `https://`; `http://`, userinfo в URL, query/fragment отклоняются.
- `--timeout` — конечное положительное число; `nan`, `±inf`, `0` и отрицательные отклоняются до транспорта.
- Проверка сертификата всегда включена. Для самоподписанного сертификата тестового этапа —
  `GITEA_CA_FILE`; `verify=false` не предусмотрен.
- Redirect не выполняется: ответ 3xx — ошибка, токен не уйдёт на другой origin.
- Токен читается только из окружения, уходит только в header, не попадает в URL, argv и вывод.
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
