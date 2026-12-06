#!/usr/bin/env python3
"""Статическая страница задания на ВМ задания (FR-12, ADR-029; #37 блок 2a).

Рендерер собирает ОДИН файл `index.html`, который Caddy ВМ отдаёт по корню :8080 под basic-auth
(compose монтирует каталог страницы как `/srv/page:ro`). Это статическая страница, а не портал: ни
базы, ни шаблонизатора, ни запросов к сервисам, ни кандидатского кода (он не импортируется и не
исполняется).

Источники — только явные пути, которые передаёт вызывающий (`lab.sh render-page` в runtime):
  --state <каталог state runtime>   читается ОДИН файл state/secret.env; из него берутся ТОЛЬКО
                                    поля allowlist (пароль ClickHouse candidate, логин и пароль
                                    Airflow); остальные значения (загрузчик, Postgres, ключи
                                    Airflow, bcrypt-хеш страницы) не используются и на страницу не
                                    попадают;
  --gitea-state <state.json задания> state, который пишет `gitea_api.create_assignment`
                                    (`assignment`, `user`, `password`, `phase`); repo =
                                    `assignments/<assignment>`;
  --task <файл>                     текст задания (README.md кандидатского комплекта);
  --deploy-status <файл>            НЕОБЯЗАТЕЛЬНЫЙ JSON state активации (`activate_solution` пишет
                                    `<state-dir>/<assignment>/deploy.json`): `attempted_sha`,
                                    `deployed_sha`, `status`, `step`, `attempted_at`, `deployed_at`
                                    (ключи вне списка игнорируются). Файла нет — на странице честно
                                    сказано, что деплой ещё не выполнялся;
  --out <каталог>                   каталог страницы (создаёт `lab.sh init`; рендерер требует
                                    существующий каталог и пишет `<каталог>/index.html`).

Второй вход — `render_candidate_page`: его вызывает платформенный dispatcher ВМ
(`lab/scripts/lab_dispatch.py`), когда автодеплой уже обновляет страницу после активации. На ВМ нет
state Gitea (там admin-токен и реквизиты кандидата остаются на lab-ctl), поэтому страница собирается
из документа allowlist, который присылает `lab/scripts/deploy_assignment.py`, а не из state-файлов.

Секреты: файл страницы — 0600, атомарная замена; в stdout/stderr попадают только путь и статус —
ни одного значения из state. Ссылки на сервисы на странице относительные (`/clickhouse/`,
`/airflow/`, `/bi/`): так они не зависят от адреса прокси `lab-ctl`, а реквизиты не попадают в URL.
Все динамические значения экранируются (`html.escape`): текст задания — обычный markdown-файл, и
страница не должна ломаться от `<`.

Коды выхода: 0 — страница записана; 2 — отказ (нет/небезопасный вход, нет обязательного поля).
"""

import argparse
import html
import json
import os
import re
import stat
import sys
import tempfile

PAGE_FILE = "index.html"
MAX_SECRET_ENV_BYTES = 64 * 1024
MAX_JSON_BYTES = 64 * 1024
MAX_TASK_BYTES = 512 * 1024

# Allowlist полей secret.env: единственное, что рендерер берёт из state runtime.
SECRET_FIELDS = ("CLICKHOUSE_CANDIDATE_PASSWORD", "AIRFLOW_USERNAME", "AIRFLOW_PASSWORD")
# Пользователь ClickHouse — платформенный (lab/runtime/clickhouse/users.xml); сверяется тестом.
CLICKHOUSE_USER = "candidate"
CLICKHOUSE_DB = "larch_valley"
# Те же ключи, что пишет `gitea_api.create_assignment` в state задания.
GITEA_FIELDS = ("assignment", "user", "password", "phase")
# Поля state активации: те же имена, что пишет `activate_solution` (сверяется тестом). Свободного
# текста (`detail`, сырой stderr) в state нет и на страницу он не попадает: только статус и шаг.
DEPLOY_FIELDS = ("attempted_sha", "deployed_sha", "status", "step", "attempted_at", "deployed_at")
# Формат идентификатора задания — как gitea_api.ASSIGNMENT_RE (сверяется тестом).
ASSIGNMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
GITEA_URL_RE = re.compile(r"^https?://[^\s/?#@]+(:\d+)?(/[^\s?#@]*)?$")


class Refused(Exception):
    """Отказ без значений секретов: текст безопасен для печати."""


