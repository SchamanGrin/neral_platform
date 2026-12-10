#!/usr/bin/env python3
"""Локальная приёмка runtime задания (#37, блок L1/L2) — три роли одного скрипта.

1. `prepare-input` — доверенная сторона на хосте: из state runtime (`secret.env`, `page-password`)
   собирает отдельный каталог browser-input ТОЛЬКО с кандидатскими реквизитами (basic-auth пароль
   страницы, логин/пароль Airflow, пароль ClickHouse candidate). Платформенные секреты (loader,
   Postgres, Fernet/webserver, bcrypt-хеш страницы) в этот каталог не попадают, поэтому его целиком
   можно монтировать в недоверенный браузерный контейнер. Исходный state в контейнер не монтируется.
2. `check-page` — доверенная сторона на хосте: HTTP GET страницы задания с basic-auth (значения — в
   заголовке из памяти процесса, не в argv) и проверка, что на странице нет платформенных секретов.
   Страница при этом не исполняется: HTML проверяется как текст, JS не запускается.
3. `browser` — ограниченный одноразовый контейнер (рецепт `lab/runtime/local-run.md`): прогон по
   адресу `--base-url` (для compose — `http://caddy:8080`, из контейнера в сети задания):

   * страница задания под basic-auth: текст задания, `deployed_sha`; платформенных реквизитов в
     контейнере нет по построению (см. п. 1), их отсутствие на странице проверяет `check-page`;
   * ClickHouse через тот же origin: `SELECT count() FROM larch_valley.fact_sale` с реквизитами
     candidate в заголовках (не в URL);
   * вход Airflow: исходная форма `form input[name=username]`, реальный submit и подтверждённый
     authenticated UI (нет формы входа, есть ссылка выхода). 404/500/неожиданная страница/неверный
     пароль — отказ, а не «URL без /login»;
   * BI starter/решение: `SELECT 1` и ожидаемый маркер сборки; ошибка fetch (как TypeError прошлого
     прогона) — отказ, а не «маркер отрисовался».

Basic-auth проходит обычный challenge браузера (`http_credentials` контекста), пароль не
подставляется в URL. Текст консоли и DOM контролируются страницей, поэтому в сообщения и сводку
попадают только счётчики, статусы и схема/хост с фиксированным классом маршрута (без query,
fragment, userinfo и пути); сводка печатается в `finally`
и при падении. Значения секретов не печатаются никогда.

Класс маршрута задаётся явно (`--route-class`): `internal` (по умолчанию) — origin `http://caddy:8080`
в сети compose, `external` — внешний HTTPS-вход задания. Для `external` браузер доверяет CA входа
через пользовательскую NSS-базу Chromium (`certutil` в образе, `$HOME/.pki/nssdb`), а проверка
цепочки/срока/имени хоста остаётся включённой: `ignore_https_errors`, `--ignore-certificate-errors`
и `-k` не используются. Перед прогоном печатается безопасная шапка лога (`EVIDENCE ...`): класс
маршрута, время UTC и ожидаемый SHA — без URL, хоста, реквизитов и полей сертификата; для
`external` хост в сводке сети тоже скрыт (`<origin>`).
"""

