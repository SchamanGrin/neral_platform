"""Интеграционная проверка платформенного runtime BI Lab на временной ВМ стенда A2 (B2, neral_platform#9).

Проверяется техническая работоспособность среды — без эталона и предметных чисел: фиксированный raw
читается, произвольный безопасный SQL выполняется, результат работы сохраняется в рабочей таблице,
перезапуск и повторный `up` его сохраняют, явный `reset-raw --yes` восстанавливает raw и не трогает
рабочую таблицу, без `--yes` — только предупреждение, предлагаемые инструменты (dbt, Airflow за
basic-auth Caddy) доступны, BI (FastAPI + React/TS) за префиксом /bi/ отвечает нейтральным техническим
примером и переживает restart, секреты не попадают в вывод команд. Один последовательный сценарий
(состояние — стек), поэтому один тест со шагами. Запуск — только на ВМ стенда через
`stand.sh run/test --task b2-runtime --repo lab=<ветка>` (маркер cloud): локально Docker запрещён.
Пути: `LAB_REPO` (рецепт `lab.sh` стенда, `test_env_vars`; по умолчанию `<e2e>/../lab`). Состояние — во
временном каталоге теста; после теста стек уничтожается (`destroy --yes`). Отказ cleanup виден как
отдельная ошибка и НЕ маскирует исходную ошибку теста; при любом исходе ДО destroy в журнал собирается
диагностика сервисов (`compose ps -a` с exit-кодами, хвост логов, для clickhouse — нужные поля состояния
контейнера и файловый `clickhouse-server.err.log`; секреты замаскированы), затем state и
журнал сохраняются в `B2_KEEP_DIR` (по умолчанию `/tmp/b2-runtime-keep-<ts>`) для разбора — в журнале
секретов нет.
Нет Docker на машине — ошибка (не skip): проверка не считается пройденной.
"""

import base64
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# фикстура решения шага 7c лежит рядом: обычный sibling-модуль при --import-mode=importlib сам по себе
# не импортируется (каталог теста не в sys.path) — добавляем его явно, как в других e2e-тестах
sys.path.insert(0, str(Path(__file__).resolve().parent))
from solution_fixture import write_solution_api  # noqa: E402

pytestmark = pytest.mark.cloud

E2E = Path(os.environ.get("E2E_REPO", Path(__file__).resolve().parents[3]))
LAB = Path(os.environ.get("LAB_REPO", E2E.parent / "lab"))
RUNTIME = LAB / "runtime"
RAW_TABLES = ("raw_customer", "raw_product", "raw_order", "raw_order_item", "raw_payment", "raw_refund", "raw_ad_spend")
# технический пример: рабочая таблица — в отдельной базе, без бизнес-расчёта
WORK_DB, WORK_TABLE = "work", "tech_check"
# причина падения ClickHouse пишется только в файловый error log контейнера (`compose logs` его не отдаёт)
CH_ERR_LOG = "/var/log/clickhouse-server/clickhouse-server.err.log"
# состояние контейнера ClickHouse: только нужные поля Status/ExitCode/OOMKilled/Error из `.State` и
# RestartCount из корня ContainerJSON (поля `.State.RestartCount` не существует — такой шаблон docker
# inspect --format завершает ошибкой и ExitCode/OOMKilled тоже не отдаёт). Без env и полного inspect.
CH_INSPECT_FORMAT = ("status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} "
                     "restarts={{.RestartCount}} error={{.State.Error}}")