def _lstat(path, label):
    try:
        return os.lstat(path)
    except FileNotFoundError:
        raise Refused("%s не найден" % label)
    except OSError:
        raise Refused("%s не читается" % label)


def _read_limited(path, label, limit):
    """Байты обычного файла (не symlink) в пределах размера."""
    info = _lstat(path, label)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise Refused("%s должен быть обычным файлом, не symlink" % label)
    if info.st_size > limit:
        raise Refused("%s больше предела %d байт" % (label, limit))
    try:
        with open(path, "rb") as handle:
            return handle.read(limit + 1)
    except OSError:
        raise Refused("%s не читается" % label)


def _require_private_file(path, label):
    """Файл с реквизитами: обычный, нашего uid, ровно 0600 (как пишет gitea_api)."""
    info = _lstat(path, label)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise Refused("%s должен быть обычным файлом, не symlink" % label)
    if info.st_uid != os.geteuid():
        raise Refused("%s принадлежит другому пользователю" % label)
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise Refused("%s должен иметь права 0600" % label)


def parse_dotenv(raw, label):
    """Разобрать dotenv-текст: значения в single/double quotes — без кавычек и подстановок."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("%s не читается как UTF-8" % label)
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


def read_secret_fields(state_dir):
    """Поля allowlist из `state/secret.env`; отсутствие любого — отказ (страница без доступа бесполезна)."""
    path = os.path.join(state_dir, "secret.env")
    _require_private_file(path, "state/secret.env")
    values = parse_dotenv(_read_limited(path, "state/secret.env", MAX_SECRET_ENV_BYTES),
                          "state/secret.env")
    allowed = {key: values.get(key, "") for key in SECRET_FIELDS}
    absent = [key for key, value in allowed.items() if not value]
    if absent:
        raise Refused("в state/secret.env нет обязательных полей: %s" % ", ".join(absent))
    return allowed


def read_gitea_fields(path):
    """Реквизиты кандидата из state задания Gitea: только `assignment`, `user`, `password`, `phase`."""
    _require_private_file(path, "state задания Gitea")
    try:
        document = json.loads(_read_limited(path, "state задания Gitea", MAX_JSON_BYTES).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Refused("state задания Gitea испорчен (не JSON)")
    if not isinstance(document, dict):
        raise Refused("state задания Gitea испорчен (ожидается объект)")
    fields = {}
    for key in GITEA_FIELDS:
        value = document.get(key)
        if not isinstance(value, str) or not value:
            raise Refused("в state задания Gitea нет поля %s" % key)
        fields[key] = value
    if not ASSIGNMENT_RE.fullmatch(fields["assignment"]):
        raise Refused("state задания Gitea: недопустимый идентификатор задания")
    return fields


def read_deploy_status(path):
    """Необязательный статус деплоя: только известные ключи; None — файла нет (деплой не выполнялся)."""
    if path is None:
        return None
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refused("статус деплоя не читается")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise Refused("статус деплоя должен быть обычным файлом, не symlink")
    try:
        document = json.loads(_read_limited(path, "статус деплоя", MAX_JSON_BYTES).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Refused("статус деплоя испорчен (не JSON)")
    if not isinstance(document, dict):
        raise Refused("статус деплоя испорчен (ожидается объект)")
    return {key: str(document[key]) for key in DEPLOY_FIELDS
            if isinstance(document.get(key), str) and document[key]}


def read_task(path):
    raw = _read_limited(path, "текст задания", MAX_TASK_BYTES)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("текст задания не читается как UTF-8")


def repo_url(gitea_url, assignment_id):
    """URL репозитория задания: базовый адрес Gitea без реквизитов в URL."""
    base = gitea_url.strip().rstrip("/")
    if not GITEA_URL_RE.fullmatch(base):
        raise Refused("--gitea-url: ожидается http(s)://host[:port][/path] без логина и пароля")
    return "%s/assignments/%s" % (base, assignment_id)


TASK_BLOCK_STARTS = ("#", "- ", "* ", ">", "|", "```", "~~~")


def _inline(text):
    """Инлайн-разметка текста задания: код, жирный, ссылка → её текст. Вход уже экранирован."""
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    return re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", out)


def render_task(text):
    """Минимальная разметка markdown-текста задания без внешних зависимостей.

    Блоки: заголовки #, маркированные списки (строки-продолжения приклеиваются к элементу), цитата >,
    таблицы по строкам |, код в ```/~~~ и абзацы. Все значения экранируются до инлайн-разметки, поэтому
    `<` в тексте задания не становится разметкой страницы.
    """
    lines = text.splitlines()
    blocks = []
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped:
            index += 1
            continue
        if stripped[:3] in ("```", "~~~"):
            fence = stripped[:3]
            index += 1
            code = []
            while index < len(lines) and not lines[index].strip().startswith(fence):
                code.append(lines[index])
                index += 1
            index += 1
            blocks.append("<pre>%s</pre>" % html.escape("\n".join(code)))
            continue
        if stripped.startswith("#"):
            level = min(len(stripped) - len(stripped.lstrip("#")), 3) + 1
            blocks.append("<h%d>%s</h%d>" % (
                level, _inline(html.escape(stripped.lstrip("#").strip())), level))
            index += 1
            continue
        if stripped.startswith(("- ", "* ")):
            items = []
            while index < len(lines) and lines[index].strip().startswith(("- ", "* ")):
                items.append(lines[index].strip()[2:].strip())
                index += 1
                while (index < len(lines) and lines[index].strip()
                       and not lines[index].strip().startswith(TASK_BLOCK_STARTS)):
                    items[-1] += " " + lines[index].strip()
                    index += 1
            blocks.append("<ul>%s</ul>" % "".join(
                "<li>%s</li>" % _inline(html.escape(item)) for item in items))
            continue
        if stripped.startswith(">"):
            quote = []
            while index < len(lines) and lines[index].strip().startswith(">"):
                quote.append(lines[index].strip()[1:].strip())
                index += 1
            blocks.append("<blockquote>%s</blockquote>" % _inline(html.escape(" ".join(quote))))
            continue
        if stripped.startswith("|"):
            rows = []
            while index < len(lines) and lines[index].strip().startswith("|"):
                rows.append(lines[index].strip())
                index += 1
            # таблицы показываются как текст без инлайн-разметки: markdown-таблица в <pre> читается
            blocks.append("<pre>%s</pre>" % html.escape("\n".join(rows)).replace("`", "").replace("**", ""))
            continue
        paragraph = []
        while (index < len(lines) and lines[index].strip()
               and not lines[index].strip().startswith(TASK_BLOCK_STARTS)):
            paragraph.append(lines[index].strip())
            index += 1
        blocks.append("<p>%s</p>" % _inline(html.escape(" ".join(paragraph))))
    return "\n".join(blocks)