import argparse
import base64
import os
import re
import ssl
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Платформенные секреты: их значения не должны оказаться ни на странице, ни в browser-input.
PLATFORM_SECRET_KEYS = (
    "CLICKHOUSE_LOADER_PASSWORD",
    "POSTGRES_PASSWORD",
    "AIRFLOW_FERNET_KEY",
    "AIRFLOW_WEBSERVER_SECRET_KEY",
    "LAB_BASIC_AUTH_HASH",
)
# Реквизиты кандидата — ровно тот набор, который выдаётся кандидату и нужен приёмке.
CANDIDATE_KEYS = (
    "LAB_BASIC_AUTH_USER",
    "AIRFLOW_USERNAME",
    "AIRFLOW_PASSWORD",
    "CLICKHOUSE_CANDIDATE_PASSWORD",
)
INPUT_ENV = "candidate.env"
INPUT_PASSWORD = "page-password"
# Заголовок текста задания (lab/template/larch_valley/README.md): маркер того, что отдана страница
# задания, а не 404-заглушка или чужой файл.
TASK_TEXT_MARKER = "маркетинговые источники"
# Форма входа Airflow 2.9.3: поля username/password в форме (проверено живым прогоном B2 на A2,
# e2e/tests/lab/b2-runtime/test_b2_runtime.py::_check_airflow_login).
LOGIN_FORM_SELECTORS = ("form input[name=username]", "form input[name=password]")
# Authenticated UI: в навигации Airflow 2.9.3 у вошедшего пользователя есть ссылка выхода.
AUTHENTICATED_MARKER = "a[href*='logout']"
# Логин ClickHouse кандидата закреплён в lab/runtime/clickhouse/users.xml (candidate), пароль — в state.
CLICKHOUSE_CANDIDATE_USER = "candidate"
# Маршруты одного origin задания: только они печатаются в сводке; путь за префиксом не выводится.
SAFE_ROUTE_PREFIXES = ("/clickhouse", "/airflow", "/bi")
# Класс маршрута приёмки: internal — origin в сети compose, external — внешний HTTPS-вход задания.
ROUTE_INTERNAL = "internal"
ROUTE_EXTERNAL = "external"
ROUTE_CLASSES = (ROUTE_INTERNAL, ROUTE_EXTERNAL)
# Внутренний origin задания (композ-сервис `caddy` или loopback) внешним входом быть не может:
# подмена external на internal не засчитывается. Значения хостов не печатаются.
INTERNAL_ORIGIN_HOSTS = ("caddy", "localhost", "127.0.0.1", "::1")
# Доверие внешнему входу: CA импортируется в пользовательскую NSS-базу Chromium (`$HOME/.pki/nssdb`).
NSS_CA_NICKNAME = "neral-lab-external-entry"
CA_PEM_BLOCK = re.compile(r"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----")
MAX_CA_BYTES = 64 * 1024
DEPLOYED_SHA = re.compile(r"[0-9a-f]{40}")


class AcceptanceError(Exception):
    """Отказ локальной приёмки; текст безопасен для печати (без значений секретов и текста страницы)."""


def parse_dotenv(path):
    """Прочитать dotenv state в формате lab.sh: `KEY='literal'` / `KEY=value`."""
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def read_page_password(directory):
    path = Path(directory) / INPUT_PASSWORD
    try:
        info = path.lstat()
    except OSError:
        raise AcceptanceError("нет %s" % INPUT_PASSWORD) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise AcceptanceError("%s должен быть обычным файлом 0600" % INPUT_PASSWORD)
    return path.read_text(encoding="utf-8").strip()


def assert_no_platform_secrets(html, secret_env):
    """На странице задания не должно быть платформенных секретов (значения не печатаются)."""
    for key in PLATFORM_SECRET_KEYS:
        value = secret_env.get(key)
        if value and value in html:
            raise AcceptanceError("на странице задания найден платформенный секрет: %s" % key)


def _check_literal(key, value):
    """Значение в каталог/файл-конфиг пишется как literal: перевод строки и кавычка недопустимы."""
    if not value or "\n" in value or "\r" in value or "'" in value:
        raise AcceptanceError("значение %s содержит недопустимые символы (кавычка/перевод строки)" % key)


def _is_git_root(path):
    """Признак корня рабочей копии git: `.git` — каталог с HEAD (основная копия) или файл (worktree)."""
    marker = path / ".git"
    if marker.is_dir():
        return (marker / "HEAD").exists()
    return marker.is_file()


def _inside_git_worktree(path):
    """Каталог внутри рабочей копии git: browser-input в git не попадает."""
    return any(_is_git_root(parent) for parent in (path, *path.parents))


