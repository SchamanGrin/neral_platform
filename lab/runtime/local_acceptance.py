#!/usr/bin/env python3
"""Локальная браузерная приёмка runtime задания (#37, блок L1/L2).

Один браузерный прогон по адресу `--base-url` (для локального compose — `http://caddy:8080`,
из контейнера в сети задания; на стенде — публичный вход):

1. страница задания под basic-auth: текст задания, `deployed_sha`; платформенных секретов нет;
2. ClickHouse через тот же origin: `SELECT count() FROM larch_valley.fact_sale` с реквизитами
   candidate в заголовках (не в URL);
3. интерактивный вход Airflow: базовая auth-проверка, затем форма `/airflow/login` и завершение
   входа (URL больше не содержит `/login`);
4. BI starter/решение: `SELECT 1` и ожидаемый маркер сборки; ошибка fetch (как TypeError прошлого
   прогона) — отказ, а не «маркер отрисовался».

Basic-auth проходит обычный challenge браузера (`http_credentials` контекста), пароль не
подставляется в URL. Секреты читаются из state только для заголовков/форм; в stdout и сообщения
об ошибке значения не попадают. Сеть/консоль печатаются как URL и текст ошибки без заголовков.

Запуск — в ограниченном одноразовом контейнере (рецепт lab/runtime/local-run.md), не на хосте:
`python3 local_acceptance.py --state /state --base-url http://caddy:8080 --marker <маркер>`.
"""

import argparse
import os
import stat
import sys
from pathlib import Path

PLATFORM_SECRET_KEYS = (
    "CLICKHOUSE_LOADER_PASSWORD",
    "POSTGRES_PASSWORD",
    "AIRFLOW_FERNET_KEY",
    "AIRFLOW_WEBSERVER_SECRET_KEY",
    "LAB_BASIC_AUTH_HASH",
)
CANDIDATE_USER = "candidate"


class AcceptanceError(Exception):
    """Отказ локальной приёмки; текст безопасен для печати (без значений секретов)."""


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


def read_secret(path, key):
    """Значение из allowlist state; отсутствие — отказ без печати значения."""
    values = parse_dotenv(path)
    if not values.get(key):
        raise AcceptanceError("в state нет обязательного поля %s" % key)
    return values[key]


def read_page_password(state_dir):
    path = Path(state_dir) / "page-password"
    try:
        info = path.lstat()
    except OSError:
        raise AcceptanceError("нет state/page-password") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise AcceptanceError("state/page-password должен быть обычным файлом 0600")
    return path.read_text(encoding="utf-8").strip()


def assert_no_platform_secrets(page_html, secret_env):
    """На странице задания не должно быть платформенных секретов (значения не печатаются)."""
    for key in PLATFORM_SECRET_KEYS:
        value = secret_env.get(key)
        if value and value in page_html:
            raise AcceptanceError("на странице задания найден платформенный секрет: %s" % key)


def _collect_events(page):
    errors, requests = [], []
    page.on("console", lambda message: message.type == "error" and errors.append(message.text))
    page.on("pageerror", lambda error: errors.append(type(error).__name__))
    page.on("request", lambda request: requests.append(request.url))
    return errors, requests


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
            {"user": CANDIDATE_USER, "password": password},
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


def _airflow_login(page, base_url, username, password):
    page.goto(base_url + "/airflow/", wait_until="domcontentloaded")
    if "/login" in page.url:
        page.fill("input#username", username)
        page.fill("input#password", password)
        page.locator("input[type=submit], button[type=submit]").first.click()
        # Airflow UI держит фоновые запросы, поэтому networkidle ждать нельзя: ждём уход с /login.
        for _ in range(60):
            if "/login" not in page.url:
                break
            page.wait_for_timeout(1000)
    if "/login" in page.url:
        raise AcceptanceError("интерактивный вход Airflow не завершился")


def _bi(page, base_url, marker):
    page.goto(base_url + "/bi/", wait_until="domcontentloaded")
    try:
        page.wait_for_selector("[data-testid=ok], [data-testid=fail]", timeout=60000)
    except Exception:
        raise AcceptanceError("BI не показал результат SELECT 1 за 60 с") from None
    if page.locator("[data-testid=fail]").count():
        raise AcceptanceError("BI SELECT 1 не прошёл: %s" % page.locator("[data-testid=fail]").inner_text())
    if marker:
        if page.locator("[data-testid=starter]").count() != 1:
            raise AcceptanceError("BI не показал маркер сборки")
        actual = page.locator("[data-testid=starter]").inner_text()
        if actual.strip() != marker:
            raise AcceptanceError("BI показал другой маркер сборки")


def run(state_dir, base_url, marker, deployed_sha):
    from playwright.sync_api import sync_playwright  # только в контейнере приёмки

    state = Path(state_dir)
    secret_env = parse_dotenv(state / "secret.env")
    page_password = read_page_password(state)
    basic_user = secret_env.get("LAB_BASIC_AUTH_USER") or "candidate"
    airflow_user = read_secret(state / "secret.env", "AIRFLOW_USERNAME")
    airflow_password = read_secret(state / "secret.env", "AIRFLOW_PASSWORD")
    candidate_password = read_secret(state / "secret.env", "CLICKHOUSE_CANDIDATE_PASSWORD")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        # Basic-auth — обычный challenge браузера; логин/пароль не попадают в URL.
        context = browser.new_context(http_credentials={"username": basic_user, "password": page_password})
        page = context.new_page()
        errors, requests = _collect_events(page)

        page.goto(base_url + "/", wait_until="domcontentloaded")
        html = page.content()
        assert_no_platform_secrets(html, secret_env)
        if "маркетинговые источники" not in html:
            raise AcceptanceError("страница задания не содержит текст задания")
        if deployed_sha and deployed_sha not in html:
            raise AcceptanceError("на странице нет deployed_sha из state деплоя")
        if page_password in html:
            raise AcceptanceError("пароль страницы найден в HTML")
        print("PASS: страница задания, deployed_sha и отсутствие платформенных секретов")

        play_response = page.goto(base_url + "/clickhouse/play", wait_until="domcontentloaded")
        if play_response is None or play_response.status != 200:
            raise AcceptanceError("страница /clickhouse/play не открылась")
        count = _clickhouse_count(page, candidate_password)
        print("PASS: /clickhouse/play открыт; ClickHouse fact_sale rows=%d" % count)

        _airflow_login(page, base_url, airflow_user, airflow_password)
        print("PASS: интерактивный вход Airflow")

        _bi(page, base_url, marker)
        print("PASS: BI SELECT 1 и маркер %s" % (marker or "starter"))

        if errors:
            print("console errors: %d" % len(errors))
            for message in errors[:5]:
                print("  %s" % message)
        else:
            print("console errors: 0")
        print("network requests: %d (URL без заголовков)" % len(requests))
        context.close()
        browser.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Локальная браузерная приёмка runtime задания")
    parser.add_argument("--state", required=True, help="каталог state runtime (secret.env, page-password)")
    parser.add_argument("--base-url", default="http://caddy:8080",
                        help="origin задания; для контейнера в сети compose — http://caddy:8080")
    parser.add_argument("--marker", default=None, help="ожидаемый маркер BI starter/решения")
    parser.add_argument("--deployed-sha", default=None, help="deployed_sha, который должна показать страница")
    args = parser.parse_args(argv)
    try:
        run(args.state, args.base_url.rstrip("/"), args.marker, args.deployed_sha)
    except AcceptanceError as error:
        print("FAIL: %s" % error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