def _row(label, value, note=""):
    return "<tr><th>%s</th><td><code>%s</code></td><td>%s</td></tr>" % (
        html.escape(label), html.escape(value), html.escape(note))


def deploy_section(deploy):
    """Раздел статуса деплоя: поля state активации; без файла — честное «ещё не выполнялся»."""
    if deploy is None:
        return ("<p>Деплой этого задания ещё не выполнялся. Пуш в <code>main</code> — рабочий "
                "контракт: платформа опрашивает Gitea каждые 30 секунд и разворачивает точный "
                "commit из <code>main</code> без ваших действий; здесь появятся его SHA и статус.</p>")
    rows = "".join([
        _row("Попытка (attempted_sha)", deploy.get("attempted_sha", "—"),
             "commit, который платформа пыталась развернуть"),
        _row("Развёрнуто (deployed_sha)", deploy.get("deployed_sha", "—"),
             "commit, который работает сейчас"),
        _row("Статус", deploy.get("status", "неизвестен"), deploy.get("step", "")),
        _row("Время попытки", deploy.get("attempted_at", "—"), "UTC"),
        _row("Время развёртывания", deploy.get("deployed_at", "—"), "UTC"),
    ])
    return ("<table class=\"grid\"><tbody>%s</tbody></table>"
            "<p>Пустой <code>deployed_sha</code> означает, что эта попытка ещё не развёрнута: "
            "на странице видны только статус и шаг, без служебных логов.</p>" % rows)


