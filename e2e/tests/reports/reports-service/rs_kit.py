"""Набор приёмки `reports-service`: процессы сервиса из рабочего дерева, инсталляция, токены, HTTP и SSE.

Сервис — чёрный ящик: тест запускает `reports-service migrate | api | worker` (R37, `$REPORTS_REPO/.venv/bin`),
своя база сервиса и база-источник — в Postgres теста, модель — управляемая заглушка. Конфиг инсталляции и каталог
пакетов тест пишет сам (JSON-текстом: JSON — подмножество YAML).
"""

import copy
import hashlib
import json
import os
import secrets
import signal
import subprocess
import time
from pathlib import Path

import httpx

from lib import jws
from lib import llm_stub as ls
from lib import ports
from lib.sh_mask import mask_text
from report_engine_pkgs import SCOPE_T1, T1, Package, good_write, sales_package

INSTALLATION = "inst"
REPORT = "sales_change"
PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")


def default_scenario(req: ls.Request) -> ls.Reply:
    if req.step == "write":
        return ls.answer(good_write(req.facts()))
    return ls.text("Дополнительных срезов не нужно.")


def free_port() -> int:
    return ports.free_port()                     # диапазон воркера xdist, не bind(0) (stand-speed R13)


def service_exe() -> Path:
    v = os.environ.get("REPORTS_SERVICE")
    if v:
        return Path(v)
    repo = os.environ.get("REPORTS_REPO")
    if not repo:
        raise RuntimeError("не задано REPORTS_REPO: путь к рабочему дереву neral-reports")
    return Path(repo) / ".venv" / "bin" / "reports-service"


# Политика RLS источника (спецификация 3.7): таблица со столбцом `tenant` видна только в области из
# `reports.scope`, которую переходник ставит в каждой транзакции; прочие таблицы — целиком.
RLS_SQL = """
DO $$ DECLARE t record; BEGIN
  FOR t IN SELECT c.oid::regclass AS rel, EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid
             AND a.attname = 'tenant' AND NOT a.attisdropped) AS has_tenant
           FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
           WHERE c.relkind = 'r' AND n.nspname = ANY(SCHEMAS) LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', t.rel);
    IF t.has_tenant THEN
      EXECUTE format('CREATE POLICY scope_rows ON %s FOR SELECT USING (tenant = '
        '(nullif(current_setting(''reports.scope'', true), '''')::jsonb ->> ''scope_tenant''))', t.rel);
    ELSE
      EXECUTE format('CREATE POLICY all_rows ON %s FOR SELECT USING (true)', t.rel);
    END IF;
  END LOOP;
END $$;
"""


def reader_dsn(db, schemas=("data",), rls: bool = True) -> tuple[str, str]:
    """Роль источника только на чтение (R4): `SELECT` схем данных, не владелец, без `BYPASSRLS`; таблицы под RLS.

    Возвращает (DSN, пароль); повторный вызов для той же базы — та же роль (несколько сервисов на одном источнике)."""
    if getattr(db, "_reader", None):
        return db._reader
    role, pw = f"rd_{db.name}", secrets.token_hex(12)
    grants = "".join(f"GRANT USAGE ON SCHEMA {s} TO {role}; GRANT SELECT ON ALL TABLES IN SCHEMA {s} TO {role};"
                     for s in schemas)
    db.sql(f"CREATE ROLE {role} LOGIN PASSWORD '{pw}'; GRANT CONNECT ON DATABASE {db.name} TO {role};" + grants)
    if rls:
        db.sql(RLS_SQL.replace("SCHEMAS", "ARRAY[" + ",".join(f"'{s}'" for s in schemas) + "]"))
    db._reader = (f"postgresql://{role}:{pw}@127.0.0.1:{db.server.port}/{db.name}", pw)
    return db._reader


def role_of(dsn: str) -> str:
    return dsn.split("//", 1)[1].split(":", 1)[0]


def service_package() -> Package:
    """Пакет набора с `default` параметров: виджет и iframe запускают отчёт без `params` (спека 0.7, R6)."""
    p = sales_package().copy()
    props = p.files["report.yaml"]["params"]["properties"]
    props["current"]["default"], props["previous"]["default"] = T1["current"], T1["previous"]
    return p


def public_package(pkg: Package | None = None) -> Package:
    p = (pkg or service_package()).copy()
    p.files["report.yaml"]["format_version"] = "1.1"            # поле public — с формата 1.1 (R38)
    p.files["report.yaml"]["public"] = True
    return p