def prepare_input(state_dir, out_dir):
    """Собрать browser-input: только кандидатские реквизиты из state, вне git, 0600.

    Отдельный каталог нужен, чтобы недоверенный браузерный контейнер не мог сосуществовать с
    платформенными реквизитами state (loader/Postgres/Fernet): монтируется он, а не $LAB_STATE.
    """
    state = Path(state_dir)
    out = Path(out_dir)
    if _inside_git_worktree(out):
        raise AcceptanceError("browser-input должен быть вне git: %s" % out)
    values = parse_dotenv(state / "secret.env")
    candidate = {}
    for key in CANDIDATE_KEYS:
        value = values.get(key)
        if not value:
            raise AcceptanceError("в state нет обязательного кандидатского поля %s" % key)
        _check_literal(key, value)
        candidate[key] = value
    page_password = read_page_password(state)
    _check_literal(INPUT_PASSWORD, page_password)

    out.mkdir(parents=True, exist_ok=True)
    out.chmod(0o700)
    expected = {INPUT_ENV, INPUT_PASSWORD}
    extra = sorted(entry.name for entry in out.iterdir() if entry.name not in expected)
    if extra:
        raise AcceptanceError("в browser-input посторонние файлы: %s" % ", ".join(extra))
    env_text = "".join("%s='%s'\n" % (key, candidate[key]) for key in CANDIDATE_KEYS)
    (out / INPUT_ENV).write_text(env_text, encoding="utf-8")
    (out / INPUT_PASSWORD).write_text(page_password + "\n", encoding="utf-8")
    for name in expected:
        (out / name).chmod(0o600)
    return sorted(expected)


def read_input(input_dir):
    """Прочитать browser-input; отказ, если смонтирован целый state или в нём платформенные поля."""
    directory = Path(input_dir)
    try:
        extra = sorted(entry.name for entry in directory.iterdir()
                       if entry.name not in (INPUT_ENV, INPUT_PASSWORD))
    except OSError:
        raise AcceptanceError("нет каталога browser-input: %s" % directory) from None
    if extra:
        raise AcceptanceError("в browser-input посторонние файлы (не монтируйте $LAB_STATE): %s"
                              % ", ".join(extra))
    values = parse_dotenv(directory / INPUT_ENV)
    leaked = [key for key in PLATFORM_SECRET_KEYS if key in values]
    if leaked:
        raise AcceptanceError("в browser-input попал платформенный секрет: %s" % ", ".join(leaked))
    unknown = sorted(set(values) - set(CANDIDATE_KEYS))
    if unknown:
        raise AcceptanceError("в browser-input лишние поля: %s" % ", ".join(unknown))
    missing = [key for key in CANDIDATE_KEYS if not values.get(key)]
    if missing:
        raise AcceptanceError("в browser-input нет кандидатских полей: %s" % ", ".join(missing))
    return {"values": values, "page_password": read_page_password(directory)}


def fetch_page(base_url, user, password, timeout=30, context=None):
    """HTTP GET страницы задания с basic-auth: (статус, HTML). Пароль — в заголовке, не в argv."""
    token = base64.b64encode(("%s:%s" % (user, password)).encode("utf-8")).decode("ascii")
    request = urllib.request.Request(base_url.rstrip("/") + "/",
                                     headers={"Authorization": "Basic " + token})
    options = {"timeout": timeout}
    if context is not None:  # TLS-контекст с доверенным CA входа, а не отключение проверки
        options["context"] = context
    try:
        with urllib.request.urlopen(request, **options) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, ""  # тело ошибки не читаем: печатать его нечего
    except urllib.error.URLError as error:
        raise AcceptanceError("страница задания недоступна: %s" % error.reason) from None