class Runtime:
    """Обёртка lab.sh: команды с временным state; вывод команд пишется в журнал (без секретов)."""

    def __init__(self, state: Path, log: Path):
        self.state, self.log = state, log
        self.env: dict = {}
        self.page_password = ""
        self.secrets: list[str] = []

    def run(self, *args, check=True, timeout=900):
        p = subprocess.run(["bash", str(RUNTIME / "lab.sh"), *args], env={**os.environ, "LAB_STATE": str(self.state)},
                           capture_output=True, text=True, timeout=timeout)
        with self.log.open("a", encoding="utf-8") as f:
            f.write(f"$ lab.sh {' '.join(args)}\n{p.stdout}{p.stderr}\n")
        if check:
            assert p.returncode == 0, f"lab.sh {args}: код {p.returncode}\n{p.stdout}\n{p.stderr}"
        return p

    def read_env(self):
        env = {}
        for name in ("base.env", "secret.env"):
            for l in (self.state / name).read_text().splitlines():
                if not l or l.startswith("#") or "=" not in l:
                    continue
                k, v = l.split("=", 1)
                # lab.sh init хранит секреты в single quotes (dotenv literal) — кавычки снимаем
                env[k] = v[1:-1] if len(v) >= 2 and v[0] == v[-1] == "'" else v
        self.page_password = (self.state / "page-password").read_text().strip()
        # все значения секретов, включая bcrypt-хеш (с '$') — ни одно не должно появиться в выводе команд
        self.secrets = [v for k, v in env.items() if v and not k.endswith(("_IMAGE", "USERNAME", "AUTH_USER", "ROLE"))]
        self.secrets.append(self.page_password)
        self.env = env
        return env

    def table_exists(self, db: str, table: str) -> bool:
        """Наличие таблицы через system.tables (не SELECT из несуществующей таблицы).

        Запрос метаданных идёт БЕЗ заголовка X-ClickHouse-Database: до `reset-raw` базы retail ещё нет, и
        запрос с этим заголовком получал 404 UNKNOWN_DATABASE вместо ответа на вопрос «таблицы нет»
        (живой прогон B2 на A2, круг 3)."""
        rc, body = self.ch_http(f"SELECT count() FROM system.tables WHERE database = '{db}' AND name = '{table}'",
                                database=None)
        assert rc == 200, f"system.tables: HTTP {rc}\n{body}"
        return json.loads(body)["data"][0][0] == 1

    def _basic(self):
        return "Basic " + base64.b64encode(f"{self.env['LAB_BASIC_AUTH_USER']}:{self.page_password}".encode()).decode()

    def ch_http(self, sql: str, fmt: str = "JSONCompact", database: str | None = "retail"):
        """ClickHouse HTTP так, как его видит кандидат: через Caddy (:8080) с basic-auth и реквизитами
        из secret.env. Ошибка HTTP возвращается (код, тело), не бросается — тело нужно в(assert).
        `database=None` — запрос без X-ClickHouse-Database (до `reset-raw` базы retail ещё нет)."""
        headers = {"Authorization": self._basic(), "X-ClickHouse-User": "candidate",
                   "X-ClickHouse-Key": self.env["CLICKHOUSE_CANDIDATE_PASSWORD"]}
        if database:
            headers["X-ClickHouse-Database"] = database
        req = urllib.request.Request(
            f"http://127.0.0.1:8080/clickhouse/?default_format={fmt}", data=sql.encode(), method="POST",
            headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def scalar(self, sql: str):
        rc, body = self.ch_http(sql)
        assert rc == 200, f"{sql}: HTTP {rc}\n{body}"
        return _scalar_value(json.loads(body)["data"][0][0])


def _scalar_value(value):
    """Значение из JSONCompact в тип для сверки: ClickHouse отдаёт 64-битные целые (count() — UInt64)
    строкой (output_format_json_quote_64bit_integers=1 по умолчанию) — живой run6 на A2: raw загружен,
    а сверка падала `'3000' == 3000`. Числовые строки приводим к int, остальное (NULL и т. п.) — как есть."""
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


# dbt 1.8 печатает статусы с ANSI-цветами и текстом, а не голым `[OK]`: живой run6 на A2 дал
# `Connection test: [\x1b[32mOK connection ok\x1b[0m]` и `Required dependencies: - git [OK found]`
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# маркер именно проверки подключения (произвольного `OK` в выводе мало — `[OK found]` есть и у зависимостей)
DBT_CONNECTION_OK_RE = re.compile(r"Connection test:\s*\[\s*OK\b", re.I)
DBT_FAILURE_RE = re.compile(r"\b(ERROR|FAIL|FAILED|FAILURE|Missing)\b", re.I)


def _dbt_connection_ok(out: str) -> bool:
    """`dbt debug` подключился к ClickHouse по профилю платформы.

    Код команды проверяет `rt.run`; здесь — текст: после снятия ANSI нужен маркер
    `Connection test: [OK …]` и отсутствие ошибок/провалов в остальных проверках."""
    text = ANSI_RE.sub("", out or "")
    return bool(DBT_CONNECTION_OK_RE.search(text)) and not DBT_FAILURE_RE.search(text)


def _http(url: str, headers: dict | None = None):
    code, _, body = _http_full(url, headers)
    return code, body


def _http_full(url: str, headers: dict | None = None):
    """GET → (status, заголовки в нижнем регистре, тело). Content-Type нужен для проверки JS assets:
    StaticFiles отдаёт его по расширению в том же ответе, отдельный HEAD не требуется."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=60) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


# Пути, на которых Caddy публикует Airflow: :8080 — по префиксу /airflow (handle_path снимает префикс),
# :8081 — тот же webserver от корня (технический резерв). На :8081 /airflow/... маршрута Airflow нет.
AIRFLOW_PROBE = (("http://127.0.0.1:8080", ("/airflow/login", "/airflow/login/")),
                 ("http://127.0.0.1:8081", ("/login", "/login/", "/airflow/login")))
# запросы к самому webserver изнутри контейнера: мимо Caddy, поэтому видно, что он отвечает на /login
_UPSTREAM_PROBE = """import urllib.error, urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


opener = urllib.request.build_opener(_NoRedirect)
for path in ("", "/login", "/login/", "/health"):
    try:
        with opener.open("http://127.0.0.1:8080" + path, timeout=30) as r:
            print(path or "/", r.status, r.headers.get("Location"))
    except urllib.error.HTTPError as e:
        print(path or "/", e.code, e.headers.get("Location") if e.headers else "")
    except Exception as e:  # noqa: BLE001 — проба печатает отказ, а не падает
        print(path or "/", type(e).__name__, e)
"""


def _http_no_redirect(url: str, headers: dict | None = None):
    """GET БЕЗ следования редиректам → (код, Location, тело).

    `_http` следует редиректам, поэтому показывает итог цепочки, а не первый ответ: при переносе префикса
    (`handle_path /airflow/*`) редирект Airflow на путь без префикса уводит клиента на другой маршрут
    Caddy, и 404 конца цепочки ничего не говорит о причине."""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None  # 3xx → HTTPError: виден первый код и Location

    try:
        with urllib.request.build_opener(_NoRedirect).open(
                urllib.request.Request(url, headers=headers or {}), timeout=60) as r:
            return r.status, r.headers.get("Location", ""), r.read()
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get("Location", "") if e.headers else ""), e.read()


def _first_line(body: bytes, limit: int = 160) -> str:
    text = body.decode("utf-8", "replace").strip()
    return text.splitlines()[0][:limit] if text else ""


def _probe_airflow(rt: "Runtime"):
    """Пробы Airflow (первый ответ через Caddy, base_url, ответы webserver изнутри) — печатаются в stdout.

    Различают три варианта отказа: 404 отдаёт сам Airflow (путь ему не подходит), редирект Airflow уводит на
    путь без префикса /airflow и его ловит корневой handle Caddy, или запрос до Airflow не доходит. Значения
    секретов не печатаются: basic-auth уходит заголовком, текст проходит `_diag_emit`."""
    auth = {"Authorization": rt._basic()}
    lines = ["$ probe airflow: первый ответ без следования редиректам (basic-auth)"]
    for base, paths in AIRFLOW_PROBE:
        for path in paths:
            code, loc, body = _http_no_redirect(base + path, auth)
            lines.append(f"  {base}{path}: {code} Location={loc!r} тело={_first_line(body)!r}")
    base = _compose_diag_base(rt)
    for label, args in (("base_url", ("exec", "-T", "airflow-webserver", "airflow", "config", "get-value",
                                      "webserver", "base_url")),
                        ("upstream", ("exec", "-T", "airflow-webserver", "python3", "-c", _UPSTREAM_PROBE))):
        p = subprocess.run([*base, *args], capture_output=True, text=True, timeout=120)
        lines.append(f"$ probe airflow {label}: код {p.returncode}\n{p.stdout}{p.stderr}")
    _diag_emit(rt, "\n".join(lines) + "\n")


def _check_airflow_login(rt: "Runtime", base: str):
    """Страница входа Airflow по публичному адресу `base`/airflow/login — реальный UI, не 200 любой страницы.

    run6 на A2 получил 404 именно здесь: при base_url без пути Airflow отвечал `308 Location:
    http://127.0.0.1:8080/login/` (без префикса), клиент уходил на /login/ корня Caddy и получал 404
    страницы задания. Контракт (run7): редирект остаётся внутри /airflow, вход отдаётся 200 с формой
    Airflow, а static-assets страницы входа — по тому же префиксу (иначе вход 200, а UI нерабочий)."""
    auth = {"Authorization": rt._basic()}
    url = f"{base}/airflow/login"
    code, loc, _ = _http_no_redirect(url, auth)
    if code in (301, 302, 303, 307, 308):
        if not ("/airflow/" in loc or not loc.startswith("/")):
            _probe_airflow(rt)
            raise AssertionError(f"{url}: {code} уводит за пределы префикса /airflow: Location={loc!r}")
    code, _, body = _http_full(url, auth)
    assert code == 200, f"{url}: HTTP {code} (итог цепочки редиректов, first Response={loc!r})"
    page = body.decode("utf-8", "replace")
    assert 'name="username"' in page and 'name="password"' in page, \
        f"{base}: по /airflow/login отдана не форма входа Airflow:\n{page[:400]}"
    assert re.search(r"(?i)airflow", page), f"{base}: на странице входа нет Airflow"
    assets = sorted(set(re.findall(r'(?:src|href)="(/airflow/static/[^"]+)"', page)))
    assert assets, f"{base}: страница входа не ссылается на /airflow/static/* (UI за префиксом нерабочий?)"
    for asset in assets[:3]:  # несколько первых: префикс доходит до static раздачи
        acode, _ = _http(f"{base}{asset}", auth)
        assert acode == 200, f"{base}{asset}: HTTP {acode}"


def test_runtime_scenario_on_vm():
    # нет Docker — ошибка, а не skip: пропуск нельзя принять за пройденную проверку
    assert shutil.which("docker"), "нет docker: интеграционная проверка выполняется только на ВМ стенда (stand.sh)"
    assert (RUNTIME / "lab.sh").exists(), f"нет {RUNTIME / 'lab.sh'}: LAB_REPO={LAB}"
    tmp = Path(tempfile.mkdtemp(prefix="b2-runtime-"))
    rt = Runtime(tmp / "state", tmp / "lab.log")
    try:
        _scenario(rt, tmp)
    finally:
        # cleanup НЕ маскирует исходную ошибку: отказ destroy добавляется отдельной ошибкой (pytest
        # покажет обе), state и журнал сохраняются для разбора — в журнале секретов нет.
        # Порядок обязателен (дефект run2 на A2: move → FileNotFoundError, destroy не выполнен): сначала
        # диагностика упавших контейнеров и destroy ПО СТАРЫМ путям state, затем перенос каталога в keep.
        _cleanup(rt, tmp)


def _cleanup(rt: "Runtime", tmp: Path):
    keep = Path(os.environ.get("B2_KEEP_DIR", f"/tmp/b2-runtime-keep-{int(time.time())}"))
    if not (rt.state / "secret.env").exists():  # init не дошёл — стек не поднимался, destroy не нужен
        shutil.move(str(tmp), str(keep))
        print(f"\n[b2-runtime] state и журнал сохранены: {keep}", flush=True)
        return
    try:
        _diagnose_services(rt)
    finally:
        try:
            p = rt.run("destroy", "--yes", check=False)
            if p.returncode != 0:
                raise AssertionError(f"cleanup: destroy вернул {p.returncode}\n{p.stdout}\n{p.stderr}")
        finally:
            shutil.move(str(tmp), str(keep))
            print(f"\n[b2-runtime] state и журнал сохранены: {keep}", flush=True)


def _compose_diag_base(rt: "Runtime") -> list[str]:
    """Тот же compose project/env, что и у `lab.sh`: ID контейнера берётся только из него, чужое не ищем."""
    return ["docker", "compose", "--project-directory", str(RUNTIME), "--env-file", str(rt.state / "base.env"),
            "--env-file", str(rt.state / "secret.env"), "-f", str(RUNTIME / "compose.yml")]


def _diag_emit(rt: "Runtime", text: str):
    """Замаскированный по фактическим значениям секретов state текст → журнал теста И stdout теста."""
    for s_ in rt.secrets:
        text = text.replace(s_, "***")
    with rt.log.open("a", encoding="utf-8") as f:
        f.write(text)
    print(text, end="" if text.endswith("\n") else "\n", flush=True)


def _tail_text(path: Path, limit: int) -> str:
    """Хвост файла как текст: содержимое лога — недоверенные данные (только чтение и вывод, без исполнения
    и распаковки), объём ограничен `limit` байт."""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - limit))
        data = f.read(limit)
    return data.decode("utf-8", "replace")


def _diagnose_clickhouse(rt: "Runtime"):
    """Состояние контейнера ClickHouse и его файловый error log ДО destroy.

    run4 на A2: `compose ps -a` показал clickhouse `restarting`, а `compose logs` — только цикл entrypoint
    (`Skipping initialization` → `Merging configuration file` → `Logging errors to /var/log/clickhouse-server/
    clickhouse-server.err.log`): причина падения пишется в файл внутри контейнера, который `compose logs`
    не отдаёт. Поэтому дополнительно запрашиваются только нужные поля (`docker inspect --format`:
    `.State` Status/ExitCode/OOMKilled/Error и RestartCount верхнего уровня — без env и полного inspect)
    и сам файл через `docker cp` (работает и для остановленного/restarting контейнера, без exec и без
    живого сервера). ID ищется через `compose ps --all -q clickhouse`: без `--all` compose ps не показывает
    остановленный контейнер (exited/OOM) — именно его и надо диагностировать. Файл читается как
    недоверенный текст в ограниченном хвосте, маскируется и удаляется вместе с временным каталогом 0700;
    в собираемые артефакты (журнал/stdout) попадает только замаскированный текст. Каждый шаг отказан
    отдельно и явно, ни один отказ не прерывает адресную очистку."""
    cid = ""
    try:
        p = subprocess.run([*_compose_diag_base(rt), "ps", "--all", "-q", "clickhouse"], capture_output=True,
                           text=True, timeout=60)
        cid = next((l.strip() for l in p.stdout.splitlines() if l.strip()), "")
        _diag_emit(rt, f"$ diagnose compose ps --all -q clickhouse: код {p.returncode}\n"
                   + (f"контейнер {cid[:12]}\n" if cid else ""))
    except Exception as e:  # noqa: BLE001 — диагностика не должна прервать cleanup
        _diag_emit(rt, f"$ diagnose compose ps --all -q clickhouse: исключение {type(e).__name__}\n")
    if not cid:
        _diag_emit(rt, "$ diagnose clickhouse: контейнер не найден — файловый error log и состояние недоступны\n")
        return
    try:
        p = subprocess.run(["docker", "inspect", "--format", CH_INSPECT_FORMAT, cid], capture_output=True,
                           text=True, timeout=60)
        _diag_emit(rt, f"$ diagnose docker inspect clickhouse: код {p.returncode}\n{p.stdout}{p.stderr}")
    except Exception as e:  # noqa: BLE001
        _diag_emit(rt, f"$ diagnose docker inspect clickhouse: исключение {type(e).__name__}\n")
    tmp = Path(tempfile.mkdtemp(prefix="b2-ch-errlog-"))  # 0700; удаляется после чтения
    try:
        dest = tmp / "clickhouse-server.err.log"
        try:
            p = subprocess.run(["docker", "cp", f"{cid}:{CH_ERR_LOG}", str(dest)], capture_output=True, text=True,
                               timeout=120)
            _diag_emit(rt, f"$ diagnose docker cp clickhouse-server.err.log: код {p.returncode}\n{p.stdout}{p.stderr}")
        except Exception as e:  # noqa: BLE001
            p = None
            _diag_emit(rt, f"$ diagnose docker cp clickhouse-server.err.log: исключение {type(e).__name__}\n")
        if p is not None and p.returncode == 0 and dest.is_file():
            dest.chmod(0o600)
            body = _tail_text(dest, 20000)
            _diag_emit(rt, f"$ diagnose clickhouse-server.err.log (хвост, {len(body)} символов):\n{body}\n")
        else:
            _diag_emit(rt, f"$ diagnose clickhouse-server.err.log: не получен ({CH_ERR_LOG})\n")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _diagnose_services(rt: "Runtime"):
    """Диагностика ДО destroy по state, который ещё на месте: `compose ps -a` (с exit-кодами одноразовых
    контейнеров), хвост логов сервисов — тем же compose-вызовом, что и шаг 7 (exec env) — и файловый error
    log ClickHouse с нужными полями его состояния (`_diagnose_clickhouse`); каждое значение секретов из state
    заменяется на *** (в журнале секретов нет — проверяет шаг 8).
    Без этого run2 на A2 показал только `airflow-init exit 1` от `up` без причины, а run4 — только
    ClickHouse `restarting` в цикле перезапуска без причины (она в файловом логе контейнера).

    Текст пишется в журнал теста И печатается в stdout теста: журнал лежит во временном каталоге на
    удаляемой ВМ (B2_KEEP_DIR stand не собирает), а stdout набора pytest попадает в штатно собираемый
    `out/<набор>.log` (remote.sh `tee`), для упавшего теста — и в junit/отчёт pytest. Печатается только
    замаскированный текст: raw state/secret.env никогда не собираются. Ошибка диагностики не глушится
    (в текст с кодом/исключением) и не прерывает cleanup."""
    if not rt.secrets:  # сценарий упал до read_env — маскировать всё равно нужно, файлы state ещё на месте
        rt.read_env()
    base = _compose_diag_base(rt)
    for args in (("ps", "-a", "--format", "table {{.Service}}\t{{.State}}\t{{.Health}}\t{{.ExitCode}}"),
                 ("logs", "--no-color", "--tail", "60", "airflow-init", "airflow-webserver", "airflow-scheduler",
                  "clickhouse", "postgres", "bi", "caddy")):
        try:
            p = subprocess.run([*base, *args], capture_output=True, text=True, timeout=120)
            text = f"$ diagnose compose {args[0]}: код {p.returncode}\n{p.stdout}{p.stderr}"
        except Exception as e:  # noqa: BLE001 — диагностика не должна прервать cleanup
            text = f"$ diagnose compose {args[0]}: исключение {type(e).__name__}\n"
        _diag_emit(rt, text)  # только замаскированный текст — уходит в собираемый out/<набор>.log
    try:
        _diagnose_clickhouse(rt)
    except Exception as e:  # noqa: BLE001 — даже неожиданный сбой диагностики не прерывает destroy
        _diag_emit(rt, f"$ diagnose clickhouse: исключение {type(e).__name__}\n")


def _scenario(rt: "Runtime", tmp: Path):
    # 1. init → start → health: state вне git (0600), датасет seed 42, сервисы работают
    rt.run("init")
    rt.read_env()
    for f in ("base.env", "secret.env", "page-password", "lab.log"):
        assert (rt.state / f).stat().st_mode & 0o777 == 0o600, f"{f}: права {(rt.state / f).stat().st_mode & 0o777:o}"
    assert (rt.state.stat().st_mode & 0o777) == 0o700
    manifest = json.loads((rt.state / "dataset" / "manifest.json").read_text())
    assert manifest["seed"] == 42
    rt.run("start")
    rt.run("health")
    status = rt.run("status").stdout
    for svc in ("clickhouse", "postgres", "airflow-webserver", "airflow-scheduler", "bi", "caddy"):
        assert re.search(rf"\b{svc}\b", status), f"{svc} нет в status:\n{status}"
    # 2. фиксированный raw: до загрузки raw-таблиц нет (system.tables, не SELECT из несуществующей
    #    таблицы), после reset-raw --yes — счётчики по manifest, читается кандидатом
    for t in RAW_TABLES:
        assert not rt.table_exists("retail", t), f"до загрузки {t} уже существует"
    rt.run("reset-raw", "--yes")
    for t in RAW_TABLES:
        assert rt.scalar(f"SELECT count() FROM retail.{t}") == manifest["tables"][t]["rows"], t
    # 3. произвольный безопасный SQL и сохранение результата в рабочей таблице (отдельная база)
    assert rt.scalar("SELECT 1 + 1") == 2
    for stmt in (f"CREATE DATABASE IF NOT EXISTS {WORK_DB}",
                 f"CREATE TABLE IF NOT EXISTS {WORK_DB}.{WORK_TABLE} (n UInt8) ENGINE = MergeTree ORDER BY n",
                 f"INSERT INTO {WORK_DB}.{WORK_TABLE} SELECT number FROM numbers(5)"):
        rc, body = rt.ch_http(stmt)
        assert rc == 200, f"{stmt}: HTTP {rc}\n{body}"
    assert rt.scalar(f"SELECT count() FROM {WORK_DB}.{WORK_TABLE}") == 5
    # 4. restart и повторный up сохраняют данные
    rt.run("restart")
    rt.run("health")
    rt.run("start")
    assert rt.scalar(f"SELECT count() FROM {WORK_DB}.{WORK_TABLE}") == 5
    assert rt.scalar("SELECT count() FROM retail.raw_order") == manifest["tables"]["raw_order"]["rows"]
    # 5. порча raw кандидатом; reset-raw без --yes — только предупреждение, raw не тронут
    rc, body = rt.ch_http("INSERT INTO retail.raw_order SELECT * FROM retail.raw_order LIMIT 1")
    assert rc == 200, body
    broken = rt.scalar("SELECT count() FROM retail.raw_order")
    assert broken == manifest["tables"]["raw_order"]["rows"] + 1
    p = rt.run("reset-raw", check=False)
    assert p.returncode == 2 and "ВНИМАНИЕ" in p.stdout and "--yes" in p.stdout, p.stdout
    assert rt.scalar("SELECT count() FROM retail.raw_order") == broken, "без --yes raw изменён"
    # с --yes: raw восстановлен, рабочая таблица сохранена
    rt.run("reset-raw", "--yes")
    assert rt.scalar("SELECT count() FROM retail.raw_order") == manifest["tables"]["raw_order"]["rows"]
    assert rt.scalar(f"SELECT count() FROM {WORK_DB}.{WORK_TABLE}") == 5, "рабочая таблица потеряна"
    # 6. предлагаемые инструменты: dbt подключается по профилю платформы; Airflow за basic-auth
    p = rt.run("dbt", "debug")
    assert _dbt_connection_ok(p.stdout), p.stdout
    # Airflow: UI по одному адресу на обоих портах Caddy — /airflow/... (префикс входит в base_url Airflow,
    # run7); без basic-auth — 401, с ним — реальная страница входа и её assets
    for base in ("http://127.0.0.1:8080", "http://127.0.0.1:8081"):
        code, _ = _http(f"{base}/airflow/login")
        assert code == 401, f"{base}: Airflow без basic-auth: HTTP {code}"
        _check_airflow_login(rt, base)
    code, _ = _http("http://127.0.0.1:8080/")
    assert code == 401, f"корень Caddy без basic-auth: HTTP {code}"
    code, _ = _http("http://127.0.0.1:8080/", {"Authorization": rt._basic()})
    assert code == 404, f"страница задания (C1) ещё нет — ожидался 404, got {code}"
    # 7. разделение секретов: контейнер, исполняющий код решения (scheduler), не видит платформенных
    #    реквизитов — только пароль candidate; Airflow — свои DB credentials (named limitation)
    inspect = subprocess.run(["docker", "compose", "--project-directory", str(RUNTIME), "--env-file", str(rt.state / "base.env"),
                              "--env-file", str(rt.state / "secret.env"), "-f", str(RUNTIME / "compose.yml"),
                              "exec", "-T", "airflow-scheduler", "env"], capture_output=True, text=True, timeout=60)
    assert inspect.returncode == 0, inspect.stderr
    for key in ("CLICKHOUSE_LOADER_PASSWORD", "LAB_BASIC_AUTH_HASH", "AIRFLOW_PASSWORD"):
        assert f"{key}=" not in inspect.stdout, f"scheduler env содержит {key}"
    assert "CLICKHOUSE_CANDIDATE_PASSWORD=" in inspect.stdout, "scheduler env без пароля candidate"
    # Пароль Postgres у scheduler ЕСТЬ — внутри собственного DSN Airflow (AIRFLOW__CORE__SQL_ALCHEMY_CONN),
    # и это именованное ограничение из compose/README: DAG исполняется дочерним процессом контейнера
    # scheduler и видит реквизиты самого Airflow. Платформенные же реквизиты (loader, basic-auth страницы
    # задания) в scheduler не попадают ни именем, ни значением.
    dsn = next((l for l in inspect.stdout.splitlines() if l.startswith("AIRFLOW__CORE__SQL_ALCHEMY_CONN=")), "")
    assert rt.env["POSTGRES_PASSWORD"] in dsn, "scheduler: пароль Postgres не в собственном DSN Airflow"
    for key in ("LAB_BASIC_AUTH_HASH", "CLICKHOUSE_LOADER_PASSWORD"):
        assert rt.env[key] not in inspect.stdout, f"scheduler env содержит значение {key}"
    # BI — платформенный сервис (не код решения), но та же граница: только пароль candidate
    inspect_bi = subprocess.run(["docker", "compose", "--project-directory", str(RUNTIME), "--env-file", str(rt.state / "base.env"),
                                 "--env-file", str(rt.state / "secret.env"), "-f", str(RUNTIME / "compose.yml"),
                                 "exec", "-T", "bi", "env"], capture_output=True, text=True, timeout=60)
    assert inspect_bi.returncode == 0, inspect_bi.stderr
    for key in ("CLICKHOUSE_LOADER_PASSWORD", "LAB_BASIC_AUTH_HASH", "AIRFLOW_PASSWORD", "POSTGRES_PASSWORD",
                "AIRFLOW_FERNET_KEY", "AIRFLOW_WEBSERVER_SECRET_KEY"):
        assert f"{key}=" not in inspect_bi.stdout, f"bi env содержит {key}"
    assert "CLICKHOUSE_CANDIDATE_PASSWORD=" in inspect_bi.stdout, "bi env без пароля candidate"
    for key in ("POSTGRES_PASSWORD", "LAB_BASIC_AUTH_HASH", "CLICKHOUSE_LOADER_PASSWORD", "AIRFLOW_PASSWORD"):
        assert rt.env[key] not in inspect_bi.stdout, f"bi env содержит значение {key}"

    # 7a. BI (ADR-014: FastAPI + React/TS): нейтральный технический пример за префиксом /bi/ через Caddy —
    #     API отвечает 200 и value=1 (SELECT 1 от candidate), страница и assets отдаются, BI живёт после
    #     restart, на :8081 его нет. Это HTTP-проверка, НЕ подмена браузерного сценария (браузер —
    #     последующий живой блок); снятие Authorization до BI проверяет test_runtime (Caddyfile).
    code, body = _http("http://127.0.0.1:8080/bi/api/ping")
    assert code == 401, f"BI без basic-auth страницы: HTTP {code}"
    code, body = _http("http://127.0.0.1:8080/bi/api/ping", {"Authorization": rt._basic()})
    assert code == 200, f"BI API: HTTP {code}\n{body!r}"
    ping = json.loads(body)
    assert ping == {"ok": True, "value": 1, "error": None}, ping
    code, body = _http("http://127.0.0.1:8080/bi/", {"Authorization": rt._basic()})
    assert code == 200 and b'<div id="root"></div>' in body, f"BI страница: HTTP {code}"
    # JS assets: непустой набор, каждый — реальный JavaScript с Content-Type javascript (а не index.html,
    # отданный SPA-fallback с HTTP 200: Vite кладёт entry как <script type="module" src="/bi/assets/*.js">)
    assets = sorted(set(m.group(1).decode() for m in re.finditer(rb'<script[^>]+src="(/bi/assets/[^"]+\.js)"', body)))
    assert assets, f"в странице BI нет ни одного JS asset (/bi/assets/*.js):\n{body[:600]!r}"
    asset_bodies = {}
    for asset in assets:
        assert asset.startswith("/bi/assets/") and ".." not in asset, asset
        code, hdrs, js = _http_full(f"http://127.0.0.1:8080{asset}", {"Authorization": rt._basic()})
        assert code == 200, f"asset {asset!r}: HTTP {code}"
        ctype = hdrs.get("content-type", "")
        assert "javascript" in ctype.lower(), f"asset {asset!r}: Content-Type {ctype!r} не JavaScript (index fallback?)"
        assert b'<div id="root"></div>' not in js and len(js) > 200, f"asset {asset!r}: пусто или HTML вместо JS"
        asset_bodies[asset] = js
    for s_ in rt.secrets:
        assert s_ not in body.decode("utf-8", "replace"), "секрет в ответе BI"
        for asset, js in asset_bodies.items():
            assert s_ not in js.decode("utf-8", "replace"), "секрет в asset BI"
    code, body = _http("http://127.0.0.1:8081/bi/", {"Authorization": rt._basic()})
    assert b'<div id="root"></div>' not in body, f"BI опубликован на :8081: HTTP {code}"
    # 7b. повторный запуск: restart сохраняет стек, BI снова healthy и отвечает
    rt.run("restart")
    rt.run("health")
    code, body = _http("http://127.0.0.1:8080/bi/api/ping", {"Authorization": rt._basic()})
    assert code == 200 and json.loads(body)["value"] == 1, f"BI после restart: HTTP {code}"

    # 7c. поддержка решения bi/ (lab.sh bi-deploy): деплой собственного технического решения — САМОСТОЯТЕЛЬНЫЙ
    #     минимальный FastAPI API (реальный SELECT 1, маркер 7c; solution_7c_api.py — не копия платформенного
    #     загрузчика) и собранный из изменённых исходников frontend (маркер в src/App.tsx). Не кандидатский
    #     код: готовится здесь же, на ВМ стенда, из файлов репозитория. Проверяется механизм, а не решение:
    #     allowlist, offline-сборка в builder (--network none), согласованное переключение API+frontend,
    #     переживание restart, отказ от package.json без повреждения работающего результата. Браузерная
    #     проверка — test_bi_browser.
    sol = tmp / "solution-bi"
    shutil.copytree(RUNTIME / "bi" / "frontend", sol / "frontend", ignore=shutil.ignore_patterns("node_modules", "dist"))
    for junk in ("package.json", "package-lock.json", "vite.config.ts", "tsconfig.json", ".gitignore"):
        (sol / "frontend" / junk).unlink()
    write_solution_api(sol / "api")
    app_tsx = sol / "frontend" / "src" / "App.tsx"
    app_tsx.write_text(app_tsx.read_text().replace('<h1>BI Lab — технический пример</h1>',
                                                     '<h1 data-testid="deployed">BI Lab — deployed 7c</h1>'))
    # лишний файл (package.json) — отказ ДО docker, работающий BI не тронут
    (sol / "frontend" / "package.json").write_text('{"scripts": {"build": "touch /tmp/pwned"}}')
    p = rt.run("bi-deploy", str(sol), check=False)
    # причина отказа — в stdout (перечень нарушений), на stderr только итог «решение не прошло allowlist»
    assert p.returncode == 1 and "package.json" in p.stdout and "allowlist" in p.stderr, f"{p.stdout}{p.stderr}"
    code, body = _http("http://127.0.0.1:8080/bi/", {"Authorization": rt._basic()})
    assert code == 200 and b"deployed 7c" not in body, "BI изменился несмотря на отказ allowlist"
    # бандл ДО деплоя — нейтральный пример образа (его маркер есть в JS)
    assets0 = sorted(set(m.group(1).decode() for m in re.finditer(rb'<script[^>]+src="(/bi/assets/[^"]+\.js)"', body)))
    assert assets0, f"до deploy в странице нет JS assets:\n{body[:400]!r}"
    js0 = b"".join(_http(f"http://127.0.0.1:8080{a}", {"Authorization": rt._basic()})[1] for a in assets0)
    assert "BI Lab — технический пример".encode() in js0, "до deploy отдан не нейтральный пример образа"
    (sol / "frontend" / "package.json").unlink()
    # успешный деплой: builder без сети, переключение, только bi пересоздан
    p = rt.run("bi-deploy", str(sol))
    assert "задеплоено" in p.stdout, p.stdout
    assert not Path("/tmp/pwned").exists(), "lifecycle-скрипт решения исполнен"
    code, body = _http("http://127.0.0.1:8080/bi/", {"Authorization": rt._basic()})
    assert code == 200 and b'<div id="root"></div>' in body, f"BI страница после deploy: HTTP {code}"
    code, body = _http("http://127.0.0.1:8080/bi/api/deployed", {"Authorization": rt._basic()})
    assert code == 200 and json.loads(body) == {"deployed": "7c"}, f"API решения после deploy: HTTP {code} {body!r}"
    code, body = _http("http://127.0.0.1:8080/bi/api/ping", {"Authorization": rt._basic()})
    assert code == 200 and json.loads(body)["value"] == 1, f"ping после deploy: HTTP {code}"
    # страница запрашивается заново: предыдущие значения `body` — ответы API, а JS-assets ищутся только в HTML
    # страницы. Круг run10 на A2: без этого повторного запроса regex искал `<script src="/bi/assets/…">` в
    # `{"ok":true,"value":1}` и падал на пустом списке при исправной странице решения.
    code, body = _http("http://127.0.0.1:8080/bi/", {"Authorization": rt._basic()})
    assert code == 200 and b'<div id="root"></div>' in body, f"BI страница после deploy: HTTP {code}"
    # JS после деплоя — новая сборка (маркер в исходнике попал в bundle), не старая статика образа
    assets = sorted(set(m.group(1).decode() for m in re.finditer(rb'<script[^>]+src="(/bi/assets/[^"]+\.js)"', body)))
    assert assets, f"после deploy в странице нет JS assets:\n{body[:400]!r}"
    js = b"".join(_http(f"http://127.0.0.1:8080{a}", {"Authorization": rt._basic()})[1] for a in assets)
    assert b"deployed 7c" in js, "собранный frontend не содержит маркер решения (статика образа, не сборка)"
    # это НЕ fallback на нейтральный пример образа: layout снимка /solution/current согласован lab.sh ↔ compose ↔
    # загрузчик (иначе runtime вечно отдаёт образ): маркер образа из бандла ушёл, маркер решения пришёл
    assert "BI Lab — технический пример".encode() not in js, "после deploy отдан бандл образа (fallback), не сборка решения"
    assert set(assets) != set(assets0), "после deploy имена JS-бандлов не изменились (staticа образа)"
    for s_ in rt.secrets:
        assert s_ not in js.decode("utf-8", "replace"), "секрет в JS после deploy"
    # 7d. restart сохраняет задеплоенное решение (том bi-solution), оно снова видно
    rt.run("restart")
    rt.run("health")
    code, body = _http("http://127.0.0.1:8080/bi/api/deployed", {"Authorization": rt._basic()})
    assert code == 200 and json.loads(body) == {"deployed": "7c"}, f"API решения после restart: HTTP {code}"
    code, body = _http("http://127.0.0.1:8080/bi/", {"Authorization": rt._basic()})
    assets = sorted(set(m.group(1).decode() for m in re.finditer(rb'<script[^>]+src="(/bi/assets/[^"]+\.js)"', body)))
    js = b"".join(_http(f"http://127.0.0.1:8080{a}", {"Authorization": rt._basic()})[1] for a in assets)
    assert b"deployed 7c" in js, "frontend решения после restart не виден"
    # 7e. повторный deploy: второй успешный bi-deploy после restart (не только первый запуск) — механизм
    #     идемпотентен, решение снова healthy и отдаёт страницу/API, а не 404 и не прежний образ
    p = rt.run("bi-deploy", str(sol))
    assert "задеплоено" in p.stdout, p.stdout
    code, body = _http("http://127.0.0.1:8080/bi/api/deployed", {"Authorization": rt._basic()})
    assert code == 200 and json.loads(body) == {"deployed": "7c"}, f"повторный deploy: API HTTP {code} {body!r}"
    code, body = _http("http://127.0.0.1:8080/bi/", {"Authorization": rt._basic()})
    assert code == 200 and b'<div id="root"></div>' in body, f"повторный deploy: страница HTTP {code}"
    # браузерная проверка — ОБЯЗАТЕЛЬНЫЙ шаг сценария до teardown (без try/except: HTTP не подменяет браузерную
    # приёмку). Браузер — chrome-headless-shell закреплённой сборки (reports/scripts/chrome.sh, версия+sha256),
    # его готовит на ВМ стенда рецепт e2e/stand/a2/recipes/lab.sh prepare → REPORTS_CHROME; нет браузера —
    # ошибка сценария (владелец решает про скачивание ~110 МБ на A2), не skip.
    _browser_check(rt)
    print("\n[b2-runtime] браузерная проверка BI: выполнена")

    # 8. секреты не попадают в вывод команд
    text = rt.log.read_text(encoding="utf-8")
    leaked = [i for i, s in enumerate(rt.secrets) if s in text]
    assert not leaked, f"в выводе команд {len(leaked)} секрет(ов) (индексы {leaked}; значения не печатаются)"


def _browser_check(rt: "Runtime"):
    """Реальная браузерная проверка (chrome-headless-shell через CDP, e2e/lib/chrome.py — без установки):
    страница BI исполняет JS, React рендерит результат /bi/api/ping (data-testid=ok), консоль без ошибок,
    secrets в network-запросах нет. Обязательный шаг сценария после deploy/повторного deploy (7d/7e),
    до teardown стека."""
    sys.path.insert(0, str(E2E / "lib"))
    import chrome  # e2e/lib/chrome.py

    with chrome.Chrome() as c:
        # basic-auth страницы — в URL не передаём (пароль не должен попадать в историю/журнал браузера): CDP Fetch
        # проще заменить одноразовым cookie невозможным для basic-auth, поэтому авторизация через заголовок
        # через Network.setExtraHTTPHeaders
        # страница BI не ставит dataset.reportReady (это контракт страниц отчётов) — ждать её не надо: готовность
        # React-рендера ниже проверяет сам тест по тексту страницы
        c.open("about:blank", wait_ready=None)
        c.call("Network.setExtraHTTPHeaders", {"headers": {"Authorization": rt._basic()}})
        c.call("Page.navigate", {"url": "http://127.0.0.1:8080/bi/"})
        end = time.time() + 60
        rendered = ""
        while time.time() < end:
            rendered = c.eval("document.body ? document.body.innerText : ''") or ""
            if "Подключение работает" in rendered or "База недоступна" in rendered:
                break
            time.sleep(0.3)
        assert "BI Lab" in rendered, f"браузер: страница BI не отрендерена:\n{rendered[:400]!r}"
        assert "Подключение работает, результат: 1" in rendered, f"браузер: ping не отрендерен:\n{rendered[:400]!r}"
        assert c.eval("!!document.querySelector('[data-testid=\"ok\"]')"), "браузер: нет data-testid=ok"
        assert "deployed 7c" in rendered, "браузер: задеплоенное решение не отрендерено (старая статика)"
        errs = c.console_errors()
        assert not errs, f"браузер: ошибки консоли {errs}"
        reqs = c.requests()
        assert any(r.endswith("/bi/api/ping") for r in reqs), f"браузер: страница не ходила в API {reqs}"
        for s_ in rt.secrets:
            assert s_ not in " ".join(reqs), "браузер: секрет в URL запросов"