class Service:
    """Инсталляция, процессы `api` и `worker`, клиенты. Один экземпляр — один тест."""

    def __init__(self, tmp: Path, pg, source_db, stub: ls.LLMStub, origins=("http://127.0.0.1:1",),
                 lease_s: int = 5, workers: int = 1):
        self.tmp = tmp
        self.pg = pg
        self.db = pg.create_db()                      # база сервиса (схема reports)
        self.source_db = source_db
        self.source_dsn, self.source_pw = reader_dsn(source_db)
        self.stub = stub
        self.lease_s = lease_s
        self.workers_n = workers
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.llm_key = "sk-e2e-" + secrets.token_hex(16)
        self.server_key = "rk-e2e-" + secrets.token_hex(16)
        self.key = jws.Ed25519Key("k1")
        self.config_dir = tmp / "config"
        self.packages_dir = self.config_dir / "packages" / INSTALLATION
        self.packages_dir.mkdir(parents=True)
        (self.config_dir / "installations").mkdir()
        self.installation = {
            "id": INSTALLATION, "mode": "signed", "demo": False, "origins": list(origins),
            "keys": {"k1": {"ed25519_public": self.key.public_b64}},
            "server_keys": {"ci": {"sha256_env": "REPORTS_KEY_CI_SHA256", "roles": ["viewer", "editor", "debugger"]}},
            "sources": {"main": {"kind": "postgres", "dsn_env": "SRC_MAIN_DSN", "schemas": ["data"],
                                 "consistency": "strict", "statement_timeout_ms": 10000, "max_rows": 10000,
                                 "max_bytes": 10_000_000}},
            "packages_dir": str(self.packages_dir),
            "limits": {"runs_parallel": 2, "public_runs_per_ip_hour": 100},
        }
        self.api_proc: subprocess.Popen | None = None
        self.workers: list[subprocess.Popen] = []
        self._logs: list[Path] = []
        self.env_extra: dict[str, str] = {}

    # --- конфиг и пакеты ------------------------------------------------------------------------------------

    def write_installation(self, **override) -> None:
        inst = copy.deepcopy(self.installation)
        inst.update(override)
        self.installation = inst
        path = self.config_dir / "installations" / f"{inst['id']}.yaml"
        path.write_text(json.dumps(inst, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_package(self, pkg: Package | None = None, name: str = REPORT) -> Path:
        return (pkg or service_package()).write(self.packages_dir / name)

    def env(self) -> dict[str, str]:
        e = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
        e.update({
            "REPORTS_CONFIG_DIR": str(self.config_dir), "REPORTS_WORKERS": "2", "REPORTS_LEASE_S": str(self.lease_s),
            "PGHOST": "127.0.0.1", "PGPORT": str(self.pg.port), "PGUSER": "postgres",
            "PGPASSWORD": self.pg.password, "PGDATABASE": self.db.name,
            "LLM_BASE_URL": self.stub.base_url, "LLM_API_KEY": self.llm_key, "LLM_TIMEOUT_S": "30",
            "SRC_MAIN_DSN": self.source_dsn,
            "REPORTS_KEY_CI_SHA256": hashlib.sha256(self.server_key.encode()).hexdigest(),
        })
        try:
            from lib.chrome import find_chrome
            e["REPORTS_CHROME"] = str(find_chrome())
        except RuntimeError:
            pass
        e.update(self.env_extra)
        return e

    # --- процессы -------------------------------------------------------------------------------------------

    def _exe(self) -> Path:
        exe = service_exe()
        if not exe.exists():
            raise AssertionError(f"нет {exe}: сервис не установлен (`make venv` в neral-reports, R37)")
        return exe

    def command(self, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run([str(self._exe()), *args], env=self.env(), cwd=self.tmp, capture_output=True,
                              text=True, timeout=timeout)

    def _spawn(self, name: str, *args: str) -> subprocess.Popen:
        log = self.tmp / f"{name}-{len(self._logs)}.log"
        self._logs.append(log)
        f = log.open("w")
        return subprocess.Popen([str(self._exe()), *args], env=self.env(), cwd=self.tmp, stdout=f,
                                stderr=subprocess.STDOUT, start_new_session=True)

    def migrate(self) -> None:
        r = self.command("migrate")
        assert r.returncode == 0, f"migrate: код {r.returncode}\n{self.masked(r.stdout + r.stderr)}"

    def start(self, workers: int | None = None, sync: bool = True) -> "Service":
        if not (self.config_dir / "installations" / f"{INSTALLATION}.yaml").exists():
            self.write_installation()
        if not any(self.packages_dir.iterdir()):
            self.add_package()
        self.migrate()
        self.api_proc = self._spawn("api", "api", "--host", "127.0.0.1", "--port", str(self.port))
        self.wait_health()
        for _ in range(self.workers_n if workers is None else workers):
            self.start_worker()
        if sync:
            r = self.sync()
            assert r.status_code == 200, f"sync: {r.status_code} {r.text}"
        return self

    def start_worker(self) -> subprocess.Popen:
        p = self._spawn("worker", "worker")
        self.workers.append(p)
        return p

    def signal_worker(self, p: subprocess.Popen, sig: int) -> None:
        """Сигнал всей группе процессов исполнителя: прогон идёт в дочернем процессе (R9)."""
        try:
            os.killpg(p.pid, sig)
        except ProcessLookupError:
            pass

    def kill_worker(self, p: subprocess.Popen) -> None:
        self.signal_worker(p, signal.SIGKILL)
        p.wait(10)
        self.workers.remove(p)

    def restart_api(self) -> None:
        self.api_proc.kill()
        self.api_proc.wait(10)
        self.api_proc = self._spawn("api", "api", "--host", "127.0.0.1", "--port", str(self.port))
        self.wait_health()

    def wait_health(self, timeout: float = 30) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.api_proc.poll() is not None:
                raise AssertionError(f"api завершился с кодом {self.api_proc.returncode}\n{self.logs()}")
            try:
                if httpx.get(self.url + "/health", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        raise AssertionError(f"api не ответил на /health за {timeout} с\n{self.logs()}")

    def stop(self) -> None:
        for p in [*self.workers, self.api_proc]:
            if p and p.poll() is None:
                self.signal_worker(p, signal.SIGCONT)
                self.signal_worker(p, signal.SIGKILL)
                p.wait(10)

    def logs(self) -> str:
        return self.masked("\n".join(f"--- {p.name}\n{p.read_text(errors='replace')[-3000:]}"
                                     for p in self._logs if p.exists()))

    def raw_logs(self) -> str:
        return "\n".join(p.read_text(errors="replace") for p in self._logs if p.exists())

    def masked(self, text: str) -> str:
        return mask_text(text, self.llm_key, self.server_key, self.pg.password, self.source_pw)

    # --- доступ ---------------------------------------------------------------------------------------------

    def token(self, sub: str = "user-1", roles=("viewer",), scope: dict | None = None, reports=("*",),
              ttl: int = 600, **extra) -> str:
        return jws.token(self.key, jws.claims(INSTALLATION, sub=sub, roles=roles,
                                              scope=SCOPE_T1 if scope is None else scope,
                                              reports=reports, ttl=ttl, **extra))

    def client(self, token: str | None = None, server_key: bool = False, **headers) -> httpx.Client:
        h = dict(headers)
        if server_key:
            h["Authorization"] = f"Bearer {self.server_key}"
        elif token:
            h["Authorization"] = f"Bearer {token}"
        return httpx.Client(base_url=self.url, headers=h, timeout=30)

    def sync(self) -> httpx.Response:
        with self.client(server_key=True) as c:
            return c.post("/v1/admin/packages:sync")

    # --- прогоны --------------------------------------------------------------------------------------------

    def start_run(self, c: httpx.Client, report: str = REPORT, params: dict | None = None, **body) -> httpx.Response:
        return c.post("/v1/runs", json={"report": report, "params": T1 if params is None else params, **body})

    def wait_run(self, c: httpx.Client, run_id: str, timeout: float = 120,
                 until=("succeeded", "failed", "cancelled")) -> dict:
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            r = c.get(f"/v1/runs/{run_id}")
            assert r.status_code == 200, f"GET run: {r.status_code} {r.text}"
            last = r.json()
            if last["status"] in until:
                return last
            time.sleep(0.3)
        raise AssertionError(f"прогон {run_id} не дошёл до {until} за {timeout} с: {last}\n{self.logs()}")

    def run_ok(self, c: httpx.Client, **body) -> dict:
        r = self.start_run(c, **body)
        assert r.status_code == 202, f"POST /v1/runs: {r.status_code} {r.text}"
        st = self.wait_run(c, r.json()["run_id"])
        assert st["status"] == "succeeded", f"прогон не удался: {st}\n{self.logs()}"
        return st


def document_id(run: dict) -> str:
    did = run.get("document_id") or (run.get("result") or {}).get("document_id")
    assert did, f"у завершённого прогона нет document_id: {run}"
    return did


def doc_values(doc: dict) -> list:
    """Все числовые `value` блоков документа (KPI, ячейки таблиц)."""
    out = []

    def walk(x):
        if isinstance(x, dict):
            if isinstance(x.get("value"), (int, float)) and not isinstance(x.get("value"), bool):
                out.append(x["value"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(doc.get("blocks", doc))
    return out


def problem(r: httpx.Response, status: int, code: str) -> dict:
    assert r.status_code == status, f"ожидался {status} {code}, получено {r.status_code}: {r.text[:500]}"
    assert r.headers.get("content-type", "").startswith("application/problem+json"), r.headers.get("content-type")
    body = r.json()
    assert body.get("code") == code, f"ожидался code={code}: {body}"
    return body


def sse_events(url: str, headers: dict | None = None, last_event_id: str | None = None, until=("done", "error"),
               timeout: float = 120, limit: int | None = None) -> list[dict]:
    """Читать SSE до события из `until` или до `limit` событий; событие — {id, event, data}."""
    h = {"Accept": "text/event-stream", **(headers or {})}
    if last_event_id:
        h["Last-Event-ID"] = last_event_id
    out: list[dict] = []
    cur: dict = {}
    with httpx.stream("GET", url, headers=h, timeout=httpx.Timeout(timeout, connect=10)) as r:
        assert r.status_code == 200, f"SSE: {r.status_code}"
        assert r.headers.get("content-type", "").startswith("text/event-stream"), r.headers.get("content-type")
        for line in r.iter_lines():
            if line == "":
                if cur:
                    data = cur.get("data")
                    cur["data"] = json.loads(data) if data else None
                    out.append(cur)
                    if cur.get("event") in until or (limit and len(out) >= limit):
                        return out
                    cur = {}
                continue
            if line.startswith(":"):
                continue
            k, _, v = line.partition(":")
            v = v[1:] if v.startswith(" ") else v
            cur[k] = cur.get(k, "") + ("\n" if k == "data" and k in cur else "") + v
    return out


class Gate:
    """Заглушка модели, которая держит запросы шага `agent` до `open()` — чтобы застать прогон «в полёте»."""

    def __init__(self, scenario=default_scenario):
        import threading
        self.scenario = scenario
        self.event = threading.Event()
        self.entered = threading.Event()

    def __call__(self, req: ls.Request) -> ls.Reply:
        self.entered.set()
        self.event.wait(300)
        return self.scenario(req)

    def open(self) -> None:
        self.event.set()


class HostServer:
    """Голый «хост» на своём origin: отдаёт страницы, заданные тестом (`pages[path] = html`)."""

    def __init__(self, host: str = "127.0.0.1"):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.pages: dict[str, str] = {}
        srv = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = srv.pages.get(self.path.split("?")[0])
                b = (body or "нет страницы").encode()
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://{host}:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def page(self, path: str, html: str) -> str:
        self.pages[path] = html
        return self.origin + path

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def wait_js(ch, expr: str, timeout: float = 60, what: str = "") -> object:
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            last = ch.eval(expr)
            if last:
                return last
        except RuntimeError as e:                                # страница ещё грузится или выражение упало
            last = f"ошибка JS: {e}"
        time.sleep(0.3)
    raise AssertionError(f"не дождались {what or expr} за {timeout} с; последнее: {last!r}; "
                         f"консоль: {ch.console_errors()[:5]}")


def page_targets(ch) -> list[str]:
    """Адреса всех открытых вкладок браузера (CDP `Target.getTargets`)."""
    return [t["url"] for t in ch.call("Target.getTargets", session=False)["targetInfos"] if t["type"] == "page"]


def page_target(ch, prefix: str, timeout: float = 15) -> str | None:
    """id вкладки, адрес которой начинается с `prefix` (вкладка, открытая страницей)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for t in ch.call("Target.getTargets", session=False)["targetInfos"]:
            if t["type"] == "page" and t["url"].startswith(prefix):
                return t["targetId"]
        time.sleep(0.3)
    return None


def attach_page(ch, target_id: str, wait_ready: float = 60) -> None:
    """Переключить `ch` на вкладку `target_id` и дождаться признака готовности страницы (R37)."""
    ch.session = ch.call("Target.attachToTarget", {"targetId": target_id, "flatten": True}, session=False)["sessionId"]
    for domain in ("Runtime", "Log"):
        ch.call(f"{domain}.enable")
    end = time.monotonic() + wait_ready
    while time.monotonic() < end:
        try:
            state = ch.eval("document.documentElement.dataset.reportReady || ''")
        except RuntimeError:
            state = ""
        if state in ("1", "error"):
            ch.ready_state = state
            return
        time.sleep(0.2)
    raise AssertionError("вкладка отчёта не поставила reportReady")


def runs_count(svc) -> int:
    return int(svc.db.sql("SELECT count(*) FROM reports.run"))
