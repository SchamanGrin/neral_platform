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
"""

import argparse
import base64
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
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


def fetch_page(base_url, user, password, timeout=30):
    """HTTP GET страницы задания с basic-auth: (статус, HTML). Пароль — в заголовке, не в argv."""
    token = base64.b64encode(("%s:%s" % (user, password)).encode("utf-8")).decode("ascii")
    request = urllib.request.Request(base_url.rstrip("/") + "/",
                                     headers={"Authorization": "Basic " + token})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        return error.code, ""  # тело ошибки не читаем: печатать его нечего
    except urllib.error.URLError as error:
        raise AcceptanceError("страница задания недоступна: %s" % error.reason) from None


def check_page(state_dir, base_url):
    """Доверенный контроль страницы задания: 200 с basic-auth, текст задания, нет платформенных секретов.

    Выполняется на хосте, а не в браузерном контейнере: у контейнера платформенных секретов нет
    (см. `prepare_input`), поэтому проверку утечки делает сторона, которая не рендерит страницу.
    """
    values = parse_dotenv(Path(state_dir) / "secret.env")
    user = values.get("LAB_BASIC_AUTH_USER") or "candidate"
    status, html = fetch_page(base_url, user, read_page_password(state_dir))
    if status != 200:
        raise AcceptanceError("страница задания с basic-auth: HTTP %s (ожидался 200; до render-page — 404)"
                              % status)
    assert_no_platform_secrets(html, values)
    if TASK_TEXT_MARKER not in html:
        raise AcceptanceError("на странице задания нет текста задания")
    return status


def safe_url(url):
    """URL для печати: только схема/хост/порт и фиксированный класс маршрута.

    Query, fragment, userinfo и сам путь не печатаются: путь в запросе страницы контролируется
    страницей и может содержать секрет, поэтому из пути остаётся только известный префикс
    `SAFE_ROUTE_PREFIXES`; остальное сворачивается в «иной маршрут».
    """
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "<URL не разобран>"
    if not parts.scheme or not parts.hostname:
        return "<URL не разобран>"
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

    def __init__(self):
        self.console_errors = 0
        self.page_errors = 0
        self.failed_requests = []
        self.http_errors = []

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
        self.failed_requests.append((str(getattr(request, "method", "?")), safe_url(request.url)))

    def _on_response(self, response):
        status = getattr(response, "status", 0)
        if isinstance(status, int) and status >= 400:
            self.http_errors.append((status, safe_url(response.url)))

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


def run_browser(input_dir, base_url, marker, deployed_sha):
    from playwright.sync_api import sync_playwright  # только в контейнере приёмки

    candidate = read_input(input_dir)
    values = candidate["values"]
    events = BrowserEvents()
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

    browser = commands.add_parser("browser", help="браузерный прогон в ограниченном контейнере")
    browser.add_argument("--input", required=True, help="каталог browser-input (кандидатские реквизиты)")
    browser.add_argument("--base-url", default="http://caddy:8080",
                         help="origin задания; для контейнера в сети compose — http://caddy:8080")
    browser.add_argument("--marker", default=None, help="ожидаемый маркер BI starter/решения")
    browser.add_argument("--deployed-sha", default=None, help="deployed_sha, который должна показать страница")

    args = parser.parse_args(argv)
    try:
        if args.command == "prepare-input":
            names = prepare_input(args.state, args.out)
            print("PASS: browser-input собран (только кандидатские реквизиты: %s)" % ", ".join(names))
        elif args.command == "check-page":
            check_page(args.state, args.base_url.rstrip("/"))
            print("PASS: страница задания 200 под basic-auth, текст задания, платформенных секретов нет")
        else:
            run_browser(args.input, args.base_url.rstrip("/"), args.marker, args.deployed_sha)
    except AcceptanceError as error:
        print("FAIL: %s" % error, file=sys.stderr)
        return 1
    except Exception as error:  # текст исключения браузера может содержать данные страницы
        print("FAIL: браузерный прогон прерван: %s" % type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