def build_page(secret, gitea, repository, deploy, task_text):
    """Собрать HTML страницы: все динамические значения экранируются."""
    access_rows = "".join([
        _row("ClickHouse: логин", CLICKHOUSE_USER, "полный доступ к данным своей ВМ"),
        _row("ClickHouse: пароль", secret["CLICKHOUSE_CANDIDATE_PASSWORD"],
             "пользователь candidate, база larch_valley"),
        _row("Airflow: логин", secret["AIRFLOW_USERNAME"], "UI /airflow/, роль User"),
        _row("Airflow: пароль", secret["AIRFLOW_PASSWORD"], "тот же вход"),
        _row("Gitea: логин", gitea["user"], "репозиторий задания, ветка main"),
        _row("Gitea: пароль", gitea["password"], "clone/push по HTTPS"),
    ])
    data_rows = "".join([
        _row("ClickHouse: база", CLICKHOUSE_DB,
             "аналитические таблицы можно создавать в ней же или в своих базах"),
        _row("Пользователь ClickHouse", CLICKHOUSE_USER, "тот же, что в доступах"),
        _row("Период данных", "2024-05-01 … 2026-06-14", "по календарю raw-набора"),
        _row("Состав", "23 таблицы: dim_* — справочники, fact_* — факты",
             "грейн и колонки каждой таблицы — в docs/raw.md"),
    ])
    clone = "git clone %s.git" % repository
    push = "\n".join([
        "cd %s" % gitea["assignment"],
        "# … правки: bi/, docs/, README.md",
        "git add -A && git commit -m \"analysis: …\"",
        "git push origin main",
    ])
    return """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Задание: маркетинговые источники и выручка Larch Valley</title>
<style>
body { font-family: system-ui, sans-serif; max-width: 60rem; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; }
table.grid { border-collapse: collapse; width: 100%%; margin: 0.5rem 0 1.5rem; }
table.grid th, table.grid td { border: 1px solid #ccc; padding: 0.35rem 0.5rem; text-align: left; vertical-align: top; }
table.grid th { width: 14rem; background: #f4f4f4; font-weight: normal; }
pre { background: #f4f4f4; padding: 0.75rem; overflow-x: auto; }
.task { border-left: 3px solid #888; padding-left: 1rem; }
.note { color: #555; }
</style>
</head>
<body>
<h1>Задание: маркетинговые источники и выручка курорта Larch Valley</h1>
<p class="note">Larch Valley Golf &amp; Resort — вымышленный курорт синтетического демо-сценария.
Все показатели синтетические, персональных данных нет. Кейс открытый: единственного правильного
ответа и обязательной формулы нет.</p>

<h2>Что уже готово</h2>
<ul>
<li>Raw-слой в ClickHouse: база <code>larch_valley</code>, справочники <code>dim_*</code> и факты
<code>fact_*</code>. Данные уже загружены; если raw испорчен в работе, исходный набор
восстанавливает заказчик (интервьюер) документированной операцией.</li>
<li>Airflow — платформенный сервис по <code>/airflow/</code>: своих DAG у платформы нет, ваши можно
положить в <code>airflow/dags/</code>. dbt — инструмент платформы; отдельный конвейер от вас не
требуется.</li>
<li>BI — платформенный сервис по <code>/bi/</code>: в нём работает то, что лежит в <code>bi/</code>
вашего репозитория после деплоя. В шаблоне — минимальный starter: отвечает на <code>SELECT 1</code>
и показывает маркер. Он проверяет цепочку «репозиторий → деплой → страница», а не является
решением.</li>
<li>В репозитории: <code>README.md</code> (задание), <code>AGENTS.md</code> (правила работы и
AI-агентов), <code>docs/raw.md</code> (словарь raw-слоя), <code>bi/</code> (starter).</li>
</ul>

<h2>Текст задания</h2>
<div class="task">
%s
</div>

<h2>Доступы</h2>
<table class="grid"><tbody>
%s
</tbody></table>
<p>Сервисы: <a href="/clickhouse/play">ClickHouse Play (/clickhouse/play)</a>,
<a href="/airflow/">Airflow (/airflow/)</a>, <a href="/bi/">BI (/bi/)</a>. Пароль самой страницы
задания владелец передаёт отдельно: на странице его нет.</p>

<h2>Как подключиться к ClickHouse</h2>
<ol>
<li>Откройте <a href="/clickhouse/play">/clickhouse/play</a> — это встроенный интерфейс запросов
ClickHouse за тем же прокси (адрес — тот же, что у этой страницы). Сначала браузер спросит логин и
пароль страницы задания (basic-auth): это вход на страницу, а не в базу.</li>
<li>В самом Play в полях пользователя и пароля укажите реквизиты ClickHouse из таблицы доступов:
<code>candidate</code> и пароль. Прокси не передаёт basic-auth страницы в ClickHouse, поэтому без
этих реквизитов запрос получит отказ авторизации.</li>
<li>Выполните проверочный запрос <code>SELECT count() FROM larch_valley.fact_sale</code>: число
строк больше нуля означает, что доступ к raw работает.</li>
</ol>
<p>Из своего кода и скриптов запросы идут HTTP POST на <code>/clickhouse/</code>: SQL — телом
запроса, реквизиты — в заголовках <code>X-ClickHouse-User</code> и <code>X-ClickHouse-Key</code>
(пароль не подставляйте в URL). Пример — в <code>docs/raw.md</code> вашего репозитория.</p>

<h2>Репозиторий: clone и push</h2>
<pre>%s
</pre>
<p>Логин и пароль Gitea — в таблице доступов; git спросит их сам, пароль в URL не подставляется.
Работать можно в любой IDE и с любыми AI-агентами.</p>
<pre>%s
</pre>

<h2>Статус деплоя</h2>
%s

<h2>Данные</h2>
<table class="grid"><tbody>
%s
</tbody></table>
<p>Назначение, грейн и колонки таблиц — <code>docs/raw.md</code> в вашем репозитории.</p>

<h2>Границы</h2>
<ul>
<li>ВМ задания недоверенная: ssh, Docker, compose, конфиги платформы и её секреты вам не выдаются.</li>
<li>На странице только ваши реквизиты: административных, облачных и служебных паролей загрузчика
здесь нет и быть не может.</li>
<li>Аналитические таблицы в ClickHouse — ваши. Raw-набор восстанавливается только явной операцией
заказчика; порча raw в работе — ответственность решения.</li>
</ul>
</body>
</html>
""" % (render_task(task_text), access_rows, html.escape(clone), html.escape(push),
       deploy_section(deploy), data_rows)


