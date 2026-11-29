"""Рабочее пространство, поставка CLI и скилла, ключ автора на машине, комплект знаний (A1–A3, A20, A22–A24, A27)."""

import hashlib
import json
import os
import re
import subprocess
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from aw_kit import (AUTHOR_REPORT, KIT, REFERENCES, SKILL, Workspace, author_package, mode_of, python_exe,
                    tree_text)
from lib.sh import step
from rs_kit import INSTALLATION

pytestmark = pytest.mark.local

FORBIDDEN_DEPS = ("psycopg", "starlette", "cryptography")


def _skill_dirs(root: Path) -> list[Path]:
    return [root / ".claude" / "skills" / SKILL, root / ".agents" / "skills" / SKILL]


# --- A1: поставка ---------------------------------------------------------------------------------------------

def test_T1_wheel_and_skill_from_service(asvc, tmp_path):
    """A1 (R4): страница поставки `/author/` называет колесо и команду установки; колесо и скилл скачиваются с
    сервиса без ключа; установка скачанного колеса в чистое окружение, зависимости — обычным путём из интернета
    (PyPI; без сети — `E2E_WHEELHOUSE`); `report --help` работает; тяжёлых зависимостей сервиса нет."""
    step("страница поставки /author/: ссылка на колесо и команда установки")
    page = httpx.get(asvc.url + "/author/")
    assert page.status_code == 200, f"/author/: {page.status_code}"
    assert re.search(r"(uv tool install|pip install)", page.text), "на /author/ нет команды установки"
    index = httpx.get(asvc.url + "/author/skill.tar.gz")
    assert index.status_code == 200 and index.content[:2] == b"\x1f\x8b", f"скилл: {index.status_code}"
    dl = tmp_path / "dl"
    dl.mkdir()
    (dl / "skill.tar.gz").write_bytes(index.content)
    wheels = re.findall(r"neral_reports-[\w.+]+-py3-none-any\.whl", page.text)
    assert wheels, "страница /author/ не называет колесо автора"
    r = httpx.get(f"{asvc.url}/author/{wheels[0]}")
    assert r.status_code == 200 and r.content[:2] == b"PK", f"колесо: {r.status_code}"
    whl = dl / wheels[0]
    whl.write_bytes(r.content)
    assert hashlib.sha256(r.content).hexdigest() in page.text, "на /author/ нет SHA-256 колеса"
    assert whl.stat().st_size <= 2 * 1024 * 1024, f"колесо {whl.stat().st_size} байт > 2 МБ"
    with zipfile.ZipFile(whl) as z:
        inside = z.namelist()
        assert not [n for n in inside if n.startswith(("neral_reports_service/", "migrations/"))
                    or n.endswith("openapi.yaml")], "в колесе автора код сервиса"
        meta = next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
        requires = [l.split(":", 1)[1].strip() for l in z.read(meta).decode().splitlines()
                    if l.startswith("Requires-Dist:") and "extra ==" not in l]
    names = {re.split(r"[ <>=!~;\[]", x, 1)[0].lower().replace("_", "-") for x in requires}
    assert names <= {"pyyaml", "jsonschema"}, f"зависимости колеса шире PyYAML и jsonschema: {requires}"

    step("чистое окружение: скачанное колесо, зависимости — из PyPI (или E2E_WHEELHOUSE без сети)")
    venv = tmp_path / "venv"
    subprocess.run([python_exe(), "-m", "venv", str(venv)], check=True, capture_output=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PIP_CONFIG_FILE": os.devnull}
    source = ["--find-links", str(dl)]
    if os.environ.get("E2E_WHEELHOUSE"):
        source += ["--no-index", "--find-links", os.environ["E2E_WHEELHOUSE"]]
    else:
        try:
            httpx.head("https://pypi.org/simple/pyyaml/", timeout=10)
        except httpx.HTTPError as e:
            raise AssertionError(f"окружение: PyPI недоступен ({e}) — задайте E2E_WHEELHOUSE") from e
    pip = subprocess.run([str(venv / "bin" / "pip"), "install", *source, str(whl)], env=env,
                         capture_output=True, text=True)
    assert pip.returncode == 0, f"установка колеса не прошла:\n{pip.stdout[-2000:]}\n{pip.stderr[-2000:]}"
    h = subprocess.run([str(venv / "bin" / "report"), "--help"], env=env, capture_output=True, text=True)
    assert h.returncode == 0 and "draft" in h.stdout and "publish" in h.stdout, h.stdout + h.stderr
    listed = subprocess.run([str(venv / "bin" / "python"), "-m", "pip", "list", "--format=json"], env=env,
                            capture_output=True, text=True).stdout
    present = {p["name"].lower() for p in json.loads(listed)}
    assert not present & {"psycopg", "psycopg-binary", "starlette", "cryptography"}, present


# --- A2: init ---------------------------------------------------------------------------------------------------

def test_T2_init_creates_workspace_without_key(asvc, tmp_path):
    """A2 (R1, R2): `report init` — AGENTS.md, CLAUDE.md со ссылкой, скилл в двух местах, `.report/` в .gitignore;
    ключа автора в каталоге нет; `report new` даёт заготовку пакета."""
    w = Workspace(asvc, tmp_path)
    w.init()
    for n in KIT:
        assert (w.root / n).is_file(), f"нет {n}"
    assert "AGENTS.md" in (w.root / "CLAUDE.md").read_text(), "CLAUDE.md не ссылается на AGENTS.md"
    for d in _skill_dirs(w.root):
        assert (d / "SKILL.md").is_file(), f"нет {d}/SKILL.md"
    assert ".report" in (w.root / ".gitignore").read_text(), ".report/ не в .gitignore"
    r = w.cli("new", AUTHOR_REPORT, "--json")
    assert r.code == 0, r.describe()
    for n in ("report.yaml", "dataset.yaml", "methodology.md"):
        assert list(w.root.rglob(n)), f"report new не создал {n}"
    assert w.key not in tree_text(w.root), "ключ автора в рабочем пространстве"


# --- A3: ключ на машине автора ----------------------------------------------------------------------------------

def test_T3_login_stores_key_outside_workspace(asvc, tmp_path):
    """A3 (R8): верный ключ → файл 0600 в ~/.config/neral-reports/; неверный — код 2, файла нет;
    REPORT_TOKEN сильнее файла; `logout` удаляет."""
    w = Workspace(asvc, tmp_path)
    w.init()
    cred = w.home / ".config" / "neral-reports" / "credentials.json"
    bad = w.cli("login", "--api", asvc.url, "--installation", INSTALLATION, input="ak-wrong-" + "0" * 64 + "\n",
                token=False)
    assert bad.code == 2, bad.describe()
    assert not cred.exists(), "неверный ключ сохранён"
    ok = w.cli("login", "--api", asvc.url, "--installation", INSTALLATION, input=w.key + "\n", token=False)
    assert ok.code == 0, asvc.masked(ok.describe())
    assert cred.is_file() and mode_of(cred) == 0o600, f"файл ключей: {cred.exists()} {oct(mode_of(cred))}"
    assert not cred.resolve().is_relative_to(w.root.resolve()), f"ключ в каталоге пакета: {cred}"
    for r in (bad, ok):
        assert w.key not in r.out + r.err, "CLI напечатал ключ"
    src = w.cli("sources", "--json", token=False)
    assert src.code == 0, asvc.masked(src.describe())
    env = w.env(token=False, REPORT_TOKEN="ak-wrong-" + "1" * 64)
    assert w.cli("sources", "--json", env=env).code == 2, "REPORT_TOKEN не сильнее файла"
    out = w.cli("logout", token=False)
    assert out.code == 0 and not cred.exists(), out.describe()


def test_T4_key_never_leaks(ws):
    """A3 (R8): после черновика ключа нет в выводе CLI, `.report/`, трейсе прогона, журналах сервиса и ответах --json."""
    ws.cli("login", "--api", ws.svc.url, "--installation", INSTALLATION, input=ws.key + "\n", token=False)
    outs = [ws.draft(), ws.cli("versions", "--json"), ws.cli("sources", "--json")]
    for r in outs:
        assert ws.key not in r.out + r.err, f"ключ в выводе `report {' '.join(r.args)}`"
    assert ws.key not in tree_text(ws.root / ".report"), "ключ в .report/"
    assert (ws.drafts_dir(1) / "trace.json").is_file(), "нет trace.json черновика"
    assert ws.key not in ws.svc.raw_logs(), "ключ в журнале сервиса"
    assert ws.key[-40:] not in ws.svc.raw_logs(), "хвост ключа в журнале сервиса"


# --- A20: pull --------------------------------------------------------------------------------------------------

def test_T21_pull_published_version(ws, tmp_path):
    """A20 (R2): `report pull` в пустом рабочем пространстве даёт файлы боевой версии; хэш совпадает."""
    d = ws.draft()
    p = ws.cli("publish", "--json")
    assert p.code == 0, ws.svc.masked(p.describe())
    other = Workspace(ws.svc, tmp_path, name="ws2")
    other.init()
    r = other.cli("pull", AUTHOR_REPORT, "--json")
    assert r.code == 0, r.describe()
    for n in ("report.yaml", "dataset.yaml", "methodology.md", "queries.sql", "tools.py"):
        assert (other.root / n).read_bytes() == (ws.root / n).read_bytes(), f"{n} отличается от опубликованного"
    versions = ws.cli("versions", "--json").json
    rows = versions if isinstance(versions, list) else versions["versions"]
    published = next(v for v in rows if v["status"] == "published")
    assert published["version"] == d.json["version"]
    again = other.draft()
    assert again.json["version"] == d.json["version"], "файлы pull дали новую версию — хэш не совпал"


# --- A22–A24, A27: комплект знаний ---------------------------------------------------------------------------

def _kit_texts(root: Path) -> dict[str, str]:
    out = {n: (root / n).read_text() for n in KIT}
    sk = _skill_dirs(root)[0]
    for p in sk.rglob("*.md"):
        out[str(p.relative_to(root))] = p.read_text()
    return out


def test_T23_skill_author_path_without_dsn(ws):
    """A22 (R22): путь автора в скилле — init/pull, sources/tables/new --table, draft, open, publish;
    без `--source`, DSN и `report run`."""
    skill = (_skill_dirs(ws.root)[0] / "SKILL.md").read_text()
    for needle in ("report init", "report sources", "report tables", "--table", "report draft", "report open",
                   "report publish", ".report/drafts"):
        assert needle in skill, f"в SKILL.md нет «{needle}»"
    for bad in ("--source", "report run", "dsn", "DSN", "postgresql://"):
        assert bad not in skill, f"в пути автора (SKILL.md) есть «{bad}»"
    agents = (ws.root / "AGENTS.md").read_text()
    for bad in ("--source", "report run", "postgresql://"):
        assert bad not in agents, f"в AGENTS.md есть «{bad}»"


def test_T24_kit_and_upgrade(ws):
    """A23 (R25–R27, R23a): комплект — AGENTS.md ≤ 150 строк, SKILL.md ≤ 300, справки по шагам, образцы;
    `init --upgrade` обновляет комплект и не трогает файлы пакета."""
    sk = _skill_dirs(ws.root)[0]
    for ref in REFERENCES:
        assert (sk / "references" / f"{ref}.md").is_file(), f"нет справки references/{ref}.md"
    examples = [p for p in (ws.root / "examples").iterdir() if p.is_dir()] if (ws.root / "examples").exists() else []
    assert 2 <= len(examples) <= 3, f"образцов: {len(examples)}"
    for e in examples:
        assert (e / "README.md").is_file() and (e / "report.yaml").is_file(), f"образец {e.name} неполный"
    assert len((ws.root / "AGENTS.md").read_text().splitlines()) <= 150, "AGENTS.md длиннее 150 строк"
    assert len((sk / "SKILL.md").read_text().splitlines()) <= 300, "SKILL.md длиннее 300 строк"
    agents = (ws.root / "AGENTS.md").read_text()
    for needle in ("report draft", "params"):
        assert needle in agents, f"в AGENTS.md нет «{needle}» (цикл и правила, R26)"

    step("старый комплект: правим AGENTS.md и справку, пакет — свой")
    kit_before = _kit_texts(ws.root)
    pkg_before = ws.files_hash()
    (ws.root / "AGENTS.md").write_text("# старый комплект\n")
    (sk / "references" / "cli.md").write_text("старое\n")
    r = ws.cli("init", str(ws.root), "--upgrade", "--api", ws.svc.url, "--installation", INSTALLATION,
               cwd=ws.root.parent)
    assert r.code == 0, r.describe()
    assert _kit_texts(ws.root) == kit_before, "upgrade не вернул комплект версии CLI"
    assert ws.files_hash() == pkg_before, "upgrade изменил файлы пакета"


class _VersionProxy:
    """Прокси к сервису, который выдаёт другую версию сервиса в `/health` и `/openapi.yaml` (для `report doctor`)."""

    def __init__(self, upstream: str, fake: str = "99.0.0"):
        proxy = self

        class H(BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else None
                hdr = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")}
                r = httpx.request(self.command, upstream + self.path, headers=hdr, content=body, timeout=60)
                data = r.content
                path = self.path.split("?")[0]
                if path in ("/health", "/openapi.yaml"):
                    data = re.sub(rb'("?version"?\s*:\s*"?)\d+\.\d+\.\d+', rb"\g<1>" + fake.encode(), data)
                self.send_response(r.status_code)
                for k, v in r.headers.items():
                    if k.lower() not in ("content-length", "transfer-encoding", "content-encoding", "connection"):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _do

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()


def test_T25_doctor_names_version_mismatch(asvc, tmp_path):
    """A23 (R25): `report doctor` — версии CLI, комплекта и сервиса; при другой версии сервиса называет расхождение."""
    w = Workspace(asvc, tmp_path)
    w.init()
    ok = w.cli("doctor", "--json")
    assert ok.code == 0, asvc.masked(ok.describe())
    proxy = _VersionProxy(asvc.url)
    try:
        pw = Workspace(asvc, tmp_path, name="ws-proxy")
        r = pw.cli("init", str(pw.root), "--api", proxy.url, "--installation", INSTALLATION, cwd=tmp_path)
        assert r.code == 0, r.describe()
        bad = pw.cli("doctor", "--json")
        assert bad.code != 0, f"doctor не заметил другую версию сервиса: {bad.describe()}"
        assert "99.0.0" in bad.out + bad.err, f"doctor не назвал версию сервиса: {bad.describe()}"
    finally:
        proxy.stop()


STANDARD_TOOLS = ("compare", "decompose", "top_contributors", "trend")
LINT_RULES = ("overflow", "contrast", "empty_page")
KNOWN_CODES = ("draft_not_ready", "report_owned_by_directory", "report_owned_by_author", "source_forbidden",
               "snapshot_too_large", "storage_quota_exceeded", "tool_error", *LINT_RULES)


def test_T26_cli_self_description(ws):
    """A24 (R28): `tools`, `presets`, `schema`, `explain` — набор механизма; `explain` есть для каждого кода."""
    tools = ws.cli("tools", "--json")
    assert tools.code == 0, tools.describe()
    names = {t["name"] for t in (tools.json if isinstance(tools.json, list) else tools.json["tools"])}
    assert set(STANDARD_TOOLS) <= names, f"нет стандартных тулов: {set(STANDARD_TOOLS) - names}"
    presets = ws.cli("presets", "--json")
    assert presets.code == 0, presets.describe()
    text = presets.out
    for needle in ("change", "driver", "sign", "share_bucket", "kpi", "table", "text"):
        assert needle in text, f"presets без «{needle}»"
    for kind in ("report", "dataset", "document"):
        s = ws.cli("schema", kind)
        assert s.code == 0, s.describe()
        sch = s.json
        assert "properties" in sch and ("$schema" in sch or "type" in sch), f"schema {kind}: не JSON Schema"
    rep = ws.cli("schema", "report").json
    for k in ("id", "title", "prepare", "layout"):
        assert k in rep["properties"], f"схема report.yaml без {k}"
    errors_md = (_skill_dirs(ws.root)[0] / "references" / "errors.md").read_text()
    codes = set(re.findall(r"^\|\s*`([a-z][a-z0-9_]+)`", errors_md, re.M)) | set(KNOWN_CODES)
    assert len(codes) > len(KNOWN_CODES), "errors.md не перечисляет коды таблицей"
    missing = [c for c in sorted(codes) if ws.cli("explain", c).code != 0]
    assert not missing, f"`report explain` не знает кодов: {missing}"


def test_T30_kit_commands_exist_in_cli(ws):
    """A27 (R31), чёрный ящик: каждая команда `report <cmd>` и флаг из комплекта есть в `report <cmd> --help`."""
    texts = _kit_texts(ws.root)
    pairs: dict[str, set[str]] = {}
    for body in texts.values():
        for m in re.finditer(r"report ([a-z][a-z-]*)((?:\s+(?:--[a-z][a-z-]*|[^\s`|]+))*)", body):
            pairs.setdefault(m.group(1), set()).update(re.findall(r"--[a-z][a-z-]*", m.group(2)))
    assert {"init", "draft", "publish", "open"} <= set(pairs), f"комплект не называет команд: {sorted(pairs)}"
    bad = []
    for cmd, flags in pairs.items():
        h = ws.cli(cmd, "--help")
        if h.code != 0:
            bad.append(f"report {cmd}: нет команды")
            continue
        bad += [f"report {cmd} {f}" for f in flags if f != "--help" and f not in h.out]
    assert not bad, f"комплект называет то, чего нет в CLI: {bad}"