def read_ca_file(path):
    """Проверить CA-файл (PEM) внешнего входа и вернуть его путь.

    Файл получен из доверенного источника (сертификат входа со сверенным отпечатком), а не из
    проверяемого соединения: TOFU здесь нет. Монтируется в контейнер приёмки только для чтения.
    """
    ca = Path(path)
    try:
        info = ca.lstat()
    except OSError:
        raise AcceptanceError("нет CA-файла внешнего входа: %s" % ca) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise AcceptanceError("CA-файл должен быть обычным файлом, а не ссылкой")
    if info.st_mode & 0o022:
        raise AcceptanceError("CA-файл доступен на запись группе/другим: %s" % ca)
    if info.st_size == 0 or info.st_size > MAX_CA_BYTES:
        raise AcceptanceError("CA-файл пуст или слишком велик: %s" % ca)
    text = ca.read_text(encoding="utf-8", errors="replace")
    if not CA_PEM_BLOCK.search(text):
        raise AcceptanceError("в CA-файле нет PEM-сертификата: %s" % ca)
    return ca


def tls_context(ca_file):
    """TLS-контекст проверки с доверенным CA входа; без CA — None (проверка по умолчанию)."""
    if not ca_file:
        return None
    ca = read_ca_file(ca_file)
    try:
        return ssl.create_default_context(cafile=str(ca))
    except (ssl.SSLError, OSError):
        raise AcceptanceError("CA-файл не принят как CA-хранилище: %s" % ca) from None


def validate_origin(base_url):
    """Разобрать origin задания: схема и хост без userinfo/query/fragment."""
    try:
        parts = urllib.parse.urlsplit(base_url)
        parts.port  # ValueError на битом порту
    except ValueError:
        raise AcceptanceError("origin задания не разобран") from None
    if not parts.scheme or not parts.hostname:
        raise AcceptanceError("origin задания не разобран: нужна схема и хост")
    if parts.username or parts.password:
        raise AcceptanceError("в origin задания недопустимы реквизиты (userinfo)")
    if parts.query or parts.fragment:
        raise AcceptanceError("в origin задания недопустимы query/fragment")
    return parts


class Route:
    """Проверенный маршрут приёмки: класс, origin и (только для external) путь к CA входа."""

    def __init__(self, route_class, base_url, scheme, ca_file):
        self.route_class = route_class
        self.base_url = base_url
        self.scheme = scheme
        self.ca_file = ca_file

    @property
    def external(self):
        return self.route_class == ROUTE_EXTERNAL


def validate_route(route_class, base_url, ca_file, deployed_sha):
    """Проверить, что маршрут приёмки — действительно заявленный: внешний не подменён внутренним.

    internal — обычный origin в сети compose по http, без CA; external — только https на адрес
    внешнего входа (не композ-сервис и не loopback), с CA входа и полным ожидаемым deployed SHA.
    """
    if route_class not in ROUTE_CLASSES:
        raise AcceptanceError("неизвестный класс маршрута: %s" % route_class)
    parts = validate_origin(base_url)
    if route_class == ROUTE_INTERNAL:
        if ca_file:
            raise AcceptanceError("--ca-file относится к внешнему входу; internal проверяется без CA")
        if parts.scheme != "http":
            raise AcceptanceError("internal — origin в сети compose по http, а не %s" % parts.scheme)
        return Route(ROUTE_INTERNAL, base_url, parts.scheme, None)
    if parts.scheme != "https":
        raise AcceptanceError("external-приёмка требует https, а не %s" % parts.scheme)
    if parts.hostname in INTERNAL_ORIGIN_HOSTS:
        raise AcceptanceError("external не может быть внутренним адресом задания (caddy/loopback)")
    if not ca_file:
        raise AcceptanceError("external-приёмка требует --ca-file доверенного CA входа")
    if not deployed_sha or not DEPLOYED_SHA.fullmatch(deployed_sha):
        raise AcceptanceError("external-приёмка требует --deployed-sha (40 hex символов)")
    return Route(ROUTE_EXTERNAL, base_url, parts.scheme, read_ca_file(ca_file))


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def evidence_header(route, deployed_sha, captured_at):
    """Безопасная шапка лога приёмки: класс маршрута, время UTC и ожидаемый SHA.

    URL, хост, реквизиты и поля сертификата в шапку не попадают: лог сохраняется снаружи задания
    (до cleanup) и должен быть безопасен для показа без private-контекста.
    """
    return ("EVIDENCE route_class=%s captured_at=%s expected_sha=%s scheme=%s tls_trust=%s"
            % (route.route_class, captured_at, deployed_sha or "none", route.scheme,
               "nss-ca" if route.ca_file is not None else "none"))