def render(state_dir, gitea_state_path, gitea_url, task_path, deploy_path, out_dir):
    """Собрать и записать страницу; вернуть путь файла (значения секретов не возвращаются)."""
    gitea = read_gitea_fields(gitea_state_path)
    return render_candidate_page(state_dir, gitea, gitea_url, read_task(task_path), deploy_path,
                                 out_dir)


def render_candidate_page(state_dir, gitea, gitea_url, task_text, deploy_path, out_dir):
    """Записать страницу из уже прочитанных полей кандидата (вход платформенного dispatcher-а ВМ).

    `gitea` — только поля кандидата (`assignment`, `user`, `password`); admin-токен, state Gitea и
    маршрут его чтения остаются на lab-ctl. `task_text` — текст задания, который тоже приходит извне
    (на ВМ копии кандидатского комплекта нет).
    """
    if not os.path.isdir(out_dir):
        raise Refused("нет каталога страницы %s: его создаёт 'lab.sh init'" % out_dir)
    secret = read_secret_fields(state_dir)
    repository = repo_url(gitea_url, gitea["assignment"])
    page = build_page(secret, gitea, repository, read_deploy_status(deploy_path), task_text)
    target = os.path.join(out_dir, PAGE_FILE)
    try:
        fd, temp = tempfile.mkstemp(prefix=".page-", dir=out_dir)
    except OSError:
        raise Refused("не удалось создать файл страницы в %s" % out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(page)
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except OSError:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise Refused("не удалось записать страницу в %s" % out_dir)
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="render_page.py",
        description="Собрать статическую страницу задания (index.html) из state runtime и state Gitea.")
    parser.add_argument("--state", required=True, help="каталог state runtime (читается только secret.env)")
    parser.add_argument("--gitea-state", required=True, help="state задания, который пишет gitea_api")
    parser.add_argument("--gitea-url", required=True, help="базовый адрес Gitea: https://host[:port]")
    parser.add_argument("--task", required=True, help="файл текста задания (README.md шаблона)")
    parser.add_argument("--deploy-status", default=None, help="JSON последнего автодеплоя (необязательно)")
    parser.add_argument("--out", required=True, help="каталог страницы (compose монтирует его в Caddy)")
    args = parser.parse_args(argv)
    try:
        target = render(args.state, args.gitea_state, args.gitea_url, args.task,
                        args.deploy_status, args.out)
    except Refused as exc:
        print("отказ: %s" % exc, file=sys.stderr)
        return 2
    print("страница задания: %s (0600)" % target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