def _certutil(args, timeout=60):
    """Вызов certutil. Вывод не печатается: в ошибках NSS могут быть поля сертификата."""
    try:
        return subprocess.run(["certutil", *args], capture_output=True, text=True,
                              timeout=timeout, check=False)
    except FileNotFoundError:
        raise AcceptanceError("в образе нет certutil (пакет libnss3-tools): доверие CA входа "
                             "не установлено") from None
    except subprocess.SubprocessError:
        raise AcceptanceError("certutil не выполнился: доверие CA входа не установлено") from None


def trust_ca_in_nss(ca_file, home=None):
    """Доверить CA внешнего входа пользовательской NSS-базе Chromium (`$HOME/.pki/nssdb`).

    Это не общий TLS-bypass: Chromium по-прежнему проверяет цепочку, срок и имя хоста, а доверенным
    становится только предъявленный CA — никакие `-k`/`ignore-certificate-errors` не используются.
    База читается браузером при старте, поэтому импорт идёт до запуска. Read-back `certutil -L`
    подтверждает, что CA действительно в базе; при любой ошибке — отказ, а не прогон без доверия.
    """
    ca = read_ca_file(ca_file)
    home_dir = Path(home) if home is not None else Path(os.environ.get("HOME") or "")
    if str(home_dir) in ("", "."):
        raise AcceptanceError("HOME не задан: Chromium читает NSS-базу из $HOME/.pki/nssdb")
    database = home_dir / ".pki" / "nssdb"
    try:
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        database.mkdir(mode=0o700, exist_ok=True)
    except OSError:
        raise AcceptanceError("каталог NSS-базы Chromium недоступен: HOME должен быть writable "
                              "(в контейнере -e HOME=/tmp)") from None
    database_name = "sql:" + str(database)
    if not (database / "cert9.db").exists():
        created = _certutil(["-N", "--empty-password", "-d", database_name])
        if created.returncode != 0:
            raise AcceptanceError("NSS-база Chromium не создана (certutil -N, rc=%s)"
                                  % created.returncode)
    added = _certutil(["-A", "-d", database_name, "-n", NSS_CA_NICKNAME, "-t", "C,,",
                       "-i", str(ca)])
    if added.returncode != 0:
        raise AcceptanceError("CA не добавлен в NSS-базу Chromium (certutil -A, rc=%s)"
                              % added.returncode)
    listing = _certutil(["-L", "-d", database_name])
    if listing.returncode != 0 or NSS_CA_NICKNAME not in (listing.stdout or ""):
        raise AcceptanceError("CA внешнего входа не найден в NSS-базе после импорта")
    return database


def check_page(state_dir, base_url, ca_file=None):
    """Доверенный контроль страницы задания: 200 с basic-auth, текст задания, нет платформенных секретов.

    Выполняется на хосте, а не в браузерном контейнере: у контейнера платформенных секретов нет
    (см. `prepare_input`), поэтому проверку утечки делает сторона, которая не рендерит страницу.
    Внешний вход проверяется с CA входа (`--ca-file`), а не с отключённой проверкой TLS.
    """
    parts = validate_origin(base_url)
    context = tls_context(ca_file)
    if context is not None and parts.scheme != "https":
        raise AcceptanceError("CA-файл относится к внешнему входу: нужен https-origin")
    values = parse_dotenv(Path(state_dir) / "secret.env")
    user = values.get("LAB_BASIC_AUTH_USER") or "candidate"
    status, html = fetch_page(base_url, user, read_page_password(state_dir), context=context)
    if status != 200:
        raise AcceptanceError("страница задания с basic-auth: HTTP %s (ожидался 200; до render-page — 404)"
                              % status)
    assert_no_platform_secrets(html, values)
    if TASK_TEXT_MARKER not in html:
        raise AcceptanceError("на странице задания нет текста задания")
    return status


def safe_url(url, redact_host=False):
    """URL для печати: только схема/хост/порт и фиксированный класс маршрута.

    Query, fragment, userinfo и сам путь не печатаются: путь в запросе страницы контролируется
    страницей и может содержать секрет, поэтому из пути остаётся только известный префикс
    `SAFE_ROUTE_PREFIXES`; остальное сворачивается в «иной маршрут». Для внешнего входа
    (`redact_host`) не печатается и хост: адрес входа задания приватный.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "<URL не разобран>"
    if not parts.scheme or not parts.hostname:
        return "<URL не разобран>"
    if redact_host:
        netloc = "<origin>"
    else:
        netloc = parts.hostname if port is None else "%s:%d" % (parts.hostname, port)
    path = parts.path or "/"
    if path == "/":
        return "%s://%s/" % (parts.scheme, netloc)
    for prefix in SAFE_ROUTE_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return "%s://%s%s/" % (parts.scheme, netloc, prefix)
    return "%s://%s <иной маршрут>" % (parts.scheme, netloc)


class BrowserEvents:
    """Безопасная сводка консоли и сети: счётчики, статусы и маршрут без query/userinfo/пути.

    Текст консольного сообщения, текст исключения страницы и DOM (`inner_text`) контролируются
    страницей и могут содержать секреты, поэтому они не сохраняются и не печатаются.
    """

    MAX_ENTRIES = 5

    def __init__(self, redact_host=False):
        self.console_errors = 0
        self.page_errors = 0
        self.failed_requests = []
        self.http_errors = []
        self.redact_host = redact_host

    def _safe(self, url):
        return safe_url(url, redact_host=self.redact_host)

    def attach(self, page):
        page.on("console", self._on_console)
        page.on("pageerror", self._on_page_error)
        page.on("requestfailed", self._on_request_failed)
        page.on("response", self._on_response)
        return self

    def _on_console(self, message):
        if message.type == "error":
            self.console_errors += 1

    def _on_page_error(self, error):
        self.page_errors += 1

    def _on_request_failed(self, request):
        self.failed_requests.append((str(getattr(request, "method", "?")), self._safe(request.url)))

    def _on_response(self, response):
        status = getattr(response, "status", 0)
        if isinstance(status, int) and status >= 400:
            self.http_errors.append((status, self._safe(response.url)))

    def summary(self):
        lines = ["console errors: %d" % self.console_errors,
                 "page errors: %d" % self.page_errors,
                 "failed requests: %d" % len(self.failed_requests)]
        for method, url in self.failed_requests[:self.MAX_ENTRIES]:
            lines.append("  %s %s (запрос не выполнен)" % (method, url))
        lines.append("HTTP >= 400: %d" % len(self.http_errors))
        for status, url in self.http_errors[:self.MAX_ENTRIES]:
            lines.append("  HTTP %s %s" % (status, url))
        return lines


def _check_task_page(page, base_url, candidate, deployed_sha):
    page.goto(base_url + "/", wait_until="domcontentloaded")
    html = page.content()
    if TASK_TEXT_MARKER not in html:
        raise AcceptanceError("страница задания не содержит текст задания")
    if deployed_sha and deployed_sha not in html:
        raise AcceptanceError("на странице нет deployed_sha из state деплоя")
    if candidate["page_password"] in html:
        raise AcceptanceError("пароль страницы найден в HTML")


def _clickhouse_count(page, password):
    """SELECT count() через браузерный fetch: basic-auth challenge уже пройден контекстом."""
    try:
        result = page.evaluate(
            """async ({user, password}) => {
                const response = await fetch('/clickhouse/?default_format=TSVRaw', {
                    method: 'POST',
                    headers: {'X-ClickHouse-User': user, 'X-ClickHouse-Key': password},
                    body: 'SELECT count() FROM larch_valley.fact_sale',
                });
                return {status: response.status, body: await response.text()};
            }""",
            {"user": CLICKHOUSE_CANDIDATE_USER, "password": password},
        )
    except Exception as error:
        raise AcceptanceError("браузерный fetch ClickHouse не выполнился: %s" % type(error).__name__) from None
    if result["status"] != 200:
        raise AcceptanceError("ClickHouse через прокси ответил HTTP %s" % result["status"])
    try:
        count = int(result["body"].strip())
    except ValueError:
        raise AcceptanceError("ClickHouse вернул не число") from None
    if count <= 0:
        raise AcceptanceError("ClickHouse вернул пустой larch_valley.fact_sale")
    return count


def _fill_login_form(page, username, password):
    """Требовать исходную форму входа Airflow и заполнить её (без submit)."""
    for selector in LOGIN_FORM_SELECTORS:
        try:
            page.wait_for_selector(selector, timeout=30000)
        except Exception:
            raise AcceptanceError("Airflow: на странице нет формы входа (%s)" % selector) from None
    page.fill(LOGIN_FORM_SELECTORS[0], username)
    page.fill(LOGIN_FORM_SELECTORS[1], password)


def _authenticated(page):
    """Признаки вошедшего пользователя: нет формы входа и есть навигация с выходом."""
    if "/login" in page.url:
        return False
    if page.locator(LOGIN_FORM_SELECTORS[1]).count():
        return False
    return page.locator(AUTHENTICATED_MARKER).count() > 0


def _airflow_login(page, base_url, username, password):
    """Вход Airflow: форма входа → submit → подтверждённый authenticated UI.

    PASS только после реального submit: исходная 404/500 или неожиданная страница — отказ, а не
    «URL без /login» (раньше любой такой URL засчитывался как выполненный вход).
    """
    response = page.goto(base_url + "/airflow/", wait_until="domcontentloaded")
    status = None if response is None else response.status
    if status != 200:
        raise AcceptanceError("Airflow: HTTP %s на /airflow/ (ожидалась форма входа)" % status)
    _fill_login_form(page, username, password)
    page.locator("form input[type=submit], form button[type=submit]").first.click()
    # Airflow UI держит фоновые запросы, поэтому networkidle ждать нельзя: опрашиваем состояние входа.
    for _ in range(60):
        if _authenticated(page):
            return
        page.wait_for_timeout(1000)
    if page.locator(LOGIN_FORM_SELECTORS[1]).count():
        raise AcceptanceError("Airflow: форма входа осталась после submit — вход не выполнен "
                              "(логин/пароль или роль)")
    raise AcceptanceError("Airflow: authenticated UI не подтверждён (нет навигации с выходом)")


def _bi(page, base_url, marker):
    page.goto(base_url + "/bi/", wait_until="domcontentloaded")
    try:
        page.wait_for_selector("[data-testid=ok], [data-testid=fail]", timeout=60000)
    except Exception:
        raise AcceptanceError("BI не показал результат SELECT 1 за 60 с") from None
    if page.locator("[data-testid=fail]").count():
        raise AcceptanceError("BI SELECT 1 не прошёл (на странице маркер fail)")
    if marker:
        if page.locator("[data-testid=starter]").count() != 1:
            raise AcceptanceError("BI не показал маркер сборки")
        # Текст маркера не печатается: это DOM страницы; сравнение — внутри процесса.
        if page.locator("[data-testid=starter]").inner_text().strip() != marker:
            raise AcceptanceError("BI показал другой маркер сборки")


def run_browser(input_dir, base_url, marker, deployed_sha, route_class=ROUTE_INTERNAL, ca_file=None,
                captured_at=None):
    # Класс маршрута проверяется до импорта playwright: отказ виден и без браузерного образа.
    route = validate_route(route_class, base_url, ca_file, deployed_sha)
    print(evidence_header(route, deployed_sha, captured_at or utc_now()))
    from playwright.sync_api import sync_playwright  # только в контейнере приёмки

    candidate = read_input(input_dir)
    values = candidate["values"]
    if route.external:
        trust_ca_in_nss(route.ca_file)  # до старта: NSS-базу Chromium читает при запуске
    events = BrowserEvents(redact_host=route.external)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            # Basic-auth — обычный challenge браузера; логин/пароль не попадают в URL.
            context = browser.new_context(
                http_credentials={"username": values["LAB_BASIC_AUTH_USER"],
                                  "password": candidate["page_password"]})
            page = context.new_page()
            events.attach(page)
            try:
                _check_task_page(page, base_url, candidate, deployed_sha)
                print("PASS: страница задания и deployed_sha")

                play_response = page.goto(base_url + "/clickhouse/play", wait_until="domcontentloaded")
                if play_response is None or play_response.status != 200:
                    raise AcceptanceError("страница /clickhouse/play не открылась")
                count = _clickhouse_count(page, values["CLICKHOUSE_CANDIDATE_PASSWORD"])
                print("PASS: /clickhouse/play открыт; ClickHouse fact_sale rows=%d" % count)

                _airflow_login(page, base_url, values["AIRFLOW_USERNAME"], values["AIRFLOW_PASSWORD"])
                print("PASS: вход Airflow (форма + authenticated UI)")

                _bi(page, base_url, marker)
                print("PASS: BI SELECT 1 и маркер %s" % (marker or "starter"))
            finally:
                for line in events.summary():  # безопасная диагностика, в том числе при падении
                    print(line)
                context.close()
        finally:
            browser.close()
    print("RESULT PASS")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Локальная приёмка runtime задания")
    commands = parser.add_subparsers(dest="command", required=True)

    prepare = commands.add_parser("prepare-input",
                                  help="собрать browser-input из state (только кандидатские реквизиты)")
    prepare.add_argument("--state", required=True, help="каталог state runtime (secret.env, page-password)")
    prepare.add_argument("--out", required=True, help="каталог browser-input вне git")

    page_check = commands.add_parser("check-page", help="доверенный HTTP-контроль страницы задания")
    page_check.add_argument("--state", required=True, help="каталог state runtime")
    page_check.add_argument("--base-url", required=True, help="origin задания на хосте")
    page_check.add_argument("--ca-file", default=None,
                            help="CA внешнего входа (PEM): проверка https по нему, без отключения TLS")

    browser = commands.add_parser("browser", help="браузерный прогон в ограниченном контейнере")
    browser.add_argument("--input", required=True, help="каталог browser-input (кандидатские реквизиты)")
    browser.add_argument("--base-url", default="http://caddy:8080",
                         help="origin задания; для контейнера в сети compose — http://caddy:8080")
    browser.add_argument("--marker", default=None, help="ожидаемый маркер BI starter/решения")
    browser.add_argument("--deployed-sha", default=None, help="deployed_sha, который должна показать страница")
    browser.add_argument("--route-class", choices=ROUTE_CLASSES, default=ROUTE_INTERNAL,
                         help="internal — origin в сети compose (по умолчанию); external — внешний "
                              "HTTPS-вход задания (требует --ca-file и --deployed-sha)")
    browser.add_argument("--ca-file", default=None,
                         help="CA внешнего входа (PEM), только с --route-class external")

    args = parser.parse_args(argv)
    try:
        if args.command == "prepare-input":
            names = prepare_input(args.state, args.out)
            print("PASS: browser-input собран (только кандидатские реквизиты: %s)" % ", ".join(names))
        elif args.command == "check-page":
            check_page(args.state, args.base_url.rstrip("/"), args.ca_file)
            print("PASS: страница задания 200 под basic-auth, текст задания, платформенных секретов нет")
        else:
            run_browser(args.input, args.base_url.rstrip("/"), args.marker, args.deployed_sha,
                        route_class=args.route_class, ca_file=args.ca_file)
    except AcceptanceError as error:
        print("FAIL: %s" % error, file=sys.stderr)
        return 1
    except Exception as error:  # текст исключения браузера может содержать данные страницы
        print("FAIL: браузерный прогон прерван: %s" % type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
